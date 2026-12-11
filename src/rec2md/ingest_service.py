"""녹음기 자동 수집(`rec2md ingest-service`)의 부품: 설정, 잠금, 한 번 돌기, 요약 파일, 알림, 작업 스케줄러 XML.

설계 (이슈 #40, 2026-12-10 사용자 결정):
- 자동으로 하는 것은 ① 받기(복사·sha1) → ② 전사(`batch`, 보통 `--remote studio`) → ③ 알림.
- 3단계(2026-12-10 사용자 결정): 이름 판단은 하지 않지만, studio의 에이전트나 사람이 넣은 판단 파일을 색인에 반영하고
  ④ 승인된 녹음을 녹음기 처리완료로 옮긴다(같은 디스크 이름 바꾸기, 지우기 없음).
- 감지는 **작업 스케줄러의 주기 실행(기본 5분) + 가벼운 확인**이다. 녹음기가 없으면 폴더 하나를 보고 바로 끝난다.
  이벤트 트리거를 쓰지 않는 이유는 PR #63 본문과 docs/PLAN.md에 있다(이벤트 로그 채널을 켜야 하는 등).
- 녹음기를 꽂아 둔 채로 5분마다 녹음기를 다시 훑지 않는다. 녹음 폴더의 **목록(이름·크기)만** 보고, 지난번 성공한
  실행과 같으면 아무것도 읽지 않고 끝난다. 실패가 있었으면 `retry_min`(기본 60분)마다 다시 시도한다.
- 잠금: 보관 폴더의 `.rec2md-ingest.lock`을 OS 파일 잠금으로 잡는다. 프로세스가 죽으면 OS가 풀어 주므로
  남은 잠금 파일 때문에 영영 멈추는 일이 없다. 수동 `rec2md ingest`도 같은 잠금을 쓴다.
- 알림에는 녹취 본문을 넣지 않는다. 건수, 실패한 파일 이름, 요약 파일 경로만 보낸다. 녹음 파일은 보내지 않는다.
"""

from __future__ import annotations

import base64
import copy
import json
import os
import shlex
import shutil
import sys
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from xml.sax.saxutils import escape

from . import ingest as ig

CONFIG_FILE = Path.home() / ".config" / "rec2md" / "ingest-service.json"
TASK_NAME = "rec2md-ingest"
LOCK_NAME = ".rec2md-ingest.lock"
SERVICE_STATE = ".rec2md-service.json"
REPORT_NAME = "ingest-report.json"
LOG_DIR = "_service"                 # 보관 폴더 아래 로그 폴더
MAX_NOTE = 1500                      # 알림 한 건 상한(글자)


# ---------------------------------------------------------------- 설정

@dataclass
class Config:
    recorder: str                                   # 녹음기 녹음 폴더 (예: E:\RECORDER)
    archive: str                                    # 보관 폴더 (예: D:\recordings)
    batch_args: list[str] = field(default_factory=lambda: ["--remote", "studio"])
    notify: str = "ssh-remind:studio"               # ssh-remind:<host> | jaix | none
    remind_script: str = "dev/hermes-slackbot/scripts/remind.py"   # ssh-remind: 원격 홈 기준 경로
    remind_python: str = "python3"
    every_min: int = 5
    retry_min: int = 60
    warn_free_gb: float = 100.0                     # 보관 디스크 남은 공간이 이보다 적으면 알림에 경고
    auto_move: bool = True                          # 이름이 승인된 녹음을 녹음기 처리완료로 옮김 (#40 3단계)
    processed_dir: str | None = None                # 기본: 녹음기 폴더의 부모\처리완료 (예: E:\처리완료)

    @property
    def out(self) -> Path:
        return Path(self.archive) / "_transcripts"

    @property
    def processed(self) -> Path:
        return Path(self.processed_dir) if self.processed_dir else Path(self.recorder).parent / "처리완료"


def load_config(path: Path | None = None) -> Config:
    path = path or CONFIG_FILE
    if not path.is_file():
        raise SystemExit(f"설정 없음: {path} — `rec2md ingest-service install ...`로 만든다")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return Config(**data)
    except (json.JSONDecodeError, TypeError) as e:
        raise SystemExit(f"설정을 읽을 수 없음: {path} — {e}") from None


def save_config(cfg: Config, path: Path | None = None) -> None:
    path = path or CONFIG_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(cfg), ensure_ascii=False, indent=1), encoding="utf-8")


