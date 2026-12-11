"""rec2md ingest-service: 녹음기를 꽂으면 Windows가 알아서 받고(복사·sha1) 전사하고 알린다 (이슈 #40).

  rec2md ingest-service install --recorder E:\\RECORDER --archive D:\\recordings --dry-run   # 등록할 내용만 보기
  rec2md ingest-service install --recorder E:\\RECORDER --archive D:\\recordings             # 설정 저장 + 작업 스케줄러 등록
  rec2md ingest-service status                                                             # 설정·작업·잠금·마지막 요약
  rec2md ingest-service run [--dry-run] [--force]                                          # 한 번 돌기(작업 스케줄러가 부름)
  rec2md ingest-service uninstall                                                          # 작업 해제(설정·보관본은 둠)

- 작업 스케줄러가 `every`분(기본 5)마다 `run`을 부른다. 녹음기 폴더가 없으면 바로 끝난다.
  녹음 폴더 목록(이름·크기)이 지난번 성공 때와 같으면 녹음기를 읽지 않고 끝난다.
- 자동으로 하는 일: 받기 → 전사(`batch`, 기본 `--remote studio`) → 요약 파일(`<보관>/_transcripts/ingest-report.json`) → 알림.
- 이름 판단: 이 명령은 판단하지 않는다. studio의 Hermes(또는 사람)가 `rec2md placement decide`로 판단 파일을
  `<보관>/_transcripts/_decisions/`에 넣으면 다음 주기에 색인에 반영한다(index set + approve).
- 승인된 녹음은 녹음기 처리완료(`--processed-dir`, 기본 녹음기 폴더의 부모\\처리완료)로 자동으로 옮긴다(#40 3단계,
  2026-12-10 사용자 결정). 수동 `ingest --move-processed`와 같은 규칙(같은 디스크 이름 바꾸기, 지우기 없음,
  sha1·전사 done 확인, 이름 `REC_<날짜>_<주제>`). 승인되지 않은 녹음은 옮기지 않는다. 끄려면 `--no-auto-move`.
- 알림(`--notify`): `ssh-remind:studio`(기본) — studio의 Hermes 리마인더(hermes-slackbot `remind.py`)로 1분 뒤 내 슬랙 DM.
  `jaix` — 이 PC의 `jaix hermes remind`(이 PC에 Hermes 슬랙 봇이 연결돼 있어야 함). `none` — 로그와 요약 파일만.
  알림에는 녹취 본문을 넣지 않는다.
- 로그: `<보관>/_service/ingest-service-YYYYMM.log`. 잠금: `<보관>/.rec2md-ingest.lock`(수동 `rec2md ingest`와 공유).
"""

from __future__ import annotations

import argparse
import os
import subprocess
import traceback
from datetime import datetime, timedelta
from pathlib import Path

from . import ingest_service as sv


def main(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog="rec2md ingest-service", description="녹음기 자동 수집(Windows 작업 스케줄러)")
    sub = p.add_subparsers(dest="cmd", required=True)

    pi = sub.add_parser("install", help="설정을 저장하고 작업 스케줄러에 등록")
    pi.add_argument("--recorder", required=True, help="녹음기 녹음 폴더 (예: E:\\RECORDER)")
    pi.add_argument("--archive", required=True, help="보관 폴더 (예: D:\\recordings)")
    pi.add_argument("--remote", default="studio", help="전사를 맡길 맥 (기본 studio, 'none'이면 이 PC에서 전사)")
    pi.add_argument("--notify", default="ssh-remind:studio", help="ssh-remind:<호스트> | jaix | none")
    pi.add_argument("--every", type=int, default=5, help="확인 간격(분, 기본 5)")
    pi.add_argument("--warn-free-gb", type=float, default=100.0, help="보관 디스크 경고 기준(GB, 기본 100)")
    pi.add_argument("--processed-dir", help="이름이 승인된 녹음을 옮길 폴더 (녹음기와 같은 디스크, 기본: 녹음기 폴더의 부모\\처리완료)")
    pi.add_argument("--no-auto-move", action="store_true", help="승인된 녹음을 녹음기 처리완료로 자동으로 옮기지 않음")
    pi.add_argument("--dry-run", action="store_true", help="저장·등록하지 않고 설정과 작업 XML만 보여 줌")

    pu = sub.add_parser("uninstall", help="작업 스케줄러에서 해제 (설정·보관본은 그대로)")
    pu.add_argument("--dry-run", action="store_true")

    sub.add_parser("status", help="설정·작업·잠금·마지막 요약")

    pr = sub.add_parser("run", help="한 번 돌기 (작업 스케줄러가 부름)")
    pr.add_argument("--config", type=Path, help=f"설정 파일 (기본 {sv.CONFIG_FILE})")
    pr.add_argument("--dry-run", action="store_true", help="받을 것만 보여 주고 아무것도 쓰지 않음(로그 파일 아님, 화면)")
    pr.add_argument("--force", action="store_true", help="녹음기 목록이 그대로여도 돈다")
    pr.add_argument("--no-notify", action="store_true", help="알림 없이")
    pr.add_argument("--console", action="store_true", help="로그를 파일 대신 화면에")

    args = p.parse_args(argv)
    {"install": install, "uninstall": uninstall, "status": status, "run": run}[args.cmd](args)


