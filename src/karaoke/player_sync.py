"""Follow whatever a desktop player is playing, with lyrics at its position.

Behind ``karaoke --player-sync``. Song after song: it takes the player that is
actually playing, looks the song up in the library (then online), and renders
the lyrics at the player's own position. Songs without timed lyrics are
skipped; it waits for the next one.

The colour follows the stored mood timeline, drawn as a bar under the lyrics.
Everything comes from the library: no audio analysis runs here, which keeps it
much lighter than the full TUI.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Optional

from rich.console import Console
from rich.live import Live
from rich.markup import escape
from rich.panel import Panel
from rich.text import Text

from . import detect, localcache, mood_timeline, playerctl
from .identify import SongRef
from .logger import log
from .player import _MOOD_BORDER, LyricTimeline, _active_mood, _render_body, get_synced, timeline_from_lyrics

#: Seconds between questions to the player; the position is interpolated between.
POLL_S = 1.0
FRAME_S = 0.1
BAR_CELLS = 48


@dataclass(frozen=True)
class Playing:
    """What a player reported, and when."""

    track: detect.Detection
    position: float
    at: float  # time.monotonic() when the position was read

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.track.artist, self.track.title, self.track.url)

    def now(self) -> float:
        return self.position + time.monotonic() - self.at


def read_player() -> Optional[Playing]:
    """The song a player is playing right now, or None when nothing plays."""
    name = detect.preferred_player(playerctl.playing_players())
    # playing_players() may return a lone player without checking its status.
    if not name or playerctl.status(name) != "Playing":
        return None
    track = detect.classify(playerctl.current_metadata(name))
    position = playerctl.position(name, timeout=2.0)
    if not track.is_active or not track.title or position is None:
        return None
    return Playing(track, position, time.monotonic())


@dataclass(frozen=True)
class Song:
    """What is needed to draw one song."""

    heading: str
    timeline: LyricTimeline
    offset: float = 0.0                      # saved for this song, seconds
    moods: Optional[dict[str, Any]] = None   # stored mood timeline
    facts: str = ""                          # key and tempo

    def mood_at(self, elapsed: float) -> tuple[str, str]:
        """(mood, word for it); from the lyric line when no timeline is stored."""
        segment = mood_timeline.at(self.moods, elapsed) if self.moods else None
        if segment:
            return segment["mood"], segment.get("feeling") or segment["mood"]
        mood = _active_mood(self.timeline, elapsed)
        return mood, mood


def find_song(track: detect.Detection, use_cache: bool = True) -> Song:
    """Lyrics, saved offset and mood for a song: library first, then online."""
    artist, title, lyrics = track.artist, track.title, None
    offset, moods, facts = 0.0, None, ""
    if use_cache:
        try:
            with localcache.connect() as conn:
                artist, title, lyrics = detect.resolve_lyrics(track, conn)
                track_id = localcache.find_track_id(artist, title, conn)
                if track_id is not None:
                    offset = localcache.get_sync_offset(track_id, conn, track.media_type) or 0.0
                    moods = mood_timeline.load(track_id, conn)
                    row = conn.execute("SELECT resolved_key, bpm FROM track_analysis WHERE track_id = %s",
                                       (track_id,)).fetchone()
                    if row:
                        facts = "  ·  ".join(filter(None, [
                            row["resolved_key"], f"{row['bpm']:.0f} BPM" if row["bpm"] else ""]))
        except Exception:
            log.warning("player-sync: library lookup failed for %s - %s", artist, title, exc_info=True)
    if lyrics is None or not lyrics.has_synced:
        lyrics = get_synced(
            SongRef(artist=artist, title=title, album=track.album, url=track.url,
                    duration=track.duration, source="player"),
            use_cache=use_cache, stats_mode="player")
    return Song(f"{artist} - {title}".strip(" -"), timeline_from_lyrics(lyrics), offset, moods, facts)


def mood_bar(song: Song, elapsed: float) -> Text:
    """The song's moods from start to end, with a marker where we are."""
    bar = Text()
    length = float((song.moods or {}).get("duration_s") or 0)
    if length <= 0:
        return bar
    here = min(BAR_CELLS - 1, int(elapsed / length * BAR_CELLS))
    for cell in range(BAR_CELLS):
        mood, _ = song.mood_at((cell + 0.5) / BAR_CELLS * length)
        colour = _MOOD_BORDER.get(mood, "cyan")
        bar.append("●" if cell == here else "━", style="bold white" if cell == here else colour)
    return bar


def frame(song: Song, elapsed: float, note: str = "") -> Panel:
    """One screen: the lyrics, the mood bar, and a line of facts."""
    mood, feeling = song.mood_at(elapsed)
    body = Text("\n")
    _render_body(body, song.timeline, elapsed, mood=mood)
    bar = mood_bar(song, elapsed)
    if bar:
        body.append("\n")
        body.append_text(bar)
    return Panel(body, title=f"[bold]{escape(song.heading)}[/]", padding=(0, 2),
                 subtitle="  ·  ".join(filter(None, [note, feeling, song.facts])),
                 border_style=_MOOD_BORDER.get(mood, "cyan"))


def play_synced_to_player(use_cache: bool = True, offset: float = 0.0) -> None:
    """Follow the playing desktop player until Ctrl+C."""
    console = Console()
    console.print("[dim]Following the desktop player. Ctrl+C to stop.[/]")
    shown: Optional[tuple[str, str, str]] = None      # the song already looked up
    candidate: Optional[tuple[str, str, str]] = None  # a new song, seen once
    waiting = False
    try:
        while True:
            playing = read_player()
            if playing is None:
                if not waiting:
                    console.print("[dim]Nothing is playing. Waiting...[/]")
                waiting = True
            else:
                waiting = False
                # Browsers update artist and title one after the other, so a new
                # song counts only when it is reported twice in a row.
                if playing.key != shown and playing.key == candidate:
                    shown = playing.key
                    song = find_song(playing.track, use_cache)
                    if song.timeline.lines:
                        _show(console, song, shown, offset - song.offset)
                        continue
                    console.print(f"[yellow]No synced lyrics for {escape(song.heading)}. Waiting for the next song...[/]")
                candidate = playing.key
            time.sleep(POLL_S)
    except KeyboardInterrupt:
        console.print("\n[dim]Stopped.[/]")


def _show(console: Console, song: Song, key: tuple[str, str, str], offset: float) -> None:
    """Render one song until the player moves to another one."""
    playing = read_player()
    elapsed = playing.now() if playing else 0.0
    next_poll = time.monotonic() + POLL_S
    with Live(frame(song, max(0.0, elapsed + offset)), console=console,
              auto_refresh=False, screen=True) as live:
        while True:
            if time.monotonic() >= next_poll:
                playing = read_player()
                next_poll = time.monotonic() + POLL_S
                if playing and playing.key != key:
                    return
            if playing:  # paused: keep the last line on screen
                elapsed = playing.now()
            live.update(frame(song, max(0.0, elapsed + offset), "" if playing else "paused"), refresh=True)
            time.sleep(FRAME_S if playing else POLL_S)