def check_notify(spec: str) -> str:
    if spec in ("none", "jaix") or (spec.startswith("ssh-remind:") and spec.split(":", 1)[1]):
        return spec
    raise SystemExit(f"알림 방식을 모름: {spec} (ssh-remind:<호스트> | jaix | none)")


# ---------------------------------------------------------------- 잠금

class LockBusy(Exception):
    pass


@contextmanager
def lock(archive: Path):
    """보관 폴더 단위 배타 잠금. 이미 잡혀 있으면 LockBusy. 잠금 파일은 지우지 않는다(지우면 경합이 생긴다)."""
    archive.mkdir(parents=True, exist_ok=True)
    path = archive / LOCK_NAME
    f = open(path, "a+b")
    try:
        try:
            _lock_file(f)
        except OSError:
            raise LockBusy(f"다른 수집이 진행 중({path})") from None
        f.seek(0)
        f.truncate()
        f.write(f"{os.getpid()} {datetime.now().isoformat(timespec='seconds')}\n".encode())
        f.flush()
        try:
            yield
        finally:
            _unlock_file(f)
    finally:
        f.close()


def lock_busy(archive: Path) -> bool:
    try:
        with lock(archive):
            return False
    except LockBusy:
        return True


if os.name == "nt":
    import msvcrt

    def _lock_file(f) -> None:
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)   # 실패하면 OSError

    def _unlock_file(f) -> None:
        f.seek(0)
        try:
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
else:
    import fcntl

    def _lock_file(f) -> None:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock_file(f) -> None:
        fcntl.flock(f.fileno(), fcntl.LOCK_UN)


# ---------------------------------------------------------------- 한 번 돌기

def listing(recorder: Path) -> list[list]:
    """녹음 폴더 목록(이름·크기). 파일 내용은 읽지 않는다. 녹음기는 시계가 없어 시각은 쓰지 않는다."""
    return [[p.name, p.stat().st_size] for p in ig.media_files(recorder)]


