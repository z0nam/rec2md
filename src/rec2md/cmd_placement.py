"""rec2md placement: 전사 뒤 이름 정하기·폴더에 넣기를 에이전트(studio의 Hermes 슬랙 봇)가 하게 돕는 명령 (#40 3단계).

  rec2md placement init --host archive-pc --archive D:/recordings      # 설정 + 규칙 파일 틀(없을 때만)
  rec2md placement watch                                              # 판단할 녹취·답 기다리는 질문(모니터용, 바뀔 때만 다름)
  rec2md placement show <원본 이름>                                     # 전사본을 가져와 경로·색인 단서를 보여 줌
  rec2md placement decide <원본 이름> --date 2099-01-15 --precision day --confidence high \\
      --evidence "날짜+요일 일치 13:46" --topic "가상과제 착수회의" --attendees 내부회의 --summary "…" \\
      [--approve] [--folder <폴더>] [--by hermes|user]                   # 판단 파일을 보관 PC로 보냄 + 폴더에 넣기
  rec2md placement ask <원본 이름> --question "…" --option "…" --option "…"  # 애매하면 사용자에게 물을 글 만들기
  rec2md placement pending                                            # 답 기다리는 질문
  rec2md placement resolve <번호>                                      # 답을 반영한 뒤 질문 닫기
  rec2md placement rules                                              # 규칙 파일(넣어도 되는 곳·키워드 → 폴더)

- 보관 PC(archive-pc)에서는 명령을 부르지 않는다. scp로 읽고, 판단은 파일로 넣는다. 반영(index set + approve)과
  녹음기 처리완료 이동은 그쪽 `ingest-service`가 다음 주기(5분)에 한다.
- `--by hermes`(기본) 승인은 날짜 확신도 high·정밀도 day·주제가 있어야 하고, 폴더는 규칙 파일의 '넣어도 되는 곳' 아래만.
  그 밖은 `ask`로 묻고, 사용자가 답하면 `--by user`로 판단을 보낸다.
- 출력은 전사 본문을 담지 않는다(경로만). 슬랙에 보낼 글에도 본문을 붙이지 않는다.
"""

from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path

from . import index as ix
from . import placement as pl


def main(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog="rec2md placement", description="녹취 이름 정하기·폴더에 넣기 (에이전트용)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init", help="설정 저장 + 규칙 파일 틀")
    s.add_argument("--host", required=True, help="녹음 보관 PC (ssh 별칭, 예: archive-pc)")
    s.add_argument("--archive", required=True, help="보관 PC의 보관 폴더(슬래시, 예: D:/recordings)")
    s.add_argument("--rules", help="규칙 파일 경로 (기본 ~/.config/rec2md/placement-rules.md, 구글 드라이브 경로도 됨)")
    s.add_argument("--no-media", action="store_true", help="폴더에 녹음 파일은 넣지 않음(전사본만)")

    sub.add_parser("watch", help="판단할 녹취 목록(모니터용)")
    s = sub.add_parser("show", help="전사본 가져오기 + 단서")
    s.add_argument("name", help="원본 이름(예: REC00001.MP3) 또는 stem")

    s = sub.add_parser("decide", help="판단 보내기(+ 폴더에 넣기)")
    s.add_argument("name")
    s.add_argument("--date")
    s.add_argument("--precision", choices=ix.PRECISIONS)
    s.add_argument("--confidence", choices=ix.CONFIDENCES)
    s.add_argument("--evidence", action="append", help="날짜 근거(종류·시각만, 발화 원문 금지)")
    s.add_argument("--topic")
    s.add_argument("--attendees", choices=ix.ATTENDEE_TYPES)
    s.add_argument("--summary", help="한 줄")
    s.add_argument("--name-override", dest="proposed", help="제안 이름 직접 지정")
    s.add_argument("--approve", action="store_true", help="이름 승인(→ 보관 PC가 녹음기 처리완료로 옮김)")
    s.add_argument("--folder", type=Path, help="전사본을 넣을 폴더(이미 있어야 함)")
    s.add_argument("--by", choices=("hermes", "user"), default="hermes", help="누구의 판단인가(user = 사용자 답)")
    s.add_argument("--no-media", action="store_true", help="--folder에 녹음 파일은 넣지 않음(전사본만)")
    s.add_argument("--dry-run", action="store_true", help="검사만 하고 보내거나 넣지 않음")

    s = sub.add_parser("ask", help="사용자에게 물을 글 만들기(질문 기록)")
    s.add_argument("name")
    s.add_argument("--question", required=True)
    s.add_argument("--option", action="append", required=True, help="보기(2〜3개)")

    sub.add_parser("pending", help="답 기다리는 질문")
    s = sub.add_parser("resolve", help="질문 닫기")
    s.add_argument("n", type=int)
    s = sub.add_parser("rules", help="규칙 파일 보기")
    s.add_argument("--init", action="store_true", help="없으면 틀을 만듦")

    a = p.parse_args(argv)
    {"init": cmd_init, "watch": cmd_watch, "show": cmd_show, "decide": cmd_decide, "ask": cmd_ask,
     "pending": cmd_pending, "resolve": cmd_resolve, "rules": cmd_rules}[a.cmd](a)


