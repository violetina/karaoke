"""Benchmark: does transcribing an isolated vocal stem line up lyrics better
than transcribing the full mix, and what does separation cost in seconds?

Read-only end to end. It selects tracks that already have LRCLIB-sourced
synced lyrics and a cached audio file on disk, transcribes each one twice
(mix, then its separated vocal stem) with the *same* Whisper settings, aligns
each transcript against the plain lyrics text with :func:`karaoke.lyric_align
.align_lines`, and only afterwards compares the result to the real LRCLIB
timings to score it. The ground-truth timings are read once, at the very end,
purely to grade the output -- they are never passed to the aligner, which is
given nothing but plain text and whatever Whisper produced, exactly as it
would see in production.

This does NOT call :func:`karaoke.postprocess_worker.run_sync_logic`: that
function writes the result back to the lyrics table and will go fetch LRCLIB
for tracks that do not already have it. Nothing here writes to the database,
downloads audio, or mutates a row.

Usage:
    python -m scripts.bench_vocals_align [--limit 20] [--model small]
"""
from __future__ import annotations

import argparse
import statistics
import time
from pathlib import Path
from typing import Optional

from karaoke import localcache, lyric_align, vocal_separation, whisper_sync
from karaoke.lyric_language import detect as detect_language
from karaoke.lyrics import parse_lrc
from karaoke.logger import log
from karaoke.postprocess_worker import _get_cached_audio_path

#: How much a separated stem's length may drift from the mix's before the
#: comparison is considered no longer duration-matched and the track is
#: skipped -- demucs is expected to preserve length exactly, so this is a
#: sanity bound, not a tolerance anyone should need to widen.
MAX_DURATION_DRIFT_S = 1.0

#: Largest difference between the audio file and the library's duration.
MAX_VERSION_DRIFT_S = 3.0

NOTICEABLE_S = 0.3  # same threshold eval_align.py uses for "a singer would notice"


def candidate_tracks(conn, limit: int) -> list[dict]:
    """Up to `limit` tracks with LRCLIB-sourced synced lyrics and a cached
    audio file. Read-only: a SELECT plus a local filesystem stat, nothing
    else."""
    rows = conn.execute(
        """
        SELECT l.track_id, l.synced_lyrics, l.plain_lyrics,
               t.artist, t.title, t.duration, a.bpm
        FROM lyrics l
        JOIN tracks t ON t.track_id = l.track_id
        LEFT JOIN track_analysis a ON a.track_id = t.track_id
        WHERE l.kind = 'approved' AND l.source = 'lrclib'
          AND l.synced_lyrics IS NOT NULL AND l.synced_lyrics != ''
          AND l.plain_lyrics IS NOT NULL AND l.plain_lyrics != ''
        ORDER BY md5(l.track_id::text)
        """
    ).fetchall()

    out = []
    for row in rows:
        url = _source_url_for_track(row["track_id"], conn)
        if not url:
            continue
        audio_path = _get_cached_audio_path(url)
        if not audio_path:
            continue
        out.append({**dict(row), "audio_path": audio_path})
        if len(out) >= limit:
            break
    return out


def _source_url_for_track(track_id: int, conn) -> Optional[str]:
    """Any known source URL for this track (read-only; mirrors the preference
    order dashboard_api._best_source_url_for_track uses, without importing the
    FastAPI app just for one query)."""
    row = conn.execute(
        "SELECT url FROM sources WHERE track_id = %s AND url IS NOT NULL"
        " ORDER BY source_id LIMIT 1",
        (track_id,),
    ).fetchone()
    return row["url"] if row else None


def _probe_duration(path: Path) -> Optional[float]:
    """Audio duration in seconds, mutagen first then ffprobe -- the same
    fallback order postprocess_worker.run_sync_logic uses, duplicated here
    rather than imported because it is inlined there, not a shared helper."""
    try:
        from mutagen import File as MutagenFile

        mf = MutagenFile(str(path))
        if mf and mf.info and getattr(mf.info, "length", None):
            return float(mf.info.length)
    except Exception:
        pass
    try:
        import subprocess

        res = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, text=True, timeout=5, check=True,
        )
        return float(res.stdout.strip())
    except Exception:
        return None


def score(produced: list[tuple[float, str]],
          truth: list[tuple[float, str]]) -> Optional[dict]:
    """Line-start error against ground truth, paired by position (the same
    approach scripts/eval_align.py uses)."""
    if not truth or not produced:
        return None
    pairs = list(zip(produced, truth))
    if not pairs:
        return None
    absolute = [abs(p[0] - t[0]) for p, t in pairs]
    return {
        "lines_compared": len(pairs),
        "median_line_start_error_s": statistics.median(absolute),
        "within_noticeable": sum(1 for d in absolute if d <= NOTICEABLE_S) / len(absolute),
    }


def run_one_condition(audio_path: Path, lines: list[str], language: Optional[str],
                      model_size: str, total_duration: Optional[float],
                      bpm: Optional[float]) -> dict:
    """Transcribe + align one audio file; return timing and anchoring stats.
    Whisper settings (model_size, language, and everything else left at
    whisper_sync's defaults) are identical for the mix and the vocals calls --
    only the audio path differs."""
    t0 = time.time()
    words = whisper_sync.transcribe_to_words(
        str(audio_path), text="\n".join(lines), model_size=model_size, language=language)
    whisper_s = time.time() - t0

    report: dict = {}
    produced = lyric_align.align_lines(
        lines, words, total_duration=total_duration, bpm=bpm, report=report)

    return {
        "whisper_s": whisper_s,
        "words": len(words),
        "anchored": report.get("anchored", 0),
        "lines": report.get("lines", len(lines)),
        "produced": [(t, text) for t, text in produced],
    }