def load_state(archive: Path) -> dict:
    try:
        return json.loads((archive / SERVICE_STATE).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(archive: Path, state: dict) -> None:
    (archive / SERVICE_STATE).write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


def should_run(state: dict, current: list, retry_min: int, now: datetime) -> str | None:
    """돌 이유. None이면 건너뛴다(녹음기를 다시 읽지 않는다)."""
    if state.get("listing") != current:
        return "녹음기 목록이 바뀜"
    if state.get("ok"):
        return None
    try:
        last = datetime.fromisoformat(state["time"])
    except (KeyError, ValueError):
        return "이전 실행 기록이 없음"
    return "지난번 실패 — 다시 시도" if now - last >= timedelta(minutes=retry_min) else None


@dataclass
class Outcome:
    received: list[ig.Entry] = field(default_factory=list)
    failed_copy: list[ig.Entry] = field(default_factory=list)
    known: int = 0
    retried: list[str] = field(default_factory=list)   # 이번에 받지 않았지만 이번 batch가 전사한 보관 이름
                                                        # (예전 실패, 손으로 받아 둔 것, 끊긴 실행이 남긴 것)
    copy_error: str | None = None       # 공간 부족처럼 복사 전체를 막은 문제
    batch_error: str | None = None


def ingest_once(rec: Path, arc: Path, out: Path, batch_args: list[str], run_batch: bool = True) -> Outcome:
    """받기 → 전사. 녹음기에는 쓰지 않는다. 잠금은 부르는 쪽이 잡는다."""
    from . import cmd_ingest
    manifest = ig.load_manifest(arc)
    entries = ig.plan(rec, arc, manifest)
    ig.adopt_existing(entries, arc, manifest)
    ig.save_manifest(arc, manifest)
    res = Outcome(known=sum(1 for e in entries if e.kind == ig.KNOWN))
    before = _read_json(out / ".rec2md-state.json")
    todo = [e for e in entries if e.kind in ig.COPY]
    try:
        res.failed_copy = cmd_ingest._copy_all(entries, arc, manifest)
    except SystemExit as ex:     # 공간 부족 등
        res.copy_error = str(ex.code)
    res.received = [e for e in todo if e.kind == ig.KNOWN]
    if run_batch and any(p.suffix.lower() in ig.MEDIA_EXTS for p in arc.iterdir() if p.is_file()):
        res.batch_error = cmd_ingest._run_batch(arc, out, batch_args)
    # batch가 이번에 손댄 파일(상태 항목이 새로 생겼거나 바뀜)을 모두 요약에 넣는다
    after = _read_json(out / ".rec2md-state.json")
    got = {e.dest for e in res.received}
    res.retried = sorted(n for n, st in after.items()
                         if n not in got and isinstance(st, dict) and st != before.get(n))
    return res


# ---------------------------------------------------------------- 판단 받기 (#40 3단계)
#
# studio의 Hermes는 archive-pc에서 명령을 부르지 않고 판단 파일을 `<보관>/_transcripts/_decisions/`에 scp로 넣는다
# (한글 인자를 ssh로 Windows에 넘기면 깨지기 쉽고, 색인 쓰기를 이 서비스의 잠금 안에서만 하려고).
# 파일 형식(JSON): {"version": 1, "archive_name": "REC00001.MP3", "agent": {date, date_precision, date_confidence,
#   date_evidence, topic, attendee_type, summary, proposed_name}, "approve": true, "by": "hermes"|"user", "id": "..."}
# 반영한 파일은 `_decisions/applied/`로, 반영하지 못한 파일은 `_decisions/rejected/`로 옮기고 이유를 `.why`에 남긴다.

DECISIONS = "_decisions"


def pending_decisions(out: Path) -> list[Path]:
    d = out / DECISIONS
    return sorted(p for p in d.glob("*.json") if p.is_file()) if d.is_dir() else []


def apply_decisions(out: Path, arc: Path) -> list[dict]:
    """판단 파일을 색인에 반영한다(index set + approve). 잠금은 부르는 쪽이 잡는다."""
    from . import index as ix
    files = pending_decisions(out)
    if not files:
        return []
    if not (out / ix.INDEX_JSON).is_file():
        ix.build(out, [arc])
    idx = ix.load_index(out)
    results = []
    for f in files:
        r = {"file": f.name}
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            if not isinstance(d, dict) or d.get("version") != 1 or not d.get("archive_name"):
                raise ValueError("형식이 다름(version 1, archive_name 필요)")
            r.update(archive_name=d["archive_name"], by=d.get("by"), id=d.get("id"))
            item = _find(idx, d["archive_name"])
            if item.get("stale") or item.get("conflict") or item.get("missing"):
                raise ValueError("색인 항목이 stale·conflict·missing — 사람이 정리해야 함")
            raw = d.get("agent") or {}
            if not isinstance(raw, dict):
                raise ValueError("agent는 객체여야 함")
            agent = {k: v for k, v in raw.items() if k in ix.AGENT_FIELDS}
            if isinstance(agent.get("date_evidence"), list):
                agent["date_evidence"] = "; ".join(map(str, agent["date_evidence"]))
            bad = [k for k, v in agent.items() if v is not None and not isinstance(v, str)]
            if bad:
                raise ValueError(f"문자열이어야 하는 칸: {', '.join(bad)}")
            trial = copy.deepcopy(item)      # 검사를 다 통과해야 색인에 반영한다(중간에 실패하면 그대로)
            ix.set_agent(trial, **agent)
            approve = bool(d.get("approve"))
            if approve and not (trial["agent"].get("topic") and trial["agent"].get("date")):
                raise ValueError("승인하려면 날짜와 주제가 있어야 함")
            trial["approved"] = approve
            item.clear()
            item.update(trial)
            r.update(approved=approve, name=ix.proposed(item))
            dest = "applied"
        except (Exception, SystemExit) as e:   # 어떤 잘못된 파일도 다른 판단과 다음 주기를 막지 않게 이 파일만 rejected로
            r["error"] = str(e.code if isinstance(e, SystemExit) else f"{e}" or type(e).__name__)
            dest = "rejected"
        results.append(r)
        target = out / DECISIONS / dest
        target.mkdir(exist_ok=True)
        os.replace(f, _unique(target / f.name))
        if dest == "rejected":
            _unique(target / (f.stem + ".why")).write_text(r["error"], encoding="utf-8")
    ix.save_json(out / ix.INDEX_JSON, idx)
    ix.write_md(out, idx)
    return results


def _find(idx: dict, name: str) -> dict:
    hits = [i for i in idx.get("items", []) if name in (i.get("source"), i.get("stem"))]
    if not hits:
        raise ValueError(f"색인에 없음: {name}")
    return hits[0]


def _unique(p: Path) -> Path:
    n, cand = 2, p
    while cand.exists():
        cand = p.with_name(f"{p.stem}-{n}{p.suffix}")
        n += 1
    return cand


# ---------------------------------------------------------------- 승인된 녹음 자동 옮기기 (#40 3단계)
#
# 사용자 결정(2026-12-10): 이름이 정해진 녹음은 녹음기 처리완료로 자동으로 옮긴다(녹음기에는 시각이 없어 쌓이면
# 구분할 수 없다). 규칙은 수동 `ingest --move-processed`와 같다 — 같은 디스크 안의 이름 바꾸기만, 지우기 없음,
# 보관본·녹음기 파일 sha1과 전사 done이 모두 맞아야 한다. 이름은 승인 이름에서 연번을 뗀 `REC_<날짜>_<주제>`.
# 승인되지 않은 녹음은 옮기지 않는다(수동 명령과 달리 "원래 이름으로 옮기기"도 하지 않는다).

def move_candidates(cfg: Config, current: list) -> list[ig.Entry]:
    """녹음기에 아직 있고(목록의 이름·크기가 매니페스트와 같음), 승인 이름이 있고, 전사가 끝났고, 아직 옮기지 않은 녹음.
    녹음기 파일은 읽지 않는다(목록만)."""
    arc, out = Path(cfg.archive), cfg.out
    if not (arc / ig.MANIFEST).is_file():
        return []
    manifest = ig.load_manifest(arc)
    on_recorder = {name: size for name, size in current}
    rec = Path(cfg.recorder)
    res = []
    for key, r in manifest["files"].items():
        src = r.get("source_name")
        if r.get("moved_to"):
            continue
        if not src or on_recorder.get(src) != r.get("size"):
            continue
        if ig.processed_name(ig.topic_stem(out, r["name"]), Path(src).suffix) is None:
            continue   # 승인 이름 없음
        if not ig.transcribed(out, r["name"]):
            continue
        res.append(ig.Entry(rec / src, r["size"], r.get("quick") or "", ig.KNOWN, r["name"], key=key))
    return res


def move_approved(cfg: Config, cands: list[ig.Entry], skip: set) -> tuple[list[dict], list[dict]]:
    """후보마다 빠른 지문(128KB)으로 같은 녹음인지 보고 옮긴다. 지문이 다르면 번호를 다시 쓴 다른 녹음이므로
    건너뛰고 (이름, 크기)를 skip에 넣어 같은 목록에서는 다시 읽지 않는다."""
    from . import cmd_ingest
    arc, out, dest = Path(cfg.archive), cfg.out, cfg.processed
    rec = Path(cfg.recorder)
    moved, problems = [], []
    todo = [e for e in cands if (e.src.name, e.size) not in skip]
    if not todo:
        return moved, problems
    try:
        cmd_ingest._check_dest(rec, dest)
    except SystemExit as e:
        return moved, [{"recorder_name": e2.src.name, "error": str(e.code)} for e2 in todo]
    manifest = ig.load_manifest(arc)
    ok = []
    for e in todo:
        try:
            same = ig.quick_fp(e.src, e.size) == e.quick
        except OSError as ex:
            problems.append({"recorder_name": e.src.name, "error": f"읽기 실패: {ex}"})
            continue
        if not same:
            skip.add((e.src.name, e.size))
            problems.append({"recorder_name": e.src.name, "error": "녹음기 파일이 보관본과 다른 녹음(번호 재사용?) — 옮기지 않음"})
            continue
        ok.append(e)
    if not ok:
        return moved, problems
    n_moves = len(manifest.get("moves", []))
    _, skipped = cmd_ingest._move_all(ok, arc, manifest, out, dest, rename=True)
    for m in manifest.get("moves", [])[n_moves:]:
        moved.append({"recorder_name": Path(m["from"]).name, "to": m["to"], "archive_name": m["archive_name"]})
    problems += [{"recorder_name": name, "error": why} for name, why in skipped]
    return moved, problems


# ---------------------------------------------------------------- 요약 파일 (Hermes 등이 읽는 연결 지점)

def build_report(cfg: Config, res: Outcome, started: datetime, host: str | None = None) -> dict:
    """`<보관>/_transcripts/ingest-report.json`에 남길 내용. 녹취 본문은 넣지 않는다(경로만).
    index 항목의 agent 블록(날짜·주제·확신도)은 사람이나 에이전트가 채운 뒤에만 값이 있다."""
    arc, out = Path(cfg.archive), cfg.out
    manifest = ig.load_manifest(arc)
    state = _read_json(out / ".rec2md-state.json")
    index = _index_items(out, arc)
    by_name = {r["name"]: r for r in manifest["files"].values()}
    targets = [(e.dest, e.src.name, e.size, e.sha1, True) for e in res.received]
    targets += [(n, by_name.get(n, {}).get("source_name"), by_name.get(n, {}).get("size"),
                 by_name.get(n, {}).get("sha1"), False)
                for n in res.retried if n not in {t[0] for t in targets}]
    files = []
    for name, recorder_name, size, sha1, new in targets:
        st = state.get(name) if isinstance(state.get(name), dict) else {}
        stem = st.get("outputs") or Path(name).stem
        item = index.get(name, {})
        a = item.get("agent") or {}
        files.append({
            "archive_name": name,
            "recorder_name": recorder_name,
            "new": new,
            "size": size,
            "sha1": sha1,
            "duration_sec": st.get("sec"),
            "transcript": {
                "status": st.get("status", "pending"),
                "error": st.get("error"),
                "segments": str(out / f"{stem}.segments.json") if ig.transcribed(out, name) else None,
                "raw_md": str(out / f"{stem}.raw.md") if (out / f"{stem}.raw.md").is_file() else None,
            },
            "index": {
                "proposed_name": _proposed(item) if item else None,
                "date": a.get("date"), "date_precision": a.get("date_precision"),
                "date_confidence": a.get("date_confidence"), "topic": a.get("topic"),
                "approved": bool(item.get("approved")), "stale": bool(item.get("stale")),
                "conflict": bool(item.get("conflict")),
            } if item else None,
        })
    free = shutil.disk_usage(arc).free if arc.is_dir() else None
    failed = [{"recorder_name": e.src.name, "stage": "copy", "error": e.error} for e in res.failed_copy]
    failed += [{"recorder_name": f["recorder_name"] or f["archive_name"], "stage": "transcribe", "error": f["transcript"]["error"]}
               for f in files if f["transcript"]["status"] == "failed"]
    return {
        "version": 1,
        "host": host or _hostname(),
        "started": started.astimezone().isoformat(timespec="seconds"),
        "finished": datetime.now().astimezone().isoformat(timespec="seconds"),
        "recorder": cfg.recorder,
        "archive": str(arc),
        "transcripts": str(out),
        "index": str(out / "index.json") if (out / "index.json").is_file() else None,
        "files": files,
        "received": sum(1 for f in files if f["new"]),
        "already_had": res.known,
        "transcribed": sum(1 for f in files if f["transcript"]["segments"]),
        "failed": failed,
        "copy_error": res.copy_error,
        "batch_error": res.batch_error,
        "disk": {"archive_free_gb": round(free / 2**30, 1) if free is not None else None,
                 "warn_below_gb": cfg.warn_free_gb,
                 "low": free is not None and free < cfg.warn_free_gb * 2**30},
        "next_steps": ("이름 판단은 studio의 에이전트(rec2md placement)나 사람이 하고 판단 파일을 _decisions/에 넣는다. "
                       "승인된 녹음은 다음 주기에 녹음기 처리완료로 옮긴다(auto_move)"),
    }


def write_report(out: Path, report: dict) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    p = out / REPORT_NAME
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)
    return p