# ---------------------------------------------------------------- install / uninstall / status

def _schtasks(argv: list[str]) -> subprocess.CompletedProcess:
    from .remote import run_captured
    return run_captured(argv, timeout=60)


def install(args, runner=None) -> None:
    if args.every < 1:
        raise SystemExit("--every는 1분 이상")
    batch = [] if args.remote == "none" else ["--remote", args.remote]
    cfg = sv.Config(recorder=args.recorder, archive=args.archive, batch_args=batch,
                    notify=sv.check_notify(args.notify), every_min=args.every, warn_free_gb=args.warn_free_gb,
                    auto_move=not getattr(args, "no_auto_move", False),
                    processed_dir=getattr(args, "processed_dir", None))
    exe = sv.rec2md_exe()
    xml = sv.task_xml(exe, cfg.every_min, datetime.now().replace(second=0, microsecond=0) + timedelta(minutes=1))
    xml_path = sv.CONFIG_FILE.with_name("ingest-service-task.xml")
    if args.dry_run:
        print(f"설정 → {sv.CONFIG_FILE}")
        print(_json(cfg))
        print(f"\n작업 XML → {xml_path}\n{xml}")
        print("등록 명령: " + " ".join(sv.schtasks_create(xml_path)))
        return
    if os.name != "nt" and runner is None:
        raise SystemExit("작업 스케줄러 등록은 Windows에서만 한다(--dry-run으로 내용은 볼 수 있음)")
    (cfg.out / sv.DECISIONS).mkdir(parents=True, exist_ok=True)
    sv.save_config(cfg)
    xml_path.write_text(xml, encoding="utf-16")
    r = (runner or _schtasks)(sv.schtasks_create(xml_path))
    if r.returncode != 0:
        raise SystemExit(f"작업 등록 실패(exit {r.returncode}): {(r.stderr or r.stdout).strip()}")
    print(f"등록함: 작업 '{sv.TASK_NAME}' — {cfg.every_min}분마다 {cfg.recorder} 확인 → {cfg.archive}")
    print(f"설정 {sv.CONFIG_FILE} · 상태 보기: rec2md ingest-service status · 해제: rec2md ingest-service uninstall")


def uninstall(args, runner=None) -> None:
    cmd = sv.schtasks_delete()
    if args.dry_run:
        print("해제 명령: " + " ".join(cmd))
        return
    if os.name != "nt" and runner is None:
        raise SystemExit("작업 스케줄러 해제는 Windows에서만 한다")
    r = (runner or _schtasks)(cmd)
    if r.returncode != 0:
        raise SystemExit(f"작업 해제 실패(exit {r.returncode}): {(r.stderr or r.stdout).strip()}")
    print(f"해제함: 작업 '{sv.TASK_NAME}'. 설정({sv.CONFIG_FILE})과 보관 폴더는 그대로 둠")


