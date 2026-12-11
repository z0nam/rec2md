"""rec2md <audio|video> → <이름>.segments.json + <이름>.raw.md"""

from __future__ import annotations

import argparse
import sys
import tempfile
import time
from pathlib import Path

from dotenv import load_dotenv

from . import audio
from .clean import collapse_ngram_loops, collapse_repeats, drop_known_hallucinations
from .engines import get_engine
from .render import fmt_ts, render_raw
from .segments import Transcript
from .series import build_prompt

ENV_FILE = Path.home() / ".config" / "rec2md" / ".env"
AUTO = "auto"  # --language auto: 녹음마다 언어를 판별한다(langid.py)


def log(msg: str) -> None:
    print(f"[rec2md] {msg}", file=sys.stderr, flush=True)


def load_context(args):
    from .series import Context, load_docs, load_series
    ctx = load_series(args.series) if args.series else Context()
    if args.context:
        ctx = ctx.merge(load_docs(args.context))
    return ctx


def run_one(src: Path, args) -> Path:
    if getattr(args, "remote", None):
        from .remote import run_remote
        return run_remote(src, args)
    out_dir = Path(args.out) if args.out else src.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    # with_suffix는 "meeting.v1"의 ".v1"을 확장자로 보고 갈아끼우므로 이름 뒤에 덧붙인다
    seg_path, raw_path = out_dir / f"{src.stem}.segments.json", out_dir / f"{src.stem}.raw.md"

    duration = audio.probe_duration(src)
    log(f"{src.name} ({fmt_ts(duration)})")
    meta: dict = {}
    ctx = load_context(args)
    use_prompt = bool(ctx) and args.prompt
    # 프롬프트 형식은 전사 언어에 따라 다르다(series.build_prompt). auto면 판별 뒤에 다시 만든다
    prompt = build_prompt(ctx, language=args.language) if use_prompt else None
    with tempfile.TemporaryDirectory(prefix="rec2md-") as td:
        wav = audio.normalize(src, Path(td) / "audio.wav")
        offsets = None
        if not getattr(args, "no_trim", False):
            wav, offsets = _trim_silence(wav, Path(td) / "trimmed.wav", meta, trim_min_gap(args))

        turns = regions = None
        embs: dict = {}
        seg_embs: list = []
        if not args.no_diarize:
            from .diarize import PIPELINE, assign_speakers, diarize_with_embeddings, speech_regions
            t0 = time.monotonic()
            turns, embs, seg_embs = diarize_with_embeddings(wav, args.speakers)
            meta["diarizer"] = PIPELINE.split("/")[-1]
            meta["diarize_sec"] = round(time.monotonic() - t0, 1)
            log(f"화자분리 {meta['diarize_sec']}s")
            # 화자분리가 찾은 말소리 구간만 전사한다(VAD 겸용)
            regions = None if args.no_vad else speech_regions(turns)

        engine = get_engine(args.engine, model=args.model, prompt=prompt)
        language, picker = args.language, None
        if language == AUTO:
            language = _detect_language(engine, wav, turns, meta)
            if use_prompt:
                prompt = engine.prompt = build_prompt(ctx, language=language) or None
            picker = _region_picker(engine, meta["language_detect"], regions, args)
            if picker is not None:
                from .langid import split_long
                n = len(regions)
                regions = split_long(regions, audio.load_wav(wav))
                meta["language_detect"]["split_chunks"] = len(regions) - n
        t0 = time.monotonic()
        if prompt:
            meta["initial_prompt"] = prompt
        elif use_prompt:
            log("맥락 용어가 적어 initial_prompt를 넣지 않음")
        segs = engine.transcribe(wav, picker or language, regions)
        segs = drop_known_hallucinations(collapse_ngram_loops(collapse_repeats(segs)), prompt)
        meta["asr_sec"] = round(time.monotonic() - t0, 1)
        meta["vad"] = regions is not None
        heard = meta["trim"]["kept_sec"] if "trim" in meta else duration  # 잘라냈으면 실제로 들은 길이로
        log(f"전사 {meta['asr_sec']}s (실시간 대비 {heard / max(meta['asr_sec'], 0.1):.1f}배)")
        if picker is not None:
            meta["language_detect"]["regions"] = picker.meta()
            log("구간별 언어: " + ", ".join(f"{k} {fmt_ts(v)}" for k, v in picker.meta()["sec"].items()))

        rename: dict[str, str] = {}
        if turns is not None:
            segs = assign_speakers(segs, turns, rename)
        if offsets is not None:  # 이어 붙인 오디오의 시각 → 원본 시각
            from .trim import remap_segments, remap_spans
            remap_segments(segs, offsets)
            if turns is not None:
                turns, seg_embs = remap_spans(turns, offsets), remap_spans(seg_embs, offsets)
            if picker is not None:
                runs = meta["language_detect"]["regions"]["runs"]
                runs[:] = [[round(a, 1), round(b, 1), x] for a, b, x in remap_spans(runs, offsets)]

    t = Transcript(source=src.name, duration=duration, engine=f"{engine.name}:{getattr(engine, 'model', '')}",
                   language=language, segments=segs, meta=meta)
    from .bounds import estimate, summary
    meta["meeting_bounds"] = estimate(t)
    if meta["meeting_bounds"]["confidence"] != "none":
        log(f"회의 구간 추정 {summary(meta['meeting_bounds'], duration)}")
    if turns is not None and embs and rename:  # 전사된 말이 없으면 화자N도 없어 사이드카를 만들 수 없다
        _voices(t, seg_path, embs, seg_embs, turns, rename, args)
    from . import gaps
    if sus := gaps.suspects(t):
        meta["gap_suspects"] = sus
        log(f"⚠ 전사 누락 의심 {len(sus)}곳(raw.md에 표시): "
            + ", ".join(f"{fmt_ts(g['start'])}-{fmt_ts(g['end'])} {gaps.note(g)}" for g in sus))
    t.to_json(seg_path)
    raw_path.write_text(render_raw(t, src.stem), encoding="utf-8")
    if ctx:
        from .corrections import write_corrections
        n = write_corrections(t, ctx, out_dir / f"{src.stem}.corrections.json", args.series)
        log(f"보정 후보 {n}건")
    log(f"→ {raw_path}")
    return raw_path