def _read_json(p: Path) -> dict:
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _index_items(out: Path, arc: Path) -> dict:
    """색인을 기계적으로 갱신(전사 출력만 읽음, 빠름)하고 원본 이름 → 항목. 실패해도 요약은 남긴다."""
    from . import index as ix
    if not any(out.glob(f"*{ix.SEG_SUFFIX}")):
        return {}
    try:
        idx = ix.build(out, [arc])
    except Exception as e:   # 색인은 부가 정보다
        from .cli import log
        log(f"색인 갱신 실패(요약에는 빠짐): {type(e).__name__}: {e}")
        idx = _read_json(out / ix.INDEX_JSON)
    return {i["source"]: i for i in idx.get("items", []) if isinstance(i, dict) and i.get("source")}


def _proposed(item: dict) -> str | None:
    from . import index as ix
    try:
        return ix.proposed(item)
    except Exception:
        return None


def _hostname() -> str:
    import socket
    return socket.gethostname()


# ---------------------------------------------------------------- 알림

def message(report: dict, report_path: Path) -> str | None:
    """알림 한 줄(본문 없음). 새로 받은 것도 문제도 없으면 None(보내지 않음)."""
    rec, failed = report["received"], report["failed"]
    retried = sum(1 for f in report["files"] if not f["new"])
    problems = [x for x in (report.get("copy_error"), report.get("batch_error")) if x]
    low = report["disk"]["low"]
    if not rec and not retried and not failed and not problems and not low:
        return None
    parts = [f"rec2md 녹음기 수집 끝({report['host']}): 새 녹음 {rec}개 받음"
             + (f"(먼저 받아 둔 {retried}개도 전사)" if retried else "")
             + f", 전사 {report['transcribed']}개, 실패 {len(failed)}개."]
    if failed:
        parts.append("실패: " + ", ".join(f"{f['recorder_name']}({'복사' if f['stage'] == 'copy' else '전사'})"
                                         for f in failed[:10]) + (" 외" if len(failed) > 10 else "") + ".")
    if report.get("copy_error"):
        parts.append(f"받기 중단: {report['copy_error']}.")
    if report.get("batch_error") and not any(f["stage"] == "transcribe" for f in failed):
        parts.append(f"전사 문제: {str(report['batch_error'])[:200]}.")
    if low:
        parts.append(f"보관 디스크 남은 공간 {report['disk']['archive_free_gb']}GB(경고 기준 "
                     f"{report['disk']['warn_below_gb']:g}GB).")
    parts.append(f"이름이 정해지면(Hermes 판단 또는 답) 녹음기 처리완료로 옮김. 요약: {report_path}")
    text = " ".join(parts)
    return text if len(text) <= MAX_NOTE else text[:MAX_NOTE - 1] + "…"