def cmd_init(a) -> None:
    cfg = pl.Config(host=a.host, archive=a.archive.replace("\\", "/"), copy_media=not a.no_media,
                    **({"rules": a.rules} if a.rules else {}))
    pl.save_config(cfg)
    print(f"설정 → {pl.CONFIG_FILE}")
    _init_rules(cfg)


def _init_rules(cfg) -> None:
    p = Path(cfg.rules).expanduser()
    if p.exists():
        print(f"규칙 파일 있음(그대로 둠): {p}")
        return
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(pl.RULES_TEMPLATE, encoding="utf-8")
    print(f"규칙 파일 틀 → {p} (예시 줄을 지우고 실제 폴더를 적는다)")


def cmd_watch(a, h=None) -> None:
    cfg = pl.load_config()
    try:
        idx = pl.load_index(cfg, h)
    except Exception:     # 연결 실패: 출력을 바꾸지 않아 에이전트를 깨우지 않는다(다음 주기에 다시)
        idx = pl.load_index(cfg, refresh=False)
    for line in pl.watch_lines(idx, pl.load_ledger(cfg)):
        print(line)


def cmd_show(a, h=None) -> None:
    cfg = pl.load_config()
    idx = pl.load_index(cfg, h)
    item = _item(idx, a.name)
    raw = pl.fetch(cfg, f"{item['stem']}.raw.md", h)
    roots, rows = pl.load_rules(cfg)
    info = {
        "source": item["source"], "stem": item["stem"], "transcript": str(raw),
        "duration": item.get("duration"), "speech_sec": item.get("speech_sec"), "speakers": item.get("speakers"),
        "rec": item.get("rec"), "name_date": item.get("name_date"), "neighbors": item.get("neighbors"),
        "rec_dup": item.get("rec_dup"),
        "clues": item.get("clues", [])[:40],      # 날짜 단서(전사 문맥 포함) — 슬랙에 옮기지 않는다
        "agent": item.get("agent"),
        "rules": {"file": str(Path(cfg.rules).expanduser()), "roots": [str(r) for r in roots], "table": rows},
    }
    print(json.dumps(info, ensure_ascii=False, indent=1))


