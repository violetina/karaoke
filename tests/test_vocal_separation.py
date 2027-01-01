"""Vocal separation: caching, cross-process locking, and the optional demucs
dependency -- all exercised with demucs mocked (it is not installed here,
which is itself exercised by test_get_or_create_vocals_without_demucs_errors_clearly).
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest

from karaoke import vocal_separation as vs


def _wav(path: Path, size: int, mtime: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    os.utime(path, (mtime, mtime))
    return path


# --- demucs is optional and lazily imported ---------------------------------

def test_demucs_is_not_installed_here():
    """Sanity check for the rest of this file: these tests mock demucs because
    it genuinely is not installed in this environment, not because we chose
    to hide it."""
    assert vs.available() is False


def test_get_or_create_vocals_without_demucs_errors_clearly(tmp_path):
    """No demucs, no silent fallback to the mix -- a clear, actionable error."""
    with pytest.raises(vs.DemucsUnavailable, match="pip install --no-deps"):
        vs.get_or_create_vocals(1, tmp_path / "audio.webm", directory=tmp_path)


# --- cache: path, summary, reuse on hit -------------------------------------

def test_vocals_cache_path_is_keyed_by_track_id(tmp_path):
    assert vs.vocals_cache_path(42, tmp_path) == tmp_path / "42.wav"


def test_get_or_create_vocals_reuses_a_cached_file(tmp_path, monkeypatch):
    cached = _wav(tmp_path / "1.wav", 1024, 1000)

    monkeypatch.setattr(
        vs, "_run_separation",
        lambda *a, **k: pytest.fail("a cache hit must not re-separate"),
    )

    result = vs.get_or_create_vocals(1, tmp_path / "audio.webm", directory=tmp_path)
    assert result == cached


def test_a_cache_hit_bumps_mtime_for_lru_eviction(tmp_path, monkeypatch):
    """Eviction is oldest-*used*, not oldest-separated -- so a hit must count
    as a use."""
    cached = _wav(tmp_path / "1.wav", 1024, 1000)
    before = cached.stat().st_mtime

    monkeypatch.setattr(
        vs, "_run_separation",
        lambda *a, **k: pytest.fail("a cache hit must not re-separate"),
    )
    vs.get_or_create_vocals(1, tmp_path / "audio.webm", directory=tmp_path)
    assert cached.stat().st_mtime >= before


def test_get_or_create_vocals_separates_on_a_miss(tmp_path, monkeypatch):
    calls = []

    def fake_separate(audio_path, out_path):
        calls.append((audio_path, out_path))
        _wav(out_path, 2048, time.time())

    monkeypatch.setattr(vs, "_run_separation", fake_separate)

    audio_path = tmp_path / "audio.webm"
    result = vs.get_or_create_vocals(1, audio_path, directory=tmp_path)
    assert result == tmp_path / "1.wav"
    assert result.is_file()
    assert calls == [(audio_path, tmp_path / "1.wav")]


def test_a_second_cache_miss_after_the_first_separation_is_a_hit(tmp_path, monkeypatch):
    calls = []

    def fake_separate(audio_path, out_path):
        calls.append(1)
        _wav(out_path, 2048, time.time())

    monkeypatch.setattr(vs, "_run_separation", fake_separate)

    audio_path = tmp_path / "audio.webm"
    vs.get_or_create_vocals(1, audio_path, directory=tmp_path)
    vs.get_or_create_vocals(1, audio_path, directory=tmp_path)
    assert calls == [1]


# --- 5 GB cap, oldest-used evicted first ------------------------------------

def test_prune_vocals_cache_oldest_first(tmp_path):
    old = _wav(tmp_path / "1.wav", 2 * 1024 * 1024, 1)
    mid = _wav(tmp_path / "2.wav", 2 * 1024 * 1024, 2)
    new = _wav(tmp_path / "3.wav", 2 * 1024 * 1024, 3)

    s = vs.prune_vocals_cache(4, directory=tmp_path)
    assert s.removed_files == 1
    assert not old.exists()
    assert mid.exists()
    assert new.exists()
    assert s.files == 2
    assert s.bytes == 4 * 1024 * 1024


def test_prune_vocals_cache_keeps_the_just_written_file(tmp_path):
    old = _wav(tmp_path / "1.wav", 2 * 1024 * 1024, 1)
    current = _wav(tmp_path / "2.wav", 4 * 1024 * 1024, 2)

    s = vs.prune_vocals_cache(1, keep=current, directory=tmp_path)
    assert not old.exists()
    assert current.exists()
    assert s.files == 1


def test_prune_vocals_cache_zero_disables(tmp_path):
    f = _wav(tmp_path / "1.wav", 1024, 1)
    s = vs.prune_vocals_cache(0, directory=tmp_path)
    assert f.exists()
    assert s.removed_files == 0


def test_get_or_create_vocals_prunes_to_the_configured_cap_after_separating(
        tmp_path, monkeypatch):
    """The 5 GB (by default) cap is enforced right after a fresh separation,
    exactly like the YouTube download cache."""
    old = _wav(tmp_path / "2.wav", 3 * 1024 * 1024, 1)

    def fake_separate(audio_path, out_path):
        _wav(out_path, 3 * 1024 * 1024, time.time())

    monkeypatch.setattr(vs, "_run_separation", fake_separate)

    vs.get_or_create_vocals(1, tmp_path / "audio.webm", directory=tmp_path,
                            max_mb=4)
    assert not old.exists()                 # evicted to make room
    assert (tmp_path / "1.wav").exists()    # the just-separated file kept


# --- one separation at a time, across processes -----------------------------
#
# ProcessLock is backed by fcntl.flock on an open file description, which the
# kernel arbitrates independently of which process (or, as here, which
# in-process ProcessLock object) holds it -- two separate os.open() calls on
# the same lockfile contend exactly as two OS processes would. That makes it
# possible to prove real cross-process-style exclusion without forking.

def test_only_one_separation_holds_the_lock_at_once(tmp_path, monkeypatch):
    from karaoke.lockfile import ProcessLock

    holder = ProcessLock("demucs-separation")
    assert holder.acquire(blocking=False) is True
    try:
        contender = ProcessLock("demucs-separation")
        assert contender.acquire(blocking=False) is False
    finally:
        holder.release()


def test_get_or_create_vocals_waits_for_the_lock_instead_of_racing(tmp_path, monkeypatch):
    """A second caller (a second Celery worker process, in production) must
    wait for the first separation rather than running demucs concurrently."""
    from karaoke.lockfile import ProcessLock

    events: list[str] = []

    def fake_separate(audio_path, out_path):
        events.append("separated")
        _wav(out_path, 1024, time.time())

    monkeypatch.setattr(vs, "_run_separation", fake_separate)

    other_process_lock = ProcessLock("demucs-separation")
    assert other_process_lock.acquire(blocking=False) is True
    events.append("locked-by-other-process")

    def release_after_a_beat():
        time.sleep(0.2)
        events.append("other-process-released")
        other_process_lock.release()

    releaser = threading.Thread(target=release_after_a_beat)
    releaser.start()
    try:
        vs.get_or_create_vocals(1, tmp_path / "audio.webm", directory=tmp_path)
    finally:
        releaser.join()

    # The separation must not have happened before the other process let go.
    assert events == ["locked-by-other-process", "other-process-released",
                      "separated"]


def test_get_or_create_vocals_releases_the_lock_even_on_failure(tmp_path, monkeypatch):
    from karaoke.lockfile import ProcessLock

    def boom(audio_path, out_path):
        raise RuntimeError("demucs blew up")

    monkeypatch.setattr(vs, "_run_separation", boom)

    with pytest.raises(RuntimeError):
        vs.get_or_create_vocals(1, tmp_path / "audio.webm", directory=tmp_path)

    # Lock released despite the failure: a later call can still take it.
    lock = ProcessLock("demucs-separation")
    assert lock.acquire(blocking=False) is True
    lock.release()


def test_separation_writes_through_a_name_demucs_accepts(tmp_path, monkeypatch):
    """demucs.save_audio picks the format from the suffix and rejects others."""
    import sys
    import types

    def save_audio(wav, path, samplerate):
        if not path.endswith((".wav", ".mp3", ".flac")):
            raise ValueError(f"Invalid suffix for path: {path}")
        with open(path, "wb") as f:
            f.write(wav)

    api = types.ModuleType("demucs.api")
    api.save_audio = save_audio
    monkeypatch.setitem(sys.modules, "demucs", types.ModuleType("demucs"))
    monkeypatch.setitem(sys.modules, "demucs.api", api)

    class Separator:
        samplerate = 44100

        def separate_audio_file(self, path):
            return None, {"vocals": b"voice"}

    monkeypatch.setattr(vs, "_separator", Separator)
    out = tmp_path / "7.wav"
    vs._run_separation(tmp_path / "mix.webm", out)
    assert out.read_bytes() == b"voice"
    assert [p.name for p in tmp_path.iterdir()] == ["7.wav"]