def auto_message(decisions: list[dict], moved: list[dict], problems: list[dict]) -> str | None:
    """판단 반영·자동 옮기기 결과 한 줄(본문 없음). 아무 일도 없으면 None."""
    parts = []
    if decisions:
        ok = [d for d in decisions if not d.get("error")]
        bad = [d for d in decisions if d.get("error")]
        parts.append(f"이름 판단 반영 {len(ok)}건" + (f"(반영 못 함 {len(bad)}건: "
                     + ", ".join(f"{d.get('archive_name') or d['file']}" for d in bad[:5]) + ")" if bad else "") + ".")
    if moved:
        parts.append(f"녹음기 처리완료로 옮김 {len(moved)}개: "
                     + ", ".join(f"{m['recorder_name']} → {Path(m['to']).name}" for m in moved[:10])
                     + (" 외" if len(moved) > 10 else "") + ".")
    if problems:
        parts.append(f"옮기지 못함 {len(problems)}개: " + ", ".join(f"{p['recorder_name']}({p['error'][:60]})"
                                                             for p in problems[:5]) + ".")
    return " ".join(parts) or None


def add_auto(report: dict, decisions: list[dict], moved: list[dict], problems: list[dict], now: datetime) -> dict:
    """요약 파일에 이번 판단 반영·옮기기 결과를 붙인다. 수집 없이 옮기기만 한 실행은 앞 요약에 덧붙인다."""
    t = now.astimezone().isoformat(timespec="seconds")
    for key, rows in (("decisions", decisions), ("moved", moved), ("move_problems", problems)):
        if rows:
            report[key] = [*report.get(key, []), *({**r, "time": t} for r in rows)]
    report["updated"] = t
    return report