def evaluate(limit: int, model_size: str) -> int:
    conn = localcache.connect()
    tracks = candidate_tracks(conn, limit)
    print(f"{len(tracks)} track(s) with lrclib-sourced synced lyrics and a "
          f"cached audio file (asked for up to {limit})\n")
    if not tracks:
        print("nothing to benchmark -- no track has both a lrclib sync and a "
              "cached audio file on disk.")
        conn.close()
        return 0

    mix_errors, vocals_errors = [], []
    mix_anchored_shares, vocals_anchored_shares = [], []
    separation_seconds, mix_whisper_seconds, vocals_whisper_seconds = [], [], []
    scored = 0

    for row in tracks:
        label = f"{row['artist']} - {row['title']}"
        truth = parse_lrc(row["synced_lyrics"])
        plain = row["plain_lyrics"]
        audio_path = row["audio_path"]
        mix_duration = _probe_duration(audio_path)

        print(label)
        if not truth:
            print("  no parseable ground-truth timings; skipped\n")
            continue

        # LRCLIB timings belong to one version of a song; another edit would
        # score both conditions against the wrong clock.
        if (mix_duration and row["duration"]
                and abs(mix_duration - row["duration"]) > MAX_VERSION_DRIFT_S):
            print(f"  audio is {mix_duration:.0f}s, library says "
                  f"{row['duration']:.0f}s: another version; skipped\n")
            continue
        # The words of the timed lines themselves, so produced and true lines
        # pair one to one. plain_lyrics can have a different number of lines.
        truth = [(t, text) for t, text in truth if text.strip()]
        lines = [text for _, text in truth]

        language = detect_language(plain)

        mix = run_one_condition(audio_path, lines, language, model_size, mix_duration, row["bpm"])
        mix_stats = score(mix["produced"], truth)

        t0 = time.time()
        try:
            vocals_path = vocal_separation.get_or_create_vocals(row["track_id"], audio_path)
        except vocal_separation.DemucsUnavailable as exc:
            print(f"  demucs not available, vocals condition skipped: {exc}\n")
            vocals_path = None
        separation_s = time.time() - t0

        vocals_stats = None
        if vocals_path is not None:
            vocals_duration = _probe_duration(vocals_path)
            if (mix_duration is not None and vocals_duration is not None
                    and abs(mix_duration - vocals_duration) > MAX_DURATION_DRIFT_S):
                print(f"  mix ({mix_duration:.1f}s) and vocals stem "
                      f"({vocals_duration:.1f}s) are not duration-matched; "
                      "vocals condition skipped\n")
            else:
                vocals = run_one_condition(vocals_path, lines, language, model_size,
                                           vocals_duration or mix_duration, row["bpm"])
                vocals_stats = score(vocals["produced"], truth)

        if mix_stats is None and vocals_stats is None:
            print("  nothing to compare for either condition\n")
            continue

        scored += 1
        if mix_stats:
            mix_errors.append(mix_stats["median_line_start_error_s"])
            mix_anchored_shares.append(mix["anchored"] / mix["lines"] if mix["lines"] else 0.0)
            mix_whisper_seconds.append(mix["whisper_s"])
            print(f"  mix:    anchored {mix['anchored']}/{mix['lines']} "
                  f"({mix['anchored'] / mix['lines'] * 100 if mix['lines'] else 0:.0f}%), "
                  f"median line-start error {mix_stats['median_line_start_error_s']:.2f}s, "
                  f"whisper {mix['whisper_s']:.1f}s")
        if vocals_stats:
            vocals_errors.append(vocals_stats["median_line_start_error_s"])
            vocals_anchored_shares.append(
                vocals["anchored"] / vocals["lines"] if vocals["lines"] else 0.0)
            vocals_whisper_seconds.append(vocals["whisper_s"])
            separation_seconds.append(separation_s)
            print(f"  vocals: anchored {vocals['anchored']}/{vocals['lines']} "
                  f"({vocals['anchored'] / vocals['lines'] * 100 if vocals['lines'] else 0:.0f}%), "
                  f"median line-start error {vocals_stats['median_line_start_error_s']:.2f}s, "
                  f"separation {separation_s:.1f}s, whisper {vocals['whisper_s']:.1f}s")
        print()

    print("=" * 62)
    print(f"{scored}/{len(tracks)} track(s) produced a comparable result\n")

    def _report(label: str, errors: list[float], shares: list[float]):
        if not errors:
            print(f"{label}: nothing scored")
            return
        print(f"{label}:")
        print(f"  median line-start error   {statistics.median(errors):.2f}s")
        print(f"  median anchored-line share {statistics.median(shares) * 100:.0f}%")

    _report("mix", mix_errors, mix_anchored_shares)
    _report("vocals", vocals_errors, vocals_anchored_shares)
    print()
    if mix_whisper_seconds:
        print(f"median whisper seconds, mix     {statistics.median(mix_whisper_seconds):.1f}s")
    if vocals_whisper_seconds:
        print(f"median whisper seconds, vocals  {statistics.median(vocals_whisper_seconds):.1f}s")
    if separation_seconds:
        print(f"median separation seconds       {statistics.median(separation_seconds):.1f}s")

    print()
    print("No time limit is enforced on separation yet -- this report is how that")
    print("decision gets made, not a conclusion already reached.")
    conn.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--limit", type=int, default=20)
    ap.add_argument("--model", default="small")
    args = ap.parse_args(argv)
    log.info("benchmarking vocals-aligned sync on up to %s tracks", args.limit)
    return evaluate(args.limit, args.model)


if __name__ == "__main__":
    raise SystemExit(main())