def status(args, runner=None) -> None:
    import json
    try:
        cfg = sv.load_config()
    except SystemExit as e:
        print(e.code)
        cfg = None
    if os.name == "nt" or runner is not None:
        r = (runner or _schtasks)(sv.schtasks_query())
        if r.returncode != 0:
            print(f"작업 '{sv.TASK_NAME}': 등록 안 됨")
        else:
            keep = ("TaskName", "Status", "Next Run Time", "Last Run Time", "Last Result",
                    "작업 이름", "상태", "다음 실행 시간", "마지막 실행 시간", "마지막 결과")
            lines = [ln for ln in r.stdout.splitlines() if ln.split(":", 1)[0].strip() in keep]
            print(f"작업 '{sv.TASK_NAME}':\n  " + "\n  ".join(lines or r.stdout.strip().splitlines()[:12]))
    if cfg is None:
        return
    arc = Path(cfg.archive)
    print(f"설정: 녹음기 {cfg.recorder} → 보관 {cfg.archive} · 전사 {' '.join(cfg.batch_args) or '이 PC'} · "
          f"알림 {cfg.notify} · {cfg.every_min}분마다")
    print(f"승인된 녹음 자동 옮기기: {'켬 → ' + str(cfg.processed) if cfg.auto_move else '끔'}")
    print(f"녹음기: {'꽂혀 있음' if Path(cfg.recorder).is_dir() else '없음'}")
    if arc.is_dir():
        print(f"잠금: {'수집 진행 중' if sv.lock_busy(arc) else '없음'}")
        st = sv.load_state(arc)
        if st:
            print(f"마지막 실행: {st.get('time')} · {'성공' if st.get('ok') else '문제 있음'}"
                  + (f" · {st.get('note')}" if st.get("note") else ""))
        rp = cfg.out / sv.REPORT_NAME
        if rp.is_file():
            rep = json.loads(rp.read_text(encoding="utf-8"))
            print(f"마지막 요약({rp}): 받음 {rep.get('received')} · 전사 {rep.get('transcribed')} · "
                  f"실패 {len(rep.get('failed', []))} · 보관 디스크 남은 공간 {rep.get('disk', {}).get('archive_free_gb')}GB")
        print(f"로그: {sv.log_path(cfg)}")
    else:
        print(f"보관 폴더 없음: {arc}")


def _json(cfg) -> str:
    import json
    from dataclasses import asdict
    return json.dumps(asdict(cfg), ensure_ascii=False, indent=1)


# ---------------------------------------------------------------- run

def run(args, notifier=None, now: datetime | None = None) -> None:
    cfg = sv.load_config(args.config)
    rec, arc, out = Path(cfg.recorder), Path(cfg.archive), cfg.out
    now = now or datetime.now()
    if not args.dry_run and not args.no_notify and arc.is_dir():
        _flush_pending(cfg, arc, args, notifier, now)
    present = rec.is_dir()
    if args.dry_run:
        _dry_run(cfg, present)
        return
    if arc.is_dir():
        (out / sv.DECISIONS).mkdir(parents=True, exist_ok=True)   # studio가 판단 파일을 scp로 넣는 곳(scp는 폴더를 만들지 않는다)
    current = sv.listing(rec) if present else None
    state = sv.load_state(arc) if arc.is_dir() else {}
    why = None
    if present:
        why = "--force" if args.force else sv.should_run(state, current, cfg.retry_min, now)
    decisions = sv.pending_decisions(out) if arc.is_dir() else []
    skip = {tuple(x) for x in state.get("move_skip", [])} if state.get("listing") == current else set()
    cands = [c for c in (sv.move_candidates(cfg, current) if present and cfg.auto_move else [])
             if (c.src.name, c.size) not in skip]
    if why is None and not decisions and not cands:
        return   # 녹음기가 없거나 할 일이 없다: 5분마다 부르므로 아무것도 남기지 않는다
    ctx = _nullctx() if args.console else sv.log_to(sv.log_path(cfg, now))
    with ctx:
        from .cli import log
        try:
            with sv.lock(arc):
                _work(cfg, args, notifier, now, why, state, current, skip, log)
        except sv.LockBusy as e:
            log(f"건너뜀: {e}")
        except Exception as e:   # 예상 못 한 오류도 로그와 알림으로 남긴다(창이 없어 아무도 못 본다)
            log("오류:\n" + traceback.format_exc())
            sv.save_state(arc, {**sv.load_state(arc), "time": now.isoformat(timespec="seconds"),
                                "listing": current, "ok": False, "note": f"오류 {type(e).__name__}"})
            if not args.no_notify:
                text = f"rec2md 녹음기 수집 중 오류({type(e).__name__}). 로그: {sv.log_path(cfg, now)}"
                if (notifier or sv.notify)(cfg, text):
                    st = sv.load_state(arc)
                    sv.save_state(arc, {**st, "pending_note": text})