def remind_command(cfg: Config, text: str) -> list[str]:
    """알림을 보내는 명령(셸 없이 부를 인자 리스트). ssh-remind는 원격(studio)의 Hermes 리마인더를 1분 뒤로 건다.
    한글이 Windows ssh 인자 변환에서 깨지지 않게 본문은 base64로 넘기고 원격 python이 푼다.
    ssh 비대화형 셸의 PATH에는 ~/.local/bin이 없어 remind.py가 hermes를 못 찾는다(2026-12-11). 앞에 붙여 준다."""
    kind = cfg.notify
    if kind == "jaix":
        return ["jaix", "hermes", "remind", "in 1m", text]
    if kind.startswith("ssh-remind:"):
        from .remote import SSH_OPTS
        host = kind.split(":", 1)[1]
        b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
        py = shlex.quote(cfg.remind_python)
        decode = (f"{py} -c 'import base64,sys; sys.stdout.write(base64.b64decode(sys.argv[1]).decode())' "
                  f"{b64}")
        cmd = (f"PATH=\"$HOME/.local/bin:$PATH\" "
               f"{py} {shlex.quote(cfg.remind_script)} 'in 1m' \"$({decode})\"")
        return ["ssh", "-n", *SSH_OPTS, host, cmd]
    raise ValueError(kind)


