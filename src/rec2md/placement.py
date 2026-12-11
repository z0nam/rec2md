"""전사 뒤 '이름 정하기·폴더에 넣기'를 에이전트(studio의 Hermes 슬랙 봇)가 하도록 돕는 부품 (#40 3단계).

역할 나누기:
- archive-pc(`ingest-service`): 받기·전사·요약 파일, 그리고 `_transcripts/_decisions/`에 들어온 판단 파일을 색인에 반영하고
  승인된 녹음을 녹음기 처리완료로 옮긴다. 색인과 녹음기에 쓰는 일은 모두 거기서 잠금 안에서 한다.
- studio(`rec2md placement`, 이 모듈): 요약·색인·전사본을 scp로 가져오고(읽기), 에이전트의 판단을 판단 파일로 만들어
  scp로 넣고, 전사본을 studio의 폴더(예: 구글 드라이브 마운트)에 복사한다. archive-pc에서 명령을 부르지 않는다.
  한글 인자를 ssh로 Windows에 넘기면 깨지기 쉽다(scp 파일 이름은 양방향 그대로 유지됨, PLAN 실측).

안전장치(에이전트가 프롬프트를 잘못 읽어도 CLI가 막는다):
- `--by hermes`로 승인하려면 날짜 확신도 high·정밀도 day·주제가 있어야 한다. 아니면 `ask`로 사용자에게 묻는다.
- `--by hermes`로 폴더에 넣으려면 그 폴더가 규칙 파일의 '넣어도 되는 곳' 아래여야 하고 이미 있어야 한다.
- 폴더에 넣을 때 덮어쓰지 않는다(`_2`). 넣는 것은 전사본(`<날짜>_<주제>.md`)과 녹음 파일(`REC_<날짜>_<주제>.MP3`,
  2026-12-10 사용자 결정)이다. 녹음 파일은 보관본을 scp로 가져와 매니페스트의 크기·sha1과 맞을 때만 넣는다.
  끄려면 설정 `copy_media: false` 또는 `decide --no-media`.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from . import index as ix

CONFIG_FILE = Path.home() / ".config" / "rec2md" / "placement.json"
RULES_TEMPLATE = """# rec2md 녹취 배치 규칙

에이전트(Hermes)가 녹취 전사본을 넣을 폴더를 고를 때 보는 표다. 사람이 고친다.
표에 없는 주제는 에이전트가 판단하되, 아래 '넣어도 되는 곳' 밖이면 자동으로 넣지 않고 묻는다.

## 넣어도 되는 곳

여기 적은 곳은 공유 여부와 관계없이 자동으로 넣어도 되는 곳이다(공유 드라이브라도 적으면 허용). 적지 않은 공유 폴더·외부 기관 폴더는 매번 묻는다.

- ~/Drive/녹취

## 키워드 → 폴더

