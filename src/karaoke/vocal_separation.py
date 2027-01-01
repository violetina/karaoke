"""Isolate vocals from a track's mix with demucs, for Whisper-on-vocals sync.

Whisper transcribes sung words more reliably off an isolated vocal stem than
off the full mix, but separation is expensive (a GPU-hungry source-separation
model) and demucs is a large, optional dependency. This module:

- imports demucs lazily, so the rest of the app works without it installed and
  callers get a clear, actionable error when it is missing (see
  :func:`available` and :class:`DemucsUnavailable`);
- caches separated stems under the app's data directory, evicting the
  least-recently-*used* file first once the cache exceeds its budget (not just
  the oldest download -- see the mtime bump in :func:`get_or_create_vocals`),
  mirroring :mod:`karaoke.youtube`'s download cache;
- serialises separation with a cross-process lock (:class:`karaoke.lockfile.
  ProcessLock`), because the Celery worker runs four OS processes and a
  `threading.Lock` would only keep one of them honest. There is deliberately
  no timeout: the decision for now is to first measure seconds-per-song, not
  to guess at a budget.

Installing the optional stack::

    pip install --no-deps 'demucs==4.1.0'

``--no-deps`` keeps pip from resolving demucs's own ``torch`` requirement, which
in a clean environment pulled a new multi-gigabyte CUDA build, instead of using
the torch this project already has for ``karaoke.clap_vector``.
See the ``vocals`` extra in ``pyproject.toml`` for the rest of what demucs
needs, without torch/torchaudio in that list.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .config import settings
from .lockfile import ProcessLock
from .logger import log

#: Model name passed to demucs. htdemucs is the current default two-stem/
#: four-stem model; only the "vocals" stem is kept.
_MODEL_NAME = "htdemucs"

_INSTALL_HINT = (
    "Vocal separation needs the optional demucs package, which is not "
    "installed or failed to import. Install it with:\n"
    "    pip install --no-deps 'demucs==4.1.0'\n"
    "(--no-deps on purpose: pip could otherwise replace the torch already "
    "installed for CLAP embeddings. "
    "See the 'vocals' extra in pyproject.toml for its other dependencies.)"
)


class DemucsUnavailable(RuntimeError):
    """Raised when the optional demucs stack is not installed or fails to load."""


def available() -> bool:
    """Whether demucs can be imported in this environment."""
    try:
        import demucs.api  # noqa: F401
    except Exception:
        return False
    return True


_SEPARATOR = None  # lazily-constructed demucs.api.Separator, reused across calls


def _separator():
    """Return a cached demucs Separator, importing demucs on first use."""
    global _SEPARATOR
    if _SEPARATOR is None:
        try:
            from demucs.api import Separator
        except Exception as exc:
            raise DemucsUnavailable(_INSTALL_HINT) from exc
        _SEPARATOR = Separator(model=_MODEL_NAME)
    return _SEPARATOR


def _run_separation(audio_path: Path, out_path: Path) -> None:
    """Separate ``audio_path`` and write only its vocals stem to ``out_path``.

    Split out from :func:`get_or_create_vocals` so tests can monkeypatch just
    the heavy/optional part and exercise the cache and lock for real.
    """
    separator = _separator()
    try:
        from demucs.api import save_audio
    except Exception as exc:  # pragma: no cover - same install as _separator
        raise DemucsUnavailable(_INSTALL_HINT) from exc

    _origin, separated = separator.separate_audio_file(str(audio_path))
    vocals = separated.get("vocals")
    if vocals is None:
        raise RuntimeError("demucs did not produce a 'vocals' stem")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    # save_audio picks the format from the suffix and rejects anything unknown,
    # so the temporary name has to end in .wav too.
    tmp_path = out_path.with_name(out_path.stem + ".tmp.wav")
    save_audio(vocals, str(tmp_path), samplerate=separator.samplerate)
    os.replace(tmp_path, out_path)


@dataclass(frozen=True)
class VocalsCacheSummary:
    """Size/count report for the separated-vocals cache."""

    directory: Path
    files: int
    bytes: int
    removed_files: int = 0
    removed_bytes: int = 0

    @property
    def mib(self) -> float:
        return self.bytes / (1024 * 1024)


def vocals_cache_path(track_id: int, directory: Optional[Path] = None) -> Path:
    """Where a track's separated vocals stem lives, whether or not it exists yet."""
    root = Path(directory or settings.vocals_dir)
    return root / f"{track_id}.wav"


def _vocals_files(directory: Optional[Path] = None) -> list[Path]:
    """Cached vocals files, oldest-*used* first (see the mtime bump below)."""
    root = Path(directory or settings.vocals_dir)
    if not root.is_dir():
        return []
    files = [p for p in root.iterdir() if p.is_file() and p.suffix == ".wav"]
    return sorted(files, key=lambda p: (p.stat().st_mtime, p.name))


def vocals_cache_summary(directory: Optional[Path] = None) -> VocalsCacheSummary:
    """Report the current separated-vocals cache size/count."""
    root = Path(directory or settings.vocals_dir)
    files = _vocals_files(root)
    total = sum(p.stat().st_size for p in files)
    return VocalsCacheSummary(root, len(files), total)


def prune_vocals_cache(
    max_mb: int,
    *,
    keep: Optional[Path] = None,
    directory: Optional[Path] = None,
) -> VocalsCacheSummary:
    """Prune the vocals cache to at most ``max_mb`` MiB, oldest-used first.

    ``keep`` protects the file just written or just served, so a single large
    separation is never immediately evicted by its own write. ``max_mb <= 0``
    disables pruning.
    """
    root = Path(directory or settings.vocals_dir)
    files = _vocals_files(root)
    total = sum(p.stat().st_size for p in files)
    if max_mb <= 0:
        return VocalsCacheSummary(root, len(files), total)

    limit = max_mb * 1024 * 1024
    protected = keep.resolve() if keep else None
    removed_files = 0
    removed_bytes = 0

    for p in files:
        if total <= limit:
            break
        if protected and p.resolve() == protected:
            continue
        size = p.stat().st_size
        try:
            p.unlink()
        except OSError:
            continue
        total -= size
        removed_files += 1
        removed_bytes += size

    remaining = len(_vocals_files(root))
    return VocalsCacheSummary(root, remaining, total, removed_files, removed_bytes)


def get_or_create_vocals(
    track_id: int,
    audio_path: Path,
    *,
    directory: Optional[Path] = None,
    max_mb: Optional[int] = None,
) -> Path:
    """Return the isolated-vocals audio for ``track_id``, separating if needed.

    A cache hit touches the file's mtime so the cache evicts by *last use*,
    not just by when it was first separated. A cache miss takes a blocking,
    cross-process lock (one separation at a time across the whole Celery
    worker, deliberately without a timeout) and re-checks the cache after
    acquiring it, so two callers racing for the same track only separate once.
    """
    cache_path = vocals_cache_path(track_id, directory)
    if cache_path.is_file():
        os.utime(cache_path, None)
        return cache_path

    cap = settings.vocals_cache_max_mb if max_mb is None else max_mb
    lock = ProcessLock("demucs-separation")
    lock.acquire(blocking=True)
    try:
        if cache_path.is_file():  # someone else finished while we waited
            os.utime(cache_path, None)
            return cache_path
        log.info("vocal_separation: separating vocals for track %s", track_id)
        _run_separation(Path(audio_path), cache_path)
        prune_vocals_cache(cap, keep=cache_path, directory=directory)
        return cache_path
    finally:
        lock.release()
