"""rec2md ingest-service: 임시 폴더·합성 바이트·가짜 batch·가짜 알림으로만 시험한다.
작업 스케줄러는 실제로 부르지 않는다(runner를 가짜로 넘긴다)."""

import base64
import json
import os
import subprocess
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from rec2md import cmd_ingest, cmd_ingest_service as cs
from rec2md import ingest as ig
from rec2md import ingest_service as sv


@pytest.fixture(autouse=True)
def small(monkeypatch):
    monkeypatch.setattr(ig, "QUICK", 16)
    monkeypatch.setattr(ig, "CHUNK", 64)
    monkeypatch.setattr(ig, "SPACE_MARGIN", 0)
    monkeypatch.setattr(sv, "_index_items", lambda out, arc: {})


def _data(seed, n=200):
    return bytes((seed * 31 + i * 7) % 256 for i in range(n))


@pytest.fixture
def env(tmp_path, monkeypatch):
    rec, arc = tmp_path / "RECORDER", tmp_path / "inbox"
    rec.mkdir()
    cfg = sv.Config(recorder=str(rec), archive=str(arc), batch_args=["--remote", "fakehost"], notify="none")
    cfg_path = tmp_path / "ingest-service.json"
    sv.save_config(cfg, cfg_path)
    batches = []

    def fake_batch(a, out, batch_args, fail=()):
        batches.append(list(batch_args))
        out.mkdir(parents=True, exist_ok=True)
        sp = out / ".rec2md-state.json"
        state = json.loads(sp.read_text()) if sp.exists() else {}
        for p in ig.media_files(a):
            if state.get(p.name, {}).get("status") == "done":
                continue
            if p.name in env.fail:
                state[p.name] = {"status": "failed", "sec": 60, "error": "RemoteError: 연결 실패"}
                continue
            state[p.name] = {"status": "done", "sec": 60}
            (out / f"{p.stem}.segments.json").write_text("{}")
            (out / f"{p.stem}.raw.md").write_text("비밀 녹취 본문")
        sp.write_text(json.dumps(state))
        return "실패 1개" if any(s.get("status") == "failed" for s in state.values()) else None

    monkeypatch.setattr(cmd_ingest, "_run_batch", fake_batch)
    sent = []
    env = SimpleNamespace(rec=rec, arc=arc, cfg=cfg, cfg_path=cfg_path, batches=batches, sent=sent, fail=set(),
                          notifier=lambda c, text: sent.append(text))
    return env


def _run(env, now=None, **kw):
    args = SimpleNamespace(config=env.cfg_path, dry_run=False, force=False, no_notify=False, console=True, **kw)
    cs.run(args, notifier=env.notifier, now=now or datetime(2099, 1, 15, 9, 0))


def test_no_recorder_does_nothing(env):
    env.rec.rmdir()
    _run(env)
    assert not env.arc.exists() and not env.sent


def test_receives_transcribes_reports_and_notifies(env):
    (env.rec / "REC00001.MP3").write_bytes(_data(1))
    (env.rec / "REC00002.MP3").write_bytes(_data(2))
    _run(env)
    assert (env.arc / "REC00001.MP3").read_bytes() == _data(1)
    assert env.batches == [["--remote", "fakehost"]]
    rep = json.loads((env.arc / "_transcripts" / sv.REPORT_NAME).read_text(encoding="utf-8"))
    assert rep["received"] == 2 and rep["transcribed"] == 2 and rep["failed"] == []
    f = rep["files"][0]
    assert f["recorder_name"] == "REC00001.MP3" and f["new"] and len(f["sha1"]) == 40
    assert f["transcript"]["segments"].endswith("REC00001.segments.json")
    assert "비밀 녹취 본문" not in json.dumps(rep, ensure_ascii=False)   # 본문은 경로로만
    assert len(env.sent) == 1
    msg = env.sent[0]
    assert "새 녹음 2개 받음" in msg and "전사 2개" in msg and sv.REPORT_NAME in msg
    assert "비밀 녹취 본문" not in msg
    assert list(env.rec.iterdir()) and sorted(p.name for p in env.rec.iterdir()) == ["REC00001.MP3", "REC00002.MP3"]