| 키워드 | 폴더 | 메모 |
|---|---|---|
| 가상과제 | ~/Drive/녹취/가상과제 | 예시 — 지우고 실제 규칙을 쓴다 |
"""


@dataclass
class Config:
    host: str = "archive-pc"                   # 녹음 보관 PC (ssh 별칭)
    archive: str = "D:/recordings"         # 그 PC의 보관 폴더(슬래시로)
    rules: str = str(Path.home() / ".config" / "rec2md" / "placement-rules.md")
    state_dir: str = str(Path.home() / ".local" / "state" / "rec2md" / "placement")
    copy_media: bool = True                  # 폴더에 넣을 때 녹음 파일도 같이 (보관본 사본)

    @property
    def remote_out(self) -> str:
        return f"{self.archive.rstrip('/')}/_transcripts"

    @property
    def state(self) -> Path:
        return Path(self.state_dir).expanduser()


def load_config(path: Path | None = None) -> Config:
    path = path or CONFIG_FILE
    if not path.is_file():
        raise SystemExit(f"설정 없음: {path} — `rec2md placement init --host <PC> --archive <보관 폴더>`")
    try:
        return Config(**json.loads(path.read_text(encoding="utf-8")))
    except (json.JSONDecodeError, TypeError) as e:
        raise SystemExit(f"설정을 읽을 수 없음: {path} — {e}") from None


def save_config(cfg: Config, path: Path | None = None) -> None:
    path = path or CONFIG_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(cfg), ensure_ascii=False, indent=1), encoding="utf-8")


def host(cfg: Config):
    from .remote import Host
    return Host(cfg.host)


# ---------------------------------------------------------------- 가져오기(읽기)

def fetch(cfg: Config, name: str, h=None) -> Path:
    """`<보관>/_transcripts/<name>`을 상태 폴더 cache/로 가져온다."""
    h = h or host(cfg)
    dst = cfg.state / "cache"
    dst.mkdir(parents=True, exist_ok=True)
    h.scp([f"{cfg.host}:{cfg.remote_out}/{name}"], str(dst / name))
    return dst / name


def fetch_media(cfg: Config, name: str, h=None) -> Path:
    """보관본 녹음 `<보관>/<name>`을 가져와 매니페스트의 크기·sha1로 확인한다. 맞지 않으면 지우고 실패.
    (보관 PC가 매니페스트와 함께 쓴 값이라, 전송 중 잘림·손상을 잡는다)"""
    from . import ingest as ig
    h = h or host(cfg)
    dst = cfg.state / "cache" / "media"
    dst.mkdir(parents=True, exist_ok=True)
    man_path = dst / ig.MANIFEST
    h.scp([f"{cfg.host}:{cfg.archive.rstrip('/')}/{ig.MANIFEST}"], str(man_path))
    files = json.loads(man_path.read_text(encoding="utf-8")).get("files", {})
    rec = next((r for r in files.values() if r.get("name") == name), None)
    if rec is None:
        raise SystemExit(f"보관 매니페스트에 없음: {name} — 녹음 파일을 넣지 않는다")
    part = dst / f"{name}.part"
    part.unlink(missing_ok=True)
    h.scp([f"{cfg.host}:{cfg.archive.rstrip('/')}/{name}"], str(part))
    size = part.stat().st_size
    if size != rec["size"] or ig.full_sha1(part) != rec["sha1"]:
        part.unlink()
        raise SystemExit(f"녹음 파일 확인 실패(크기 {size} / 기대 {rec['size']} 또는 sha1 다름): {name}")
    return part


def load_index(cfg: Config, h=None, refresh: bool = True) -> dict:
    p = fetch(cfg, ix.INDEX_JSON, h) if refresh else cfg.state / "cache" / ix.INDEX_JSON
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"items": []}


# ---------------------------------------------------------------- 장부(무엇을 판단했고 무엇을 물었나)

def load_ledger(cfg: Config) -> dict:
    try:
        d = json.loads((cfg.state / "ledger.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        d = {}
    d.setdefault("items", {})
    d.setdefault("asks", [])
    return d


def save_ledger(cfg: Config, d: dict) -> None:
    cfg.state.mkdir(parents=True, exist_ok=True)
    tmp = cfg.state / "ledger.json.tmp"
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, cfg.state / "ledger.json")


def open_asks(ledger: dict) -> list[dict]:
    return [a for a in ledger["asks"] if not a.get("resolved")]


def todo(idx: dict, ledger: dict) -> list[dict]:
    """판단할 항목: 전사가 끝났고(색인에 있음), 승인 전이고, stale·conflict·missing이 아니고, 아직 판단·질문하지 않은 것."""
    asked = {a["name"] for a in open_asks(ledger)}
    res = []
    for i in idx.get("items", []):
        if not isinstance(i, dict) or i.get("approved") or i.get("stale") or i.get("conflict") or i.get("missing"):
            continue
        src = i.get("source")
        if not src or src in asked or ledger["items"].get(src, {}).get("decision"):
            continue
        res.append(i)
    return sorted(res, key=lambda i: i.get("source", ""))


def watch_lines(idx: dict, ledger: dict) -> list[str]:
    """모니터용 출력: 바뀔 때만 에이전트가 돈다. 시각처럼 매번 바뀌는 값은 넣지 않는다."""
    lines = [f"판단할 녹취: {i['source']} ({_dur(i.get('duration'))})" for i in todo(idx, ledger)]
    lines += [f"답 기다림: 녹취 {a['n']} {a['name']}" for a in open_asks(ledger)]
    return lines


def _dur(sec) -> str:
    if not sec:
        return "길이 모름"
    sec = int(sec)
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


# ---------------------------------------------------------------- 규칙 파일

def load_rules(cfg: Config) -> tuple[list[Path], list[dict]]:
    """규칙 파일에서 '넣어도 되는 곳' 목록과 키워드 표. 파일이 없으면 둘 다 비어 있다(자동 배치 없음)."""
    p = Path(cfg.rules).expanduser()
    try:
        text = p.read_text(encoding="utf-8")
    except OSError:
        return [], []
    roots, rows, section = [], [], None
    for line in text.splitlines():
        if line.startswith("## "):
            section = "roots" if "넣어도 되는 곳" in line else "table" if "키워드" in line else None
            continue
        if section == "roots" and line.startswith("- "):
            roots.append(Path(line[2:].strip().strip("`")).expanduser())
        elif section == "table" and line.startswith("|") and not re.match(r"^\|\s*-", line):
            cells = [c.strip().strip("`") for c in line.strip().strip("|").split("|")]
            if len(cells) >= 2 and cells[0] and cells[0] != "키워드":
                rows.append({"keyword": cells[0], "folder": str(Path(cells[1]).expanduser()),
                             "memo": cells[2] if len(cells) > 2 else ""})
    return roots, rows


def allowed(folder: Path, roots: list[Path]) -> bool:
    """folder가 roots 중 하나이거나 그 아래인가. 이름 문자열이 아니라 파일 시스템 정체(samefile)로 본다 —
    구글 드라이브 마운트의 한글 이름은 NFD라 `ls`에서 복사한 경로와 손으로 쓴 경로의 글자가 달라도 같은 폴더이고,
    정규화를 구분하는 파일 시스템에서는 글자만 같은 다른 폴더를 허용하지 않는다."""
    try:
        f = folder.expanduser().resolve()
    except OSError:
        return False
    real_roots = [r.expanduser() for r in roots if r.expanduser().is_dir()]
    for anc in (f, *f.parents):
        for r in real_roots:
            try:
                if os.path.samefile(anc, r):
                    return True
            except OSError:
                continue
    return False


# ---------------------------------------------------------------- 판단 → 판단 파일 + 폴더에 넣기

def check_decision(agent: dict, approve: bool, by: str) -> None:
    item = {"agent": {}}
    ix.set_agent(item, **agent)                    # 형식 검사(틀리면 SystemExit)
    a = item["agent"]
    if approve and not (a.get("date") and a.get("topic")):
        raise SystemExit("승인하려면 날짜와 주제가 필요함")
    if approve and by == "hermes" and not (a.get("date_confidence") == "high" and a.get("date_precision") == "day"):
        raise SystemExit("에이전트 자동 승인은 날짜 확신도 high·정밀도 day일 때만 — 애매하면 `rec2md placement ask`로 묻는다")


def decision_doc(name: str, agent: dict, approve: bool, by: str) -> dict:
    return {"version": 1, "id": f"{datetime.now():%Y%m%d%H%M%S}-{uuid.uuid4().hex[:6]}", "archive_name": name,
            "agent": {k: v for k, v in agent.items() if v is not None}, "approve": approve, "by": by,
            "time": datetime.now().astimezone().isoformat(timespec="seconds")}


def send_decision(cfg: Config, doc: dict, h=None) -> Path:
    """판단 파일을 로컬 sent/에 남기고 archive-pc `_decisions/`로 보낸다. 반영은 그쪽 다음 주기(5분 안)."""
    h = h or host(cfg)
    sent = cfg.state / "sent"
    sent.mkdir(parents=True, exist_ok=True)
    p = sent / f"{doc['id']}.json"
    p.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    h.scp([str(p)], f"{cfg.host}:{cfg.remote_out}/_decisions/{p.name}")
    return p


def place(src: Path, folder: Path, base: str, ext: str = ".md", move: bool = False) -> Path:
    """파일을 폴더에 `<base><ext>`로 넣는다(전사본은 복사, 가져온 녹음 사본은 옮김). 덮어쓰지 않는다(`_2`)."""
    if not folder.is_dir():
        raise SystemExit(f"폴더 없음: {folder} — 만들지 않는다(사람이 만들거나 규칙을 고친다)")
    base = ix.sanitize(base) or "녹취"
    target, n = folder / f"{base}{ext}", 2
    while target.exists():
        target, n = folder / f"{base}_{n}{ext}", n + 1
    (shutil.move if move else shutil.copy2)(str(src), str(target))
    return target


def media_base(base: str) -> str:
    """녹음 파일 이름(확장자 없음): 처리완료와 같은 `REC_<날짜>_<주제>`."""
    return base if base.upper().startswith("REC_") else f"REC_{base}"


def ask_text(n: int, name: str, question: str, options: list[str]) -> str:
    letters = "ABC"
    lines = [f"[녹취 {n}] {name}: {question}"]
    lines += [f"{letters[i]}) {o}" for i, o in enumerate(options)]
    lines.append(f"답: `녹취 {n} A`처럼 보기를 고르거나, `녹취 {n} <직접 쓰기>`")
    return "\n".join(lines)