def notify(cfg: Config, text: str, run=None) -> str | None:
    """보내고 문제가 있으면 그 설명을 돌려준다. 알림이 실패해도 수집 결과(요약 파일·로그)는 남아 있다."""
    if cfg.notify == "none":
        return None
    from .remote import run_captured
    run = run or run_captured
    argv = remind_command(cfg, text)
    try:
        r = run(argv, timeout=120)
    except OSError as e:
        return f"알림 명령 실행 실패: {e}"
    if r.returncode != 0:
        return f"알림 실패(exit {r.returncode}): {(r.stderr or r.stdout).strip()[:300]}"
    return None


# ---------------------------------------------------------------- 로그

@contextmanager
def log_to(path: Path):
    """예약 작업은 창이 없으므로 stdout·stderr를 날짜별 로그 파일에 덧붙인다."""
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a", encoding="utf-8", buffering=1)
    old = sys.stdout, sys.stderr
    sys.stdout = sys.stderr = f
    try:
        print(f"\n==== {datetime.now().isoformat(timespec='seconds')} pid {os.getpid()}", flush=True)
        yield
    finally:
        sys.stdout, sys.stderr = old
        f.close()


def log_path(cfg: Config, now: datetime | None = None) -> Path:
    return Path(cfg.archive) / LOG_DIR / f"ingest-service-{(now or datetime.now()):%Y%m}.log"


# ---------------------------------------------------------------- 작업 스케줄러

def task_xml(exe: str, every_min: int, start: datetime, config: Path | None = None) -> str:
    """주기 실행 작업. 사용자가 로그온해 있을 때만(ssh 키·사용자 프로필이 필요), 창 없이(conhost --headless),
    이미 돌고 있으면 새로 띄우지 않음(IgnoreNew). 한 번에 24시간을 넘기면 멈춘다(걸린 실행이 영영 막지 않게)."""
    args = f'--headless "{exe}" ingest-service run'
    if config is not None:
        args += f' --config "{config}"'
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>rec2md: 녹음기가 꽂혀 있으면 새 녹음을 받아 전사하고 알린다 (이슈 #40). 해제: rec2md ingest-service uninstall</Description>
  </RegistrationInfo>
  <Triggers>
    <TimeTrigger>
      <Repetition>
        <Interval>PT{int(every_min)}M</Interval>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
      <StartBoundary>{start:%Y-%m-%dT%H:%M:%S}</StartBoundary>
      <Enabled>true</Enabled>
    </TimeTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings><StopOnIdleEnd>false</StopOnIdleEnd><RestartOnIdle>false</RestartOnIdle></IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <ExecutionTimeLimit>PT24H</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>conhost.exe</Command>
      <Arguments>{escape(args)}</Arguments>
    </Exec>
  </Actions>
</Task>
"""


def schtasks_create(xml_path: Path, name: str = TASK_NAME) -> list[str]:
    return ["schtasks", "/Create", "/TN", name, "/XML", str(xml_path), "/F"]


def schtasks_delete(name: str = TASK_NAME) -> list[str]:
    return ["schtasks", "/Delete", "/TN", name, "/F"]


def schtasks_query(name: str = TASK_NAME) -> list[str]:
    return ["schtasks", "/Query", "/TN", name, "/V", "/FO", "LIST"]


def rec2md_exe() -> str:
    """예약 작업에 넣을 rec2md 실행 파일. uv tool 설치면 ~/.local/bin/rec2md(.exe)."""
    found = shutil.which("rec2md")
    if found:
        return str(Path(found).resolve())
    argv0 = Path(sys.argv[0])
    return str(argv0.resolve()) if argv0.exists() else "rec2md"