def test_same_listing_skips_without_reading_recorder(env, monkeypatch):
    (env.rec / "REC00001.MP3").write_bytes(_data(1))
    _run(env)
    monkeypatch.setattr(ig, "quick_fp", lambda *a, **k: pytest.fail("녹음기를 다시 읽음"))
    _run(env, now=datetime(2099, 1, 15, 9, 5))
    assert len(env.batches) == 1 and len(env.sent) == 1


def test_new_recording_triggers_again(env):
    (env.rec / "REC00001.MP3").write_bytes(_data(1))
    _run(env)
    (env.rec / "REC00002.MP3").write_bytes(_data(2))
    _run(env, now=datetime(2099, 1, 15, 9, 5))
    rep = json.loads((env.arc / "_transcripts" / sv.REPORT_NAME).read_text(encoding="utf-8"))
    assert rep["received"] == 1 and rep["already_had"] == 1
    assert len(env.sent) == 2


def test_failure_retried_after_interval_and_reported(env):
    (env.rec / "REC00001.MP3").write_bytes(_data(1))
    env.fail.add("REC00001.MP3")
    t0 = datetime(2099, 1, 15, 9, 0)
    _run(env, now=t0)
    assert "실패 1개" in env.sent[0] and "REC00001.MP3(전사)" in env.sent[0]
    _run(env, now=t0 + timedelta(minutes=10))          # 재시도 간격 전: 건너뜀
    assert len(env.batches) == 1
    env.fail.clear()
    _run(env, now=t0 + timedelta(minutes=61))
    assert len(env.batches) == 2
    rep = json.loads((env.arc / "_transcripts" / sv.REPORT_NAME).read_text(encoding="utf-8"))
    assert rep["received"] == 0 and rep["transcribed"] == 1 and rep["files"][0]["new"] is False
    assert "먼저 받아 둔 1개도 전사" in env.sent[-1]
    assert sv.load_state(env.arc)["ok"] is True


def test_files_copied_earlier_without_batch_are_reported(env):
    (env.rec / "REC00001.MP3").write_bytes(_data(1))
    cmd_ingest.main([str(env.rec), str(env.arc)])        # 손으로 받기만 함(전사 없음)
    (env.rec / "REC00002.MP3").write_bytes(_data(2))
    _run(env)
    rep = json.loads((env.arc / "_transcripts" / sv.REPORT_NAME).read_text(encoding="utf-8"))
    assert rep["received"] == 1 and rep["transcribed"] == 2
    old = next(f for f in rep["files"] if f["archive_name"] == "REC00001.MP3")
    assert old["new"] is False and old["recorder_name"] == "REC00001.MP3"
    assert "먼저 받아 둔 1개도 전사" in env.sent[0]


def test_failed_notification_is_retried_later(env):
    (env.rec / "REC00001.MP3").write_bytes(_data(1))
    attempts = []

    def flaky(cfg, text):
        attempts.append(text)
        return "알림 실패(exit 255): Connection refused" if len(attempts) == 1 else None

    env.notifier = flaky
    _run(env)
    assert sv.load_state(env.arc)["pending_note"] == attempts[0]
    env.rec.joinpath("REC00001.MP3").unlink()
    env.rec.rmdir()                                       # 녹음기를 뽑아도 밀린 알림은 다시 보낸다
    _run(env, now=datetime(2099, 1, 15, 9, 5))
    assert attempts == [attempts[0], attempts[0]]
    assert "pending_note" not in sv.load_state(env.arc)
    _run(env, now=datetime(2099, 1, 15, 9, 10))
    assert len(attempts) == 2


def test_lock_blocks_second_run_and_manual_ingest(env):
    (env.rec / "REC00001.MP3").write_bytes(_data(1))
    with sv.lock(env.arc):
        assert sv.lock_busy(env.arc)
        _run(env)          # 건너뜀(로그만)
        with pytest.raises(SystemExit, match="다른 수집이 진행 중"):
            cmd_ingest.main([str(env.rec), str(env.arc)])
    assert not env.batches and not (env.arc / "REC00001.MP3").exists()
    assert not sv.lock_busy(env.arc)