def cmd_decide(a, h=None) -> None:
    cfg = pl.load_config()
    idx = pl.load_index(cfg, h)
    item = _item(idx, a.name)
    agent = {"date": a.date, "date_precision": a.precision, "date_confidence": a.confidence,
             "date_evidence": "; ".join(a.evidence) if a.evidence else None, "topic": a.topic,
             "attendee_type": a.attendees, "summary": a.summary, "proposed_name": a.proposed}
    pl.check_decision(agent, a.approve, a.by)
    if a.folder is not None and a.by == "hermes":
        roots, _ = pl.load_rules(cfg)
        if not pl.allowed(a.folder, roots):
            raise SystemExit(f"'넣어도 되는 곳' 밖의 폴더: {a.folder} — 자동으로 넣지 않는다. `ask`로 묻는다")
    if a.folder is not None and not a.folder.expanduser().is_dir():
        raise SystemExit(f"폴더 없음: {a.folder} — 만들지 않는다(사람이 만들거나 규칙을 고친다)")
    preview = {"agent": {}}
    ix.set_agent(preview, **{k: v for k, v in agent.items() if v is not None})
    base = ix.format_name(preview["agent"].get("date"), preview["agent"].get("date_precision"),
                          preview["agent"].get("topic"), None)
    if a.dry_run:
        print(f"검사 통과: {item['source']} → 승인 {a.approve} · 이름 {base}"
              + (f" · 폴더 {a.folder}" if a.folder else ""))
        return
    raw = media = None
    if a.folder is not None:   # 넣을 파일을 먼저 다 가져와 확인한 뒤에 판단을 보낸다(가져오다 실패하면 아무것도 안 바뀜)
        raw = pl.fetch(cfg, f"{item['stem']}.raw.md", h)
        if cfg.copy_media and not a.no_media:
            media = pl.fetch_media(cfg, item["source"], h)
    doc = pl.decision_doc(item["source"], agent, a.approve, a.by)
    sent = pl.send_decision(cfg, doc, h)
    placed = placed_media = None
    if a.folder is not None:
        placed = pl.place(raw, a.folder.expanduser(), base)
        if media is not None:
            placed_media = pl.place(media, a.folder.expanduser(), pl.media_base(base),
                                    ext=Path(item["source"]).suffix, move=True)
    ledger = pl.load_ledger(cfg)
    ledger["items"][item["source"]] = {"decision": doc["id"], "approve": a.approve, "by": a.by, "name": base,
                                       "placed": str(placed) if placed else None,
                                       "placed_media": str(placed_media) if placed_media else None,
                                       "time": doc["time"]}
    pl.save_ledger(cfg, ledger)
    print(f"보냄: {item['source']} 판단({sent.name}) → {cfg.host} 다음 주기(5분 안)에 반영"
          + (" · 승인 → 녹음기 처리완료로 옮김" if a.approve else "")
          + (f" · 전사본 → {placed}" if placed else "")
          + (f" · 녹음 → {placed_media}" if placed_media else ""))


def cmd_ask(a) -> None:
    if not 2 <= len(a.option) <= 3:
        raise SystemExit("보기는 2〜3개")
    cfg = pl.load_config()
    ledger = pl.load_ledger(cfg)
    n = max((x["n"] for x in ledger["asks"]), default=0) + 1
    ledger["asks"].append({"n": n, "name": a.name, "question": a.question, "options": a.option,
                           "time": datetime.now().astimezone().isoformat(timespec="seconds")})
    pl.save_ledger(cfg, ledger)
    print(pl.ask_text(n, a.name, a.question, a.option))


def cmd_pending(a) -> None:
    cfg = pl.load_config()
    asks = pl.open_asks(pl.load_ledger(cfg))
    if not asks:
        print("답 기다리는 질문 없음")
    for x in asks:
        print(pl.ask_text(x["n"], x["name"], x["question"], x["options"]) + "\n")


def cmd_resolve(a) -> None:
    cfg = pl.load_config()
    ledger = pl.load_ledger(cfg)
    hit = [x for x in ledger["asks"] if x["n"] == a.n]
    if not hit:
        raise SystemExit(f"질문 {a.n} 없음")
    hit[0]["resolved"] = datetime.now().astimezone().isoformat(timespec="seconds")
    pl.save_ledger(cfg, ledger)
    print(f"닫음: 녹취 {a.n} {hit[0]['name']}")


def cmd_rules(a) -> None:
    cfg = pl.load_config()
    if a.init:
        _init_rules(cfg)
    p = Path(cfg.rules).expanduser()
    roots, rows = pl.load_rules(cfg)
    print(f"규칙 파일: {p}{'' if p.exists() else ' (없음 — 자동 배치 안 함)'}")
    print("넣어도 되는 곳: " + (", ".join(map(str, roots)) or "없음"))
    for r in rows:
        print(f"  {r['keyword']} → {r['folder']}" + (f"  ({r['memo']})" if r["memo"] else ""))


def _item(idx: dict, key: str) -> dict:
    hits = [i for i in idx.get("items", []) if isinstance(i, dict) and key in (i.get("source"), i.get("stem"))]
    if not hits:
        raise SystemExit(f"색인에 없음: {key} — 전사가 끝났는지, `rec2md placement watch` 목록의 이름인지 확인")
    return hits[0]