def _work(cfg, args, notifier, now: datetime, why: str | None, state: dict, current, skip: set, log) -> None:
    """잠금 안에서: ① 수집·전사(할 때만) ② 판단 파일 반영 ③ 승인된 녹음 옮기기 ④ 요약·알림·상태."""
    rec, arc, out = Path(cfg.recorder), Path(cfg.archive), cfg.out
    report, text, ok, t = None, None, state.get("ok", True), state.get("time")
    if why:
        log(f"수집 시작({why}): {rec} → {arc}")
        res = sv.ingest_once(rec, arc, out, cfg.batch_args)
        report = sv.build_report(cfg, res, now)
        ok = not (report["failed"] or report["copy_error"] or report["batch_error"])
        t = now.isoformat(timespec="seconds")
        log(f"수집 끝: 받음 {report['received']} · 전사 {report['transcribed']} · 실패 {len(report['failed'])}")
    decisions = sv.apply_decisions(out, arc) if sv.pending_decisions(out) else []
    if decisions:
        log("판단 반영: " + ", ".join(f"{d.get('archive_name') or d['file']}"
                                    f"{' 승인' if d.get('approved') else ''}{' 실패: ' + d['error'] if d.get('error') else ''}"
                                    for d in decisions))
    moved, problems = [], []
    if rec.is_dir() and cfg.auto_move:
        cands = sv.move_candidates(cfg, sv.listing(rec))     # 수집·판단 반영 뒤 다시 본다
        moved, problems = sv.move_approved(cfg, cands, skip)
        for m in moved:
            log(f"처리완료로 옮김: {m['recorder_name']} → {m['to']}")
        for p in problems:
            log(f"옮기지 못함: {p['recorder_name']} — {p['error']}")
    if report is None:
        report = sv._read_json(out / sv.REPORT_NAME) or {"version": 1, "host": sv._hostname(), "archive": str(arc),
                                                          "transcripts": str(out), "files": []}
    sv.add_auto(report, decisions, moved, problems, now)
    path = sv.write_report(out, report)
    (out / sv.DECISIONS).mkdir(exist_ok=True)
    parts = [sv.message(report, path) if why else None, sv.auto_message(decisions, moved, problems)]
    if not why and parts[1]:
        parts.append(f"요약: {path}")
    text = " ".join(filter(None, parts)) or None
    note = None
    if text and not args.no_notify:
        note = (notifier or sv.notify)(cfg, text)
        log(f"알림: {note or '보냄'} — {text}")
    # 저장할 목록: 시작할 때 본 목록에서 이번에 옮긴 것만 뺀다. 처리 중에 새로 생긴 녹음은 넣지 않아야
    # 다음 주기가 목록 변화로 알아보고 받는다. 옮긴 것 때문에 바뀐 목록은 다음 수집의 이유가 아니다.
    gone = {m["recorder_name"] for m in moved}
    after = [x for x in current if x[0] not in gone] if current is not None else state.get("listing")
    new_state = {"time": t, "listing": after,
                 "ok": ok, "note": note, "report": str(path), "move_skip": sorted(map(list, skip))}
    if note:
        new_state["pending_note"] = text
    elif state.get("pending_note"):
        new_state["pending_note"] = state["pending_note"]
    sv.save_state(arc, new_state)


def _dry_run(cfg, present: bool) -> None:
    rec, arc, out = Path(cfg.recorder), Path(cfg.archive), cfg.out
    if present:
        from . import cmd_ingest
        cmd_ingest.main([str(rec), str(arc), "--dry-run"])
    dec = sv.pending_decisions(out) if arc.is_dir() else []
    if dec:
        print(f"\n반영할 판단 파일 {len(dec)}개: " + ", ".join(p.name for p in dec))
    if present and cfg.auto_move:
        cands = sv.move_candidates(cfg, sv.listing(rec))
        taken = ig_dest_names(cfg)
        print(f"\n처리완료({cfg.processed})로 옮길 후보 {len(cands)}개 (빠른 지문·sha1은 실제 실행 때 확인)")
        from . import ingest as ig
        manifest = ig.load_manifest(arc)
        for e in cands:
            name, note = ig.move_target(e, manifest, out, taken, True)
            print(f"  {e.src.name} → {name}" + (f"  ({note})" if note else ""))


def ig_dest_names(cfg) -> set[str]:
    from . import ingest as ig
    return ig.dest_names(cfg.processed)


def _flush_pending(cfg, arc: Path, args, notifier, now: datetime) -> None:
    """지난번에 보내지 못한 알림을 다시 보낸다(studio가 잠깐 꺼져 있던 경우 등). 녹음기가 없어도 시도한다."""
    st = sv.load_state(arc)
    text = st.get("pending_note")
    if not text:
        return
    ctx = _nullctx() if args.console else sv.log_to(sv.log_path(cfg, now))
    with ctx:
        from .cli import log
        try:
            with sv.lock(arc):
                st = sv.load_state(arc)
                text = st.get("pending_note")
                if not text:
                    return
                note = (notifier or sv.notify)(cfg, text)
                if note:
                    log(f"밀린 알림 다시 실패: {note}")
                    return
                st.pop("pending_note", None)
                st["note"] = None
                sv.save_state(arc, st)
                log(f"밀린 알림 보냄 — {text}")
        except sv.LockBusy:
            pass


class _nullctx:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False