def test_unexpected_error_logged_and_notified(env, monkeypatch):
    (env.rec / "REC00001.MP3").write_bytes(_data(1))
    monkeypatch.setattr(sv, "ingest_once", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    _run(env)
    assert sv.load_state(env.arc)["ok"] is False
    assert "오류(RuntimeError)" in env.sent[0]


def test_low_disk_warning_in_message(env, monkeypatch):
    (env.rec / "REC00001.MP3").write_bytes(_data(1))
    monkeypatch.setattr(sv.shutil, "disk_usage", lambda p: SimpleNamespace(free=5 * 2**30))
    _run(env)
    assert "남은 공간 5.0GB" in env.sent[0]


def test_dry_run_writes_nothing(env, capsys):
    (env.rec / "REC00001.MP3").write_bytes(_data(1))
    cs.run(SimpleNamespace(config=env.cfg_path, dry_run=True, force=False, no_notify=False, console=True))
    assert "새 파일" in capsys.readouterr().out
    assert not env.arc.exists()


def test_log_file_used_when_not_console(env):
    (env.rec / "REC00001.MP3").write_bytes(_data(1))
    args = SimpleNamespace(config=env.cfg_path, dry_run=False, force=False, no_notify=True, console=False)
    cs.run(args, notifier=env.notifier, now=datetime(2099, 1, 15, 9, 0))
    log = (env.arc / sv.LOG_DIR / "ingest-service-209901.log").read_text(encoding="utf-8")
    assert "수집 끝" in log and not env.sent


# ---------------------------------------------------------------- 알림 명령

def test_ssh_remind_command_passes_text_as_base64():
    cfg = sv.Config(recorder="E:\\RECORDER", archive="F:\\x", notify="ssh-remind:fakehost")
    argv = sv.remind_command(cfg, "새 녹음 2개 받음 'q' \"dq\" $(rm)")
    assert argv[0] == "ssh" and argv[-2] == "fakehost"
    remote = argv[-1]
    b64 = remote.rsplit(" ", 1)[1].rstrip(')"')
    assert base64.b64decode(b64).decode() == "새 녹음 2개 받음 'q' \"dq\" $(rm)"
    assert remote.isascii()
    # 원격 셸이 실제로 푸는지(이 머신의 sh·python3로)
    assert remote.startswith('PATH="$HOME/.local/bin:$PATH" ')   # 비대화형 ssh에서 hermes를 찾게
    sh = remote.replace("python3 dev/hermes-slackbot/scripts/remind.py 'in 1m' ", "printf %s ")
    out = subprocess.run(["sh", "-c", sh], capture_output=True, text=True).stdout
    assert out == "새 녹음 2개 받음 'q' \"dq\" $(rm)"


def test_jaix_command_and_bad_spec():
    cfg = sv.Config(recorder="r", archive="a", notify="jaix")
    assert sv.remind_command(cfg, "x") == ["jaix", "hermes", "remind", "in 1m", "x"]
    with pytest.raises(SystemExit):
        sv.check_notify("slack")


def test_notify_reports_failure():
    cfg = sv.Config(recorder="r", archive="a", notify="ssh-remind:fakehost")
    bad = lambda argv, timeout=None: subprocess.CompletedProcess(argv, 255, "", "Connection refused")
    assert "Connection refused" in sv.notify(cfg, "x", run=bad)
    ok = lambda argv, timeout=None: subprocess.CompletedProcess(argv, 0, "", "")
    assert sv.notify(cfg, "x", run=ok) is None
    assert sv.notify(sv.Config(recorder="r", archive="a", notify="none"), "x", run=bad) is None


def test_quiet_run_sends_nothing():
    rep = {"received": 0, "files": [], "failed": [], "copy_error": None, "batch_error": None, "host": "h",
           "transcribed": 0, "disk": {"low": False}}
    assert sv.message(rep, sv.Path("r.json")) is None


# ---------------------------------------------------------------- 작업 스케줄러

def test_task_xml_is_valid_and_safe():
    xml = sv.task_xml(r"C:\Users\fake\.local\bin\rec2md.exe", 5, datetime(2099, 1, 15, 9, 0))
    root = ET.fromstring(xml.replace('encoding="UTF-16"', ""))
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    assert root.find(".//t:Interval", ns).text == "PT5M"
    assert root.find(".//t:MultipleInstancesPolicy", ns).text == "IgnoreNew"
    assert root.find(".//t:LogonType", ns).text == "InteractiveToken"
    assert root.find(".//t:Command", ns).text == "conhost.exe"
    assert root.find(".//t:Arguments", ns).text == '--headless "C:\\Users\\fake\\.local\\bin\\rec2md.exe" ingest-service run'


def test_install_dry_run_writes_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sv, "CONFIG_FILE", tmp_path / "cfg" / "ingest-service.json")
    args = SimpleNamespace(recorder="E:\\RECORDER", archive=str(tmp_path / "inbox"), remote="studio",
                           notify="ssh-remind:studio", every=5, warn_free_gb=100.0, dry_run=True)
    cs.install(args)
    out = capsys.readouterr().out
    assert "schtasks /Create /TN rec2md-ingest" in out and "PT5M" in out
    assert not (tmp_path / "cfg").exists() and not (tmp_path / "inbox").exists()


