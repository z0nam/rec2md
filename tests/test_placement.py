"""rec2md placement: 가짜 보관 PC(로컬 폴더로 흉내 내는 scp)와 임시 폴더로만 시험한다."""

import json
import os
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from rec2md import cmd_placement as cp
from rec2md import placement as pl


class FakeHost:
    """`<host>:<archive>/<x>`를 로컬 보관 폴더/<x>로 바꿔 복사한다."""

    def __init__(self, cfg, archive: Path):
        self.prefix = f"{cfg.host}:{cfg.archive}/"
        self.remote = archive
        self.calls = []

    def _map(self, p: str) -> Path:
        return self.remote / p[len(self.prefix):] if p.startswith(self.prefix) else Path(p)

    def scp(self, srcs, dst, recursive=False):
        self.calls.append((srcs, dst))
        d = self._map(dst)
        if not d.parent.is_dir():   # 진짜 scp처럼 대상 폴더를 만들지 않는다
            raise RuntimeError(f"scp: {dst}: No such file or directory")
        for s in srcs:
            shutil.copy(self._map(s), d)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(pl, "CONFIG_FILE", tmp_path / "placement.json")
    drive = tmp_path / "Drive"
    (drive / "녹취" / "가상과제").mkdir(parents=True)
    (tmp_path / "shared").mkdir()
    rules = tmp_path / "rules.md"
    rules.write_text(pl.RULES_TEMPLATE.replace("~/Drive", str(drive)), encoding="utf-8")
    cfg = pl.Config(host="fakepc", archive="D:/recordings", rules=str(rules), state_dir=str(tmp_path / "state"))
    pl.save_config(cfg)
    archive = tmp_path / "archive"
    remote = archive / "_transcripts"
    remote.mkdir(parents=True)
    items = [{"source": "REC00001.MP3", "stem": "REC00001", "duration": 3725.0, "approved": False,
              "clues": [{"kind": "date", "text": "1월 15일"}], "agent": {}},
             {"source": "REC00002.MP3", "stem": "REC00002", "duration": 60.0, "approved": True, "agent": {}},
             {"source": "REC00003.MP3", "stem": "REC00003", "duration": 90.0, "approved": False, "stale": True}]
    (remote / "index.json").write_text(json.dumps({"items": items}, ensure_ascii=False), encoding="utf-8")
    (remote / "REC00001.raw.md").write_text("가짜 전사", encoding="utf-8")
    (remote / "_decisions").mkdir()            # ingest-service가 만들어 둔다
    (tmp_path / "state" / "cache").mkdir(parents=True)
    import hashlib
    from rec2md import ingest as ig
    media = b"\x00fake mp3\x01" * 50
    (archive / "REC00001.MP3").write_bytes(media)
    (archive / ig.MANIFEST).write_text(json.dumps({"files": {"k": {
        "name": "REC00001.MP3", "size": len(media), "sha1": hashlib.sha1(media).hexdigest()}}}), encoding="utf-8")
    h = FakeHost(cfg, archive)
    monkeypatch.setattr(pl, "host", lambda c: h)
    return SimpleNamespace(cfg=cfg, remote=remote, archive=archive, media=media, drive=drive, h=h, tmp=tmp_path)


def _decide(name="REC00001.MP3", **kw):
    a = dict(name=name, date="2099-01-15", precision="day", confidence="high", evidence=["날짜+요일 일치 13:46"],
             topic="가상과제 착수회의", attendees="내부회의", summary="한 줄", proposed=None, approve=True,
             folder=None, by="hermes", dry_run=False, no_media=False)
    a.update(kw)
    cp.cmd_decide(SimpleNamespace(**a))


def test_watch_lists_only_undecided(env, capsys):
    cp.cmd_watch(SimpleNamespace())
    assert capsys.readouterr().out == "판단할 녹취: REC00001.MP3 (1:02:05)\n"


def test_watch_keeps_quiet_when_host_unreachable(env, capsys):
    cp.cmd_watch(SimpleNamespace())
    capsys.readouterr()

    def boom(*a, **k):
        raise RuntimeError("연결 실패")
    env.h.scp = boom
    cp.cmd_watch(SimpleNamespace())
    assert capsys.readouterr().out == "판단할 녹취: REC00001.MP3 (1:02:05)\n"   # 캐시로 같은 출력


def test_show_fetches_transcript_and_rules(env, capsys):
    cp.cmd_show(SimpleNamespace(name="REC00001.MP3"))
    info = json.loads(capsys.readouterr().out)
    assert Path(info["transcript"]).read_text(encoding="utf-8") == "가짜 전사"
    assert info["rules"]["table"][0]["keyword"] == "가상과제"


def test_confident_decision_sent_and_placed(env, capsys):
    folder = env.drive / "녹취" / "가상과제"
    _decide(folder=folder)
    sent = list((env.remote / "_decisions").iterdir())
    doc = json.loads(sent[0].read_text(encoding="utf-8"))
    assert doc["archive_name"] == "REC00001.MP3" and doc["approve"] and doc["by"] == "hermes"
    assert doc["agent"]["date_evidence"] == "날짜+요일 일치 13:46"
    assert (folder / "20990115_가상과제_착수회의.md").read_text(encoding="utf-8") == "가짜 전사"
    assert (folder / "REC_20990115_가상과제_착수회의.MP3").read_bytes() == env.media   # 녹음 파일도 같이
    assert (env.archive / "REC00001.MP3").exists()          # 보관본은 그대로(사본을 넣음)
    _decide(folder=folder)                                   # 덮어쓰지 않는다
    assert (folder / "20990115_가상과제_착수회의_2.md").exists()
    assert (folder / "REC_20990115_가상과제_착수회의_2.MP3").exists()
    capsys.readouterr()
    cp.cmd_watch(SimpleNamespace())
    assert capsys.readouterr().out == ""                     # 판단한 것은 목록에서 빠진다


