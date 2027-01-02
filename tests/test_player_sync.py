"""karaoke --player-sync: which player, which lyrics, and when a song changes."""
from unittest import mock

import pytest

from karaoke import cli, player_sync as ps
from karaoke.detect import Detection
from karaoke.lyrics import Lyrics
from karaoke.playerctl import PlayerMetadata


def playing(title, position=10.0, artist="Band"):
    return ps.Playing(Detection("scan", "chromium", artist, title), position, ps.time.monotonic())


@pytest.fixture
def player(monkeypatch):
    """One Chrome player whose status the test can change."""
    state = {"status": "Playing"}
    monkeypatch.setattr(ps.playerctl, "playing_players", lambda: ["chromium.instance1"])
    monkeypatch.setattr(ps.playerctl, "status", lambda name: state["status"])
    monkeypatch.setattr(ps.playerctl, "position", lambda name, timeout=0: 42.0)
    monkeypatch.setattr(ps.playerctl, "current_metadata", lambda name: PlayerMetadata(
        artist="Band", title="Song", mpris_name="chromium"))
    return state


def test_reads_the_playing_player(player):
    now = ps.read_player()
    assert (now.track.artist, now.track.title, now.position) == ("Band", "Song", 42.0)


def test_a_paused_player_is_not_playing(player):
    player["status"] = "Paused"
    assert ps.read_player() is None


def test_nothing_playing_never_falls_back_to_our_own_idle_player(monkeypatch):
    monkeypatch.setattr(ps.playerctl, "playing_players", lambda: [])
    ask = mock.Mock()
    monkeypatch.setattr(ps.playerctl, "current_metadata", ask)
    assert ps.read_player() is None
    ask.assert_not_called()


MOODS = {"duration_s": 100.0, "segments": [
    {"start_s": 0.0, "end_s": 50.0, "mood": "sad", "feeling": "blue"},
    {"start_s": 50.0, "end_s": 100.0, "mood": "angry", "feeling": "frustrated"}]}


@pytest.fixture
def library(monkeypatch):
    """A library that knows one song; the test fills in what it returns."""
    conn = mock.MagicMock()
    conn.__enter__.return_value.execute.return_value.fetchone.return_value = {"resolved_key": "E minor", "bpm": 129.2}
    monkeypatch.setattr(ps.localcache, "connect", lambda: conn)
    monkeypatch.setattr(ps.localcache, "find_track_id", lambda a, t, c: 7)
    monkeypatch.setattr(ps.localcache, "get_sync_offset", lambda i, c, m: 0.4)
    monkeypatch.setattr(ps.mood_timeline, "load", lambda i, c: MOODS)


def test_library_lyrics_win_and_bring_offset_mood_and_facts(monkeypatch, library):
    monkeypatch.setattr(ps.detect, "resolve_lyrics", lambda t, c: (
        "Band", "Song", Lyrics(synced_raw="[00:01.00] hello", lines=[(1.0, "hello")])))
    online = mock.Mock()
    monkeypatch.setattr(ps, "get_synced", online)
    song = ps.find_song(playing("Song").track)
    assert (song.heading, song.timeline.lines[0][1], song.offset) == ("Band - Song", "hello", 0.4)
    assert song.facts == "E minor  ·  129 BPM"
    assert song.mood_at(60) == ("angry", "frustrated")
    online.assert_not_called()


def test_a_song_the_library_lacks_is_looked_up_online(monkeypatch, library):
    monkeypatch.setattr(ps.detect, "resolve_lyrics", lambda t, c: ("Band", "Song", None))
    monkeypatch.setattr(ps.localcache, "find_track_id", lambda a, t, c: None)
    monkeypatch.setattr(ps, "get_synced", lambda ref, **k: Lyrics(
        synced_raw="[00:02.00] online", lines=[(2.0, "online")]))
    song = ps.find_song(playing("Song").track)
    assert (song.timeline.lines[0][1], song.offset, song.moods) == ("online", 0.0, None)


def test_the_frame_shows_lyrics_mood_bar_and_facts():
    from rich.console import Console

    song = ps.Song("Band - Song [live]", ps.LyricTimeline([(1.0, "hello there")]), 0.0, MOODS, "E minor")
    out = Console(width=80, record=True, file=open("/dev/null", "w"))
    out.print(ps.frame(song, 75.0, "paused"))
    text = out.export_text()
    assert "Band - Song [live]" in text and "hello there" in text
    assert "paused  ·  frustrated  ·  E minor" in text
    assert ps.mood_bar(song, 75.0).plain.index("●") == 36
    assert {str(s.style) for s in ps.mood_bar(song, 75.0).spans} == {"blue", "red", "bold white"}


def test_without_stored_moods_there_is_no_bar():
    song = ps.Song("Band - Song", ps.LyricTimeline([(1.0, "hello")]))
    assert ps.mood_bar(song, 5.0).plain == ""
    ps.frame(song, 5.0)


def run_loop(monkeypatch, reports):
    """Run the follow loop over these player reports; returns the titles looked up."""
    seen = []
    feed = iter(reports)

    def read():
        try:
            return next(feed)
        except StopIteration:
            raise KeyboardInterrupt

    def find(track, use_cache):
        seen.append(track.title)
        return ps.Song(track.title, ps.LyricTimeline([]))

    monkeypatch.setattr(ps, "read_player", read)
    monkeypatch.setattr(ps, "find_song", find)
    monkeypatch.setattr(ps.time, "sleep", lambda s: None)
    ps.play_synced_to_player()
    return seen


def test_follows_song_after_song_and_looks_each_up_once(monkeypatch):
    a, b = playing("A"), playing("B")
    assert run_loop(monkeypatch, [a, a, a, None, a, b, b, b]) == ["A", "B"]


def test_a_half_updated_song_is_ignored(monkeypatch):
    mixed = playing("B", artist="Old Band")
    assert run_loop(monkeypatch, [playing("A"), playing("A"), mixed, playing("B"), playing("B")]) == ["A", "B"]


def test_lyrics_end_when_the_song_changes(monkeypatch):
    reports = iter([playing("A"), playing("A"), None, playing("B")])
    monkeypatch.setattr(ps, "read_player", lambda: next(reports))
    monkeypatch.setattr(ps, "POLL_S", 0.0)
    monkeypatch.setattr(ps, "FRAME_S", 0.0)
    monkeypatch.setattr(ps, "Live", mock.MagicMock())
    drawn = []
    monkeypatch.setattr(ps, "frame", lambda song, at, note="": drawn.append((at, note)))
    ps._show(mock.Mock(), ps.Song("A", ps.LyricTimeline([(1.0, "x")])), playing("A").key, -0.5)
    assert drawn[0][0] == pytest.approx(9.5, abs=0.2)
    assert [extra for _, extra in drawn] == ["", "", "paused"]


@pytest.mark.parametrize("flag", ["--player-sync", "--player-follow"])
def test_both_flags_start_it(monkeypatch, flag):
    start = mock.Mock()
    monkeypatch.setattr(ps, "play_synced_to_player", start)
    assert cli.karaoke_main([flag, "--offset", "0.5"]) == 0
    start.assert_called_once_with(use_cache=True, offset=0.5)