def test_install_uninstall_status_with_fake_schtasks(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sv, "CONFIG_FILE", tmp_path / "cfg" / "ingest-service.json")
    calls = []

    def runner(argv):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "TaskName: \\rec2md-ingest\nStatus: Ready\nOther: x\n", "")

    rec = tmp_path / "RECORDER"
    args = SimpleNamespace(recorder=str(rec), archive=str(tmp_path / "inbox"), remote="studio",
                           notify="ssh-remind:studio", every=5, warn_free_gb=100.0, dry_run=False)
    cs.install(args, runner=runner)
    assert calls[0][:4] == ["schtasks", "/Create", "/TN", "rec2md-ingest"]
    xml_path = sv.CONFIG_FILE.with_name("ingest-service-task.xml")
    assert xml_path.read_bytes()[:2] in (b"\xff\xfe", b"\xfe\xff")          # UTF-16 BOM
    cfg = sv.load_config()
    assert cfg.batch_args == ["--remote", "studio"] and cfg.notify == "ssh-remind:studio"
    cs.status(SimpleNamespace(), runner=runner)
    out = capsys.readouterr().out
    assert "Status: Ready" in out and "Other" not in out and "녹음기: 없음" in out
    cs.uninstall(SimpleNamespace(dry_run=False), runner=runner)
    assert calls[-1] == ["schtasks", "/Delete", "/TN", "rec2md-ingest", "/F"]
    assert sv.CONFIG_FILE.is_file()     # 설정은 남긴다


def test_install_refused_off_windows_without_runner(tmp_path, monkeypatch):
    if os.name == "nt":
        pytest.skip("Windows")
    monkeypatch.setattr(sv, "CONFIG_FILE", tmp_path / "ingest-service.json")
    args = SimpleNamespace(recorder="E:\\RECORDER", archive=str(tmp_path / "inbox"), remote="studio",
                           notify="none", every=5, warn_free_gb=100.0, dry_run=False)
    with pytest.raises(SystemExit, match="Windows"):
        cs.install(args)
    assert not sv.CONFIG_FILE.exists()


def test_cli_dispatches_hyphenated_subcommand(monkeypatch):
    from rec2md import cli
    seen = []
    monkeypatch.setattr(cs, "main", lambda argv: seen.append(argv))
    cli.main(["ingest-service", "status"])
    assert seen == [["status"]]


# ---------------------------------------------------------------- #40 3단계: 판단 반영 + 승인된 녹음 자동 옮기기

def _decision(env, name, approve=True, **agent):
    d = env.arc / "_transcripts" / sv.DECISIONS
    d.mkdir(parents=True, exist_ok=True)
    a = {"date": "2099-01-15", "date_precision": "day", "date_confidence": "high", "topic": "가상 회의", **agent}
    (d / f"x-{name}.json").write_text(json.dumps({"version": 1, "archive_name": name, "agent": a,
                                                  "approve": approve, "by": "hermes"}, ensure_ascii=False),
                                      encoding="utf-8")