def _detect_language(engine, wav: Path, turns, meta: dict) -> str:
    """말소리 구간에서 언어를 판별해 meta["language_detect"]에 남기고 전사에 쓸 언어를 돌려준다."""
    from . import langid
    regions = None
    if turns:
        from .diarize import speech_regions
        regions = speech_regions(turns)
    t0 = time.monotonic()
    det = langid.detect(audio.load_wav(wav), regions, engine.detect_language)
    det["sec"] = round(time.monotonic() - t0, 1)
    meta["language_detect"] = det
    log(f"언어 판별 {langid.summary(det)} · 전사 언어 {det['language']}")
    return det["language"]


def _region_picker(engine, det: dict, regions, args):
    """`--mixed-language per-region`이고 녹음이 섞였으면 청크마다 언어를 고르는 함수, 아니면 None."""
    if getattr(args, "mixed_language", "ko") != "per-region" or det["verdict"] != "mixed":
        return None
    from . import langid
    cands = langid.candidates_of(det)
    if len(cands) < 2:
        return None
    if not regions:
        log("구간별 언어는 화자분리 청크가 있어야 함(--no-diarize·--no-vad면 쓸 수 없음) — ko로 전사")
        return None
    log(f"섞인 녹음: 청크마다 {'·'.join(cands)} 중에서 언어를 골라 전사")
    return langid.RegionPicker(engine.language_probs, cands)


def trim_min_gap(args) -> float:
    """--trim-min-gap(분) → 초. 옵션이 없는 args(테스트 등)는 기본값."""
    from . import trim
    m = getattr(args, "trim_min_gap", None)
    return trim.MIN_GAP if m is None else m * 60.0


def _min_gap_minutes(v: str) -> float:
    m = float(v)
    if not m >= 1:  # 판정 창이 1분이라 그보다 짧은 무음은 가릴 수 없다
        raise argparse.ArgumentTypeError("1분 이상이어야 함")
    return m


def _trim_silence(wav: Path, out: Path, meta: dict, min_gap: float | None = None):
    """긴 무음(녹음기를 안 끈 공백)을 빼고 이어 붙인 wav를 만든다. 자를 게 없으면 (wav, None)."""
    from . import speechcheck, trim
    data = audio.load_wav(wav)
    db = trim.loudness(data)
    # 잘라낼 후보가 있을 때만 VAD를 올린다(대부분의 녹음은 자를 곳이 없다)
    first = trim.plan(db, trim.MIN_GAP if min_gap is None else min_gap)
    check = speechcheck.cut_checker(data) if first.trims() else None
    p = first if check is None else trim.plan(db, first.min_gap, vad=check)
    if first.trims() and check is None:
        log("말소리 확인(VAD)을 쓸 수 없어 소리 크기만 보고 자름 — 먼 말소리가 잘릴 수 있음(--no-trim)")
    if p.speech:
        log(f"무음 후보 {len(p.speech)}곳은 VAD가 말소리로 들어 자르지 않음: "
            + ", ".join(f"{fmt_ts(s)}-{fmt_ts(e)}(말소리 {r:.0%})" for s, e, r in p.speech))
    if p.restored:
        log(f"무음 후보 {len(p.restored)}곳은 말소리 구간보다 충분히 조용하지 않아 자르지 않음(임계 {p.threshold:.0f}dB): "
            + ", ".join(f"{fmt_ts(s)}-{fmt_ts(e)}" for s, e in p.restored))
    if not p.trims():
        if p.restored or p.speech:  # 자르지 않았어도 판정 근거는 남긴다
            meta["trim_skipped"] = {"threshold_db": round(p.threshold, 1),
                                    "restored": [[round(s, 1), round(e, 1)] for s, e in p.restored],
                                    "speech": [[round(s, 1), round(e, 1), r] for s, e, r in p.speech]}
        return wav, None
    m = trim.OffsetMap(p.keep)
    audio.write_wav(out, trim.cut_audio(data, p.keep))
    meta["trim"] = trim.meta(p, m)
    log(f"긴 무음 {len(p.cut)}곳 잘라냄: {fmt_ts(p.duration)} → {fmt_ts(p.kept_sec)} (임계 {p.threshold:.0f}dB)")
    if p.review:
        log("잘라낸 곳 중 약한 소리가 있던 구간(다시 들어 볼 것, 필요하면 --no-trim): "
            + ", ".join(f"{fmt_ts(s)}-{fmt_ts(e)}" for s, e in p.review))
    return out, m