def test_media_off_by_flag_and_config(env):
    folder = env.drive / "녹취" / "가상과제"
    _decide(folder=folder, no_media=True)
    assert [p.suffix for p in folder.iterdir()] == [".md"]
    cfg = pl.load_config()
    cfg.copy_media = False
    pl.save_config(cfg)
    _decide(folder=folder)
    assert sorted(p.suffix for p in folder.iterdir()) == [".md", ".md"]


def test_corrupt_media_transfer_places_and_sends_nothing(env):
    real = env.h.scp

    def truncating(srcs, dst, recursive=False):
        real(srcs, dst)
        if srcs[0].endswith("REC00001.MP3"):
            Path(dst).write_bytes(env.media[:-3])            # 전송 중 잘림
    env.h.scp = truncating
    folder = env.drive / "녹취" / "가상과제"
    with pytest.raises(SystemExit, match="녹음 파일 확인 실패"):
        _decide(folder=folder)
    assert not list(folder.iterdir()) and not list((env.remote / "_decisions").iterdir())
    assert not list((env.cfg.state / "cache" / "media").glob("*.part"))


def test_agent_cannot_approve_uncertain_date(env):
    with pytest.raises(SystemExit, match="high"):
        _decide(confidence="medium")
    assert not list((env.remote / "_decisions").iterdir())


def test_agent_cannot_place_outside_allowed_roots(env):
    with pytest.raises(SystemExit, match="넣어도 되는 곳"):
        _decide(folder=env.tmp / "shared")
    _decide(folder=env.tmp / "shared", by="user", confidence="medium", precision="month")   # 사용자 답이면 된다
    assert list((env.tmp / "shared").iterdir())


def test_missing_folder_not_created(env):
    with pytest.raises(SystemExit, match="폴더 없음"):
        _decide(folder=env.drive / "녹취" / "없는폴더")
    assert not list((env.remote / "_decisions").iterdir())   # 판단도 보내지 않는다


def test_ask_pending_resolve(env, capsys):
    cp.cmd_ask(SimpleNamespace(name="REC00001.MP3", question="언제 무슨 회의인가요?",
                               option=["2099-01-15 가상과제 착수회의", "2099-01-16 가상 정책회의"]))
    out = capsys.readouterr().out
    assert out.startswith("[녹취 1] REC00001.MP3: 언제") and "A) 2099-01-15" in out and "`녹취 1 A`" in out
    cp.cmd_watch(SimpleNamespace())
    assert capsys.readouterr().out == "답 기다림: 녹취 1 REC00001.MP3\n"
    cp.cmd_pending(SimpleNamespace())
    assert "B) 2099-01-16" in capsys.readouterr().out
    cp.cmd_resolve(SimpleNamespace(n=1))
    cp.cmd_pending(SimpleNamespace())
    assert "없음" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        cp.cmd_ask(SimpleNamespace(name="x", question="q", option=["하나"]))


def test_rules_parse_and_allowed(env):
    roots, rows = pl.load_rules(env.cfg)
    assert roots == [env.drive / "녹취"]
    assert pl.allowed(env.drive / "녹취" / "가상과제", roots)
    assert not pl.allowed(env.tmp / "shared", roots)
    assert not pl.allowed(env.drive / "녹취" / ".." / ".." / "shared", roots)


def test_no_rules_file_means_no_auto_placement(env):
    Path(env.cfg.rules).unlink()
    with pytest.raises(SystemExit, match="넣어도 되는 곳"):
        _decide(folder=env.drive / "녹취" / "가상과제")


def test_decision_file_round_trip_with_service(env, tmp_path):
    """placement가 만든 판단 파일을 ingest_service.apply_decisions가 그대로 받는다(형식 계약)."""
    from rec2md import index as ix
    from rec2md import ingest_service as sv
    _decide()
    out = tmp_path / "svc" / "_transcripts"
    (out / sv.DECISIONS).mkdir(parents=True)
    for p in (env.remote / "_decisions").iterdir():
        shutil.copy(p, out / sv.DECISIONS / p.name)
    ix.save_json(out / ix.INDEX_JSON, {"version": 1, "items": [{"source": "REC00001.MP3", "stem": "REC00001",
                                                                 "rec": "REC00001", "agent": {}, "approved": False}]})
    res = sv.apply_decisions(out, tmp_path / "svc")
    assert res[0].get("error") is None and res[0]["approved"]
    item = json.loads((out / ix.INDEX_JSON).read_text(encoding="utf-8"))["items"][0]
    assert item["approved"] and item["agent"]["topic"] == "가상과제 착수회의"


def test_allowed_uses_identity_not_spelling(env, tmp_path):
    import unicodedata
    roots = [tmp_path / unicodedata.normalize("NFC", "허용")]
    roots[0].mkdir()
    other = tmp_path / unicodedata.normalize("NFD", "허용")
    sub = roots[0] / "과제"
    sub.mkdir()
    assert pl.allowed(sub, roots)                   # 진짜 아래 폴더는 어느 파일 시스템에서나 허용
    if other.exists() and os.path.samefile(other, roots[0]):
        # 정규화를 무시하는 파일 시스템(macOS APFS·GD 마운트): NFD 철자도 같은 폴더라 허용
        assert pl.allowed(other / "과제", roots)
    else:
        # 구분하는 파일 시스템(Linux ext4 등): 글자만 같은 다른 폴더는 거부(Codex P2, PR #65)
        (other / "과제").mkdir(parents=True)
        assert not pl.allowed(other / "과제", roots)
        assert not pl.allowed(other, roots)