@pytest.fixture
def env3(env, monkeypatch):
    monkeypatch.setattr(sv, "_index_items", _orig_index_items)
    _real_batch_install(env, monkeypatch)
    return env


def _real_batch_install(env, monkeypatch):
    from rec2md.segments import Segment, Transcript

    def fake(a, out, batch_args):
        out.mkdir(parents=True, exist_ok=True)
        sp = out / ".rec2md-state.json"
        state = json.loads(sp.read_text()) if sp.exists() else {}
        for p in ig.media_files(a):
            if state.get(p.name, {}).get("status") == "done":
                continue
            Transcript(source=p.name, duration=600.0, engine="fake", language="ko",
                       segments=[Segment(0.0, 5.0, "가짜 발화", "S1")]).to_json(out / f"{p.stem}.segments.json")
            (out / f"{p.stem}.raw.md").write_text("가짜")
            state[p.name] = {"status": "done", "sec": 600}
        sp.write_text(json.dumps(state))
        return None

    monkeypatch.setattr(cmd_ingest, "_run_batch", fake)


_orig_index_items = sv._index_items


def test_decision_applied_and_approved_recording_moved(env3):
    env = env3
    (env.rec / "REC00001.MP3").write_bytes(_data(1))
    (env.rec / "REC00002.MP3").write_bytes(_data(2))
    t0 = datetime(2099, 1, 15, 9, 0)
    _run(env, now=t0)
    assert not (env.rec.parent / "처리완료").exists()          # 승인 전에는 옮기지 않는다
    _decision(env, "REC00001.MP3")
    _decision(env, "REC00002.MP3", approve=False, date_confidence="medium")
    _run(env, now=t0 + timedelta(minutes=5))
    done = env.rec.parent / "처리완료"
    assert sorted(p.name for p in done.iterdir()) == ["REC_20990115_가상_회의.MP3"]
    assert sorted(p.name for p in env.rec.iterdir()) == ["REC00002.MP3"]          # 승인 안 된 것은 그대로
    idx = json.loads((env.arc / "_transcripts" / "index.json").read_text(encoding="utf-8"))
    by = {i["source"]: i for i in idx["items"]}
    assert by["REC00001.MP3"]["approved"] and not by["REC00002.MP3"]["approved"]
    assert by["REC00002.MP3"]["agent"]["date_precision"] == "month"   # high가 아니면 일 단위를 쓰지 않는다
    assert len(list((env.arc / "_transcripts" / sv.DECISIONS / "applied").iterdir())) == 2
    rep = json.loads((env.arc / "_transcripts" / sv.REPORT_NAME).read_text(encoding="utf-8"))
    assert rep["moved"][0]["recorder_name"] == "REC00001.MP3" and rep["received"] == 2   # 앞 요약에 덧붙임
    assert "처리완료로 옮김 1개: REC00001.MP3 → REC_20990115_가상_회의.MP3" in env.sent[-1]
    assert "이름 판단 반영 2건" in env.sent[-1]
    # 옮긴 것 때문에 바뀐 녹음기 목록은 다음 수집의 이유가 아니다
    batches = len(env.batches)
    _run(env, now=t0 + timedelta(minutes=10))
    assert len(env.sent) == 2 and len(env.batches) == batches


def test_bad_decision_rejected_with_reason(env3):
    env = env3
    (env.rec / "REC00001.MP3").write_bytes(_data(1))
    _run(env)
    _decision(env, "REC00001.MP3", topic=None)
    _decision(env, "NOPE.MP3")
    _run(env, now=datetime(2099, 1, 15, 9, 5))
    rej = env.arc / "_transcripts" / sv.DECISIONS / "rejected"
    whys = sorted(p.read_text(encoding="utf-8") for p in rej.glob("*.why"))
    assert any("날짜와 주제" in w for w in whys) and any("색인에 없음" in w for w in whys)
    assert not (env.rec.parent / "처리완료").exists()
    assert "반영 못 함 2건" in env.sent[-1]


