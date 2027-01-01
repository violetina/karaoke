"""The backstage whisper-on-vocals option and its status endpoint.

POST /api/backstage/track/{track_id}/whisper gains a `use_vocals` query flag;
GET /api/backstage/track/{track_id}/vocals reports whether a separated stem is
already cached, without separating anything or handing back audio.
"""
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from karaoke import dashboard_api as api


client = TestClient(api.app)


def test_whisper_endpoint_queues_the_default_sync_step():
    with patch("karaoke.localcache.connect") as connect, \
         patch.object(api, "_resolve_artist_title_url",
                      return_value=("Queen", "Flash", "https://youtu.be/x")), \
         patch("karaoke.postprocess_queue.publish_postprocess_task",
               return_value=True) as publish:
        connect.return_value.__enter__.return_value = MagicMock()
        res = client.post("/api/backstage/track/1/whisper")

    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "queued"
    publish.assert_called_once_with(
        "Queen", "Flash", "https://youtu.be/x", full=True, steps=["sync"],
        transcribe_vocals=False,
    )


def test_whisper_endpoint_passes_use_vocals_through(monkeypatch):
    monkeypatch.setattr("karaoke.librarysearch.is_transcribed", lambda source: False)
    with patch("karaoke.localcache.connect") as connect, \
         patch.object(api, "_resolve_artist_title_url",
                      return_value=("Queen", "Flash", "https://youtu.be/x")), \
         patch("karaoke.postprocess_queue.publish_postprocess_task",
               return_value=True) as publish:
        conn = MagicMock()
        conn.execute.return_value.fetchone.return_value = {"source": "lrclib"}
        connect.return_value.__enter__.return_value = conn
        res = client.post("/api/backstage/track/1/whisper?use_vocals=true")

    assert res.status_code == 200
    assert res.json()["status"] == "queued"
    publish.assert_called_once_with(
        "Queen", "Flash", "https://youtu.be/x", full=True, steps=["sync"],
        transcribe_vocals=True,
    )


def test_whisper_endpoint_refuses_vocals_for_a_transcription():
    """No real words to time off a stem -- refused before anything is queued."""
    with patch("karaoke.localcache.connect") as connect, \
         patch.object(api, "_resolve_artist_title_url",
                      return_value=("Some Cover Band", "Live Bootleg", "")), \
         patch("karaoke.postprocess_queue.publish_postprocess_task") as publish:
        conn = MagicMock()
        conn.execute.return_value.fetchone.return_value = {"source": "whisper"}
        connect.return_value.__enter__.return_value = conn
        res = client.post("/api/backstage/track/1/whisper?use_vocals=true")

    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "refused"
    assert "transcription" in data["message"]
    publish.assert_not_called()


def test_whisper_endpoint_reports_track_not_found():
    with patch("karaoke.localcache.connect") as connect, \
         patch.object(api, "_resolve_artist_title_url", return_value=("", "", "")):
        connect.return_value.__enter__.return_value = MagicMock()
        res = client.post("/api/backstage/track/999/whisper")

    assert res.status_code == 200
    assert res.json()["status"] == "error"


def test_vocals_status_reports_absent_when_nothing_is_cached(tmp_path):
    with patch("karaoke.vocal_separation.vocals_cache_path",
              return_value=tmp_path / "1.wav"):
        res = client.get("/api/backstage/track/1/vocals")

    assert res.status_code == 200
    assert res.json() == {"status": "absent", "track_id": 1}


def test_vocals_status_reports_cached_size_without_serving_audio(tmp_path):
    cached = tmp_path / "1.wav"
    cached.write_bytes(b"x" * 1234)
    with patch("karaoke.vocal_separation.vocals_cache_path", return_value=cached):
        res = client.get("/api/backstage/track/1/vocals")

    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "cached"
    assert data["bytes"] == 1234
    assert "modified" in data
    # No audio download endpoint: the response is metadata, not bytes.
    assert "audio" not in data and "content" not in data