def _voices(t: Transcript, seg_path: Path, embs: dict, seg_embs: list, turns: list, rename: dict[str, str],
            args) -> None:
    """목소리 사이드카를 남기고, 목소리 DB가 있으면 화자에 실명을 붙인다."""
    from . import voices
    side = voices.sidecar_path(seg_path)
    voices.save_sidecar(side, embs, turns, rename, seg_embs)
    if not args.no_voices and (n := voices.annotate(t, side)):
        log(f"목소리 DB: 화자 {n}명에 이름 붙임")


# `rec2md <서브커맨드> ...`는 rec2md.cmd_<이름>.main(argv)로 넘긴다. 그 외 인자는 전사 대상 파일
SUBCOMMANDS = {"voices", "render", "series", "bounds", "notes", "review", "batch", "index", "remote", "ingest",
               "ingest-service", "placement", "changes"}


def main(argv: list[str] | None = None) -> None:
    load_dotenv(ENV_FILE)
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in SUBCOMMANDS:
        import importlib
        try:
            mod = importlib.import_module(f".cmd_{argv[0].replace('-', '_')}", __package__)
        except ModuleNotFoundError as e:
            if e.name != f"{__package__}.cmd_{argv[0].replace('-', '_')}":  # 명령 모듈 안의 의존성 누락은 그대로 보여준다
                raise
            raise SystemExit(f"아직 구현되지 않은 명령: {argv[0]}") from e
        return mod.main(argv[1:])
    args = build_parser().parse_args(argv)

    for src in args.inputs:
        if not src.is_file():
            raise SystemExit(f"파일 없음: {src}")
        if args.remote:
            from .remote import RemoteError
            try:
                run_one(src, args)
            except RemoteError as e:
                raise SystemExit(str(e)) from None
        else:
            run_one(src, args)


def build_parser(prog: str = "rec2md", inputs: bool = True) -> argparse.ArgumentParser:
    """전사(run_one) 옵션 파서. `rec2md batch`도 같은 옵션을 받으려고 따로 뺐다."""
    p = argparse.ArgumentParser(prog=prog, description="녹음·영상 → 화자 구분 녹취록 Markdown")
    if inputs:
        p.add_argument("inputs", nargs="+", type=Path, help="오디오/영상 파일 (mp3, m4a, wav, mp4, mov …)")
    p.add_argument("--engine", default="local", choices=["local"])
    p.add_argument("--model", help="엔진별 모델 (local 기본: whisper-large-v3-turbo)")
    p.add_argument("--language", default="ko",
                   help=f"전사 언어 (기본 ko). {AUTO}면 말소리 처음·중간·끝 30초로 판별하고, 섞였거나 판단할 수 없으면 ko")
    p.add_argument("--mixed-language", choices=["ko", "per-region"], default="ko",
                   help="--language auto에서 언어가 섞인 녹음의 처리: ko(기본, 전부 ko) 또는 "
                        "per-region(화자분리 청크마다 판별한 언어로 전사)")
    p.add_argument("--speakers", type=int, help="화자 수를 알면 지정 (정확도 향상)")
    p.add_argument("--no-diarize", action="store_true", help="화자분리 생략 (말소리 구간 청킹도 같이 꺼짐)")
    p.add_argument("--no-vad", action="store_true", help="말소리 구간 청킹 없이 파일 전체를 한 번에 전사")
    p.add_argument("--no-voices", action="store_true", help="목소리 DB로 화자 실명 붙이기 생략")
    p.add_argument("--no-trim", action="store_true",
                   help="긴 무음(녹음기를 안 끈 공백)을 잘라내지 않고 그대로 처리")
    p.add_argument("--trim-min-gap", type=_min_gap_minutes, metavar="분",
                   help="이 길이(분) 이상 이어지는 무음만 잘라냄 (기본 5분, 1분 이상)")
    p.add_argument("--out", help="출력 폴더 (기본: 원본 옆)")
    p.add_argument("--series", help="회의 시리즈 맥락 (~/.config/rec2md/series/<이름>, rec2md series init)")
    p.add_argument("--context", action="append", type=Path,
                   help="이번 회의 자료 (md·txt·hwpx·docx·pdf) → 용어 후보. 여러 개면 반복")
    p.add_argument("--no-prompt", dest="prompt", action="store_false",
                   help="맥락을 Whisper initial_prompt로 넘기지 않음 (보정 후보 추출만)")
    p.add_argument("--remote", metavar="HOST",
                   help="ssh로 HOST(예: studio)에 전사를 맡기고 결과를 받아 옴. 양쪽에 rec2md 필요 (rec2md remote --help)")
    return p


if __name__ == "__main__":
    main()