def test_reused_number_not_moved_and_not_reread(env3, monkeypatch):
    env = env3
    (env.rec / "REC00001.MP3").write_bytes(_data(1))
    _run(env)
    _decision(env, "REC00001.MP3")
    # 녹음기에서 같은 이름·같은 크기의 다른 녹음으로 바뀜(번호 재사용)
    (env.rec / "REC00001.MP3").write_bytes(_data(7))
    st = sv.load_state(env.arc)
    _run(env, now=datetime(2099, 1, 15, 9, 5))
    assert st["listing"] == sv.listing(env.rec)                 # 크기가 같아 목록은 그대로
    assert not (env.rec.parent / "처리완료").exists()
    assert "다른 녹음" in env.sent[-1]
    calls = []
    monkeypatch.setattr(ig, "quick_fp", lambda *a, **k: calls.append(1) or "x")
    _run(env, now=datetime(2099, 1, 15, 9, 10))
    assert not calls                                              # 같은 목록에서는 다시 읽지 않는다


def test_auto_move_off(env3):
    env = env3
    cfg = sv.load_config(env.cfg_path)
    cfg.auto_move = False
    sv.save_config(cfg, env.cfg_path)
    (env.rec / "REC00001.MP3").write_bytes(_data(1))
    _run(env)
    _decision(env, "REC00001.MP3")
    _run(env, now=datetime(2099, 1, 15, 9, 5))
    assert not (env.rec.parent / "처리완료").exists()


def test_old_config_without_new_fields_defaults_to_auto_move(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"recorder": "E:/RECORDER", "archive": "F:/x"}))
    cfg = sv.load_config(p)
    assert cfg.auto_move and cfg.processed.name == "처리완료"


def test_decisions_inbox_created_on_each_poll(env):
    env.arc.mkdir()
    _run(env)
    assert (env.arc / "_transcripts" / sv.DECISIONS).is_dir()


def test_recording_added_during_processing_is_picked_up_next_time(env, monkeypatch):
    (env.rec / "REC00001.MP3").write_bytes(_data(1))
    real = sv.ingest_once

    def slow(rec, arc, out, batch_args, **kw):
        res = real(rec, arc, out, batch_args, **kw)
        (env.rec / "REC00002.MP3").write_bytes(_data(2))   # 전사하는 동안 새 녹음
        return res

    monkeypatch.setattr(sv, "ingest_once", slow)
    _run(env)
    monkeypatch.setattr(sv, "ingest_once", real)
    assert not (env.arc / "REC00002.MP3").exists()
    _run(env, now=datetime(2099, 1, 15, 9, 5))
    assert (env.arc / "REC00002.MP3").read_bytes() == _data(2)


def test_invalid_decision_leaves_index_untouched(env3):
    env = env3
    (env.rec / "REC00001.MP3").write_bytes(_data(1))
    _run(env)
    _decision(env, "REC00001.MP3")
    _run(env, now=datetime(2099, 1, 15, 9, 5))                # 승인·이동됨
    _decision(env, "REC00001.MP3", topic="바뀐 주제", attendee_type="잘못된 값")
    _run(env, now=datetime(2099, 1, 15, 9, 10))
    item = json.loads((env.arc / "_transcripts" / "index.json").read_text(encoding="utf-8"))["items"][0]
    assert item["agent"]["topic"] == "가상 회의" and item["approved"]


def test_malformed_decision_rejected_without_losing_others(env3):
    env = env3
    (env.rec / "REC00001.MP3").write_bytes(_data(1))
    _run(env)
    d = env.arc / "_transcripts" / sv.DECISIONS
    assert d.is_dir()                   # 첫 수집이 끝날 때 만들어 둔다
    (d / "a-bad.json").write_text(json.dumps({"version": 1, "archive_name": "REC00001.MP3", "agent": [1]}))
    (d / "b-bad.json").write_text(json.dumps({"version": 1, "archive_name": "REC00001.MP3", "agent": {"topic": 3}}))
    _decision(env, "REC00001.MP3")      # x-... 이름이라 뒤에 처리된다
    _run(env, now=datetime(2099, 1, 15, 9, 5))
    assert len(list((d / "rejected").glob("*.why"))) == 2
    item = json.loads((env.arc / "_transcripts" / "index.json").read_text(encoding="utf-8"))["items"][0]
    assert item["approved"]
    assert (env.rec.parent / "처리완료" / "REC_20990115_가상_회의.MP3").exists()
