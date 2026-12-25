"""Films on the wall panel: the right copy and place, whole pictures, and nothing left running."""
import asyncio
import shutil
import struct
import subprocess
import time
import urllib.parse

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import database
from app.main import app
from app.routers import auth, playback_remote as remote, watch
from tests.test_playback_remote import ALL, library, sign_in, store  # noqa: F401 - fixtures

FILM = {"kind": "movie", "title": "Zz Kestrel", "year": 2024, "imdb_id": "tt0000001"}
needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="no ffmpeg")


@pytest.fixture
def client(store):  # noqa: F811
    sign_in(1)
    watch._watching.clear()
    yield TestClient(app)
    app.dependency_overrides.pop(auth.get_current_user_id, None)
    end = time.monotonic() + 3  # whatever happened, both places are free again
    while watch._running._value < 2 and time.monotonic() < end:
        time.sleep(0.02)
    assert watch._running._value == 2


def pictures(data):
    """(JPEGs, bytes of sound) in an AVI, read as the panel does."""
    assert data[:4] == b"RIFF"
    at, found, sound = 12, [], 0
    while at + 8 <= len(data):
        name, size = data[at:at + 4], struct.unpack("<I", data[at + 4:at + 8])[0]
        at += 8
        if name in (b"LIST", b"RIFF"):
            at += 4
            continue
        if name[2:] == b"dc":
            found.append(data[at:at + size])
        elif name[2:] == b"wb":
            sound += size
        at += size + (size & 1)
    return found, sound


def make(path, *more, seconds=30, size="1280x536"):
    """Red for ten seconds, then green, then blue."""
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"color=red:s={size}:r=24:d=10[a];color=green:s={size}:r=24:d=10[b];color=blue:s={size}:r=24:d={seconds - 20}[c];[a][b][c]concat=n=3",
                    "-f", "lavfi", "-i", f"sine=440:d={seconds}", *more, "-c:v", "libx264", "-preset", "ultrafast", "-g", "48", "-c:a", "aac", str(path)], check=True)
    return str(path)


def colours(jpegs, tmp_path):
    """What each picture shows in the middle, and in the bar at the top."""
    raw = subprocess.run(["ffmpeg", "-v", "error", "-f", "mjpeg", "-i", "pipe:0", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"], input=b"".join(jpegs), capture_output=True, check=True).stdout
    one = 720 * 400 * 3
    assert len(raw) == one * len(jpegs)
    name = lambda p: "black" if max(p) < 40 else "red green blue".split()[max(range(3), key=lambda i: p[i])]  # noqa: E731
    middle = (200 * 720 + 360) * 3
    return [name(raw[i * one + middle:i * one + middle + 3]) for i in range(len(jpegs))], name(raw[360 * 3:360 * 3 + 3])


# ------------------------------------------------------------------ Nomad's own files

@pytest.fixture
def own(tmp_path, library, monkeypatch):  # noqa: F811
    words = tmp_path / "words.srt"
    words.write_text("1\n00:00:12,000 --> 00:00:14,000\nHELLO THERE\n")
    file = make(tmp_path / "it's [a], film.mkv", "-i", str(words), "-map", "0:v", "-map", "1:a", "-map", "1:a", "-map", "2:s",
                "-metadata:s:a:0", "language=eng", "-metadata:s:a:1", "language=fra", "-metadata:s:s:0", "language=eng")
    path = "/data/movies/Zz Kestrel (2024)/film.mkv"
    library("movies", path, title="Zz Kestrel", imdb="tt0000001", year=2024)
    monkeypatch.setattr(watch, "file_of", lambda p: file if p == path else pytest.fail(p))
    return path


@needs_ffmpeg
def test_a_film_from_nomad(client, own, tmp_path):
    database.update_progress(1, own, 900, 7200)
    assert client.post(ALL + "/watch", json=FILM).json()["position"] == 0  # past the end of this one
    begun = client.post(ALL + "/watch", json={**FILM, "position": 8}).json()
    assert begun["title"] == "Zz Kestrel" and begun["duration"] == pytest.approx(30, abs=0.2) and begun["position"] == 8
    assert [t["name"] for t in begun["audio"]] == ["English · mono", "French · mono"] and [t["on"] for t in begun["audio"]] == [True, False]
    assert begun["subtitles"] == [{"id": "s0", "name": "English", "on": False}]

    at = f"{ALL}/watch/{begun['id']}"
    data = client.get(at + "/stream", params={"position": 8}).content
    jpegs, sound = pictures(data)
    seen, bar = colours(jpegs, tmp_path)
    assert len(jpegs) == pytest.approx(22 * 24, abs=3) and sound == pytest.approx(22 * 24000 * 2, rel=0.02)
    assert seen.index("green") == pytest.approx(48, abs=2) and seen.index("blue") == pytest.approx(288, abs=2)
    assert bar == "black"  # the whole wide picture, not cut off at the sides

    def white(params):
        frames, _ = pictures(client.get(at + "/stream", params=params).content)
        raw = subprocess.run(["ffmpeg", "-v", "error", "-f", "mjpeg", "-i", "pipe:0", "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1"], input=b"".join(frames), capture_output=True).stdout
        return [i for i in range(len(frames)) if max(raw[i * 288000:(i + 1) * 288000]) > 220]
    shown = white({"position": 11, "subtitles": "s0", "audio": "a1"})
    assert shown and shown[0] == pytest.approx(24, abs=2) and shown[-1] == pytest.approx(71, abs=2)  # on time, though the stream began at 11 s
    assert white({"position": 11, "subtitles": "off"}) == []

    assert client.post(at + "/progress", json={"position": 12.5, "state": "stopped"}).json() == {"saved": True}
    assert database.get_all_progress(1)[own]["current_time"] == 12.5


@needs_ffmpeg
def test_other_shapes_fill_the_panel(tmp_path):
    for size, bar in (("1280x720", "red"), ("1440x1080", "red"), ("640x640", "red")):
        file = make(tmp_path / "x.mkv", size=size, seconds=21)
        data = subprocess.run(watch.command(["-t", "1", "-i", file], 720, 400, 6), capture_output=True, check=True).stdout
        assert colours(pictures(data)[0], tmp_path)[1] == bar


def test_refuses(client, own, store):  # noqa: F811
    assert client.post(ALL + "/watch", json={**FILM, "title": "Nothing", "imdb_id": "tt9999999"}).headers["x-nomad-reason"] == "not_found"
    assert client.post(ALL + "/watch", json={"kind": "series", "title": "x"}).status_code == 400
    assert client.post(ALL + "/watch", json={}).status_code == 400
    begun = client.post(ALL + "/watch", json=FILM).json()
    at = f"{ALL}/watch/{begun['id']}"
    for bad, code in (({"audio": "a7"}, 400), ({"subtitles": "s9"}, 400), ({"audio": "0:a"}, 422), ({"width": 721}, 422), ({"position": -1}, 422)):
        assert client.get(at + "/stream", params=bad).status_code == code
    sign_in(2)  # somebody else's film
    assert client.get(at + "/stream").headers["x-nomad-reason"] == "gone"
    app.dependency_overrides.pop(auth.get_current_user_id)
    assert client.post(ALL + "/watch", json=FILM).status_code == 401


def test_goes_on_from_a_tv(client, own, store):  # noqa: F811
    assert client.post(ALL + "/watch", json={"device_id": "tv"}).headers["x-nomad-reason"] == "gone"
    store.set_now_playing(user_id=1, device_id="tv", now={"title": "Zz Kestrel", "path": own, "position": 17.0, "duration": 30.0, "paused": True})
    begun = client.post(ALL + "/watch", json={"device_id": "tv", "user_id": 1}).json()
    assert begun["position"] == pytest.approx(17, abs=1) and begun["imdb_id"] == "tt0000001"


def test_ends_ffmpeg_at_once_when_the_panel_leaves(client, own, monkeypatch):
    begun, started, real = client.post(ALL + "/watch", json=FILM).json(), [], subprocess.Popen
    monkeypatch.setattr(watch.subprocess, "Popen", lambda command, **options: started.append(real(["sh", "-c", "while :; do printf xxxxxxxxxxxxxxxx; done"], **options)) or started[-1])
    monkeypatch.setattr(watch, "_is_hdr", lambda file: False)

    async def look():
        left = asyncio.Event()

        async def receive():
            await left.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.body":
                asyncio.get_running_loop().call_later(0.05, left.set)

        answer = watch.watch_stream(begun["id"], position=0, audio=None, subtitles=None, width=720, height=400, quality=6, user_id=1)
        await asyncio.wait_for(answer({"type": "http", "asgi": {"spec_version": "2.3"}}, receive, send), 5)
    asyncio.run(look())
    assert started[0].poll() is not None


# ------------------------------------------------------------------ from Plex

class Answer:
    def __init__(self, data):
        self.data = data

    def read(self, size=-1):
        return self.data if size < 0 else self.data[:size]

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass


@pytest.fixture
def server(tmp_path, monkeypatch):
    """A Plex with one film, whose conversion comes in two-second pieces."""
    if not shutil.which("ffmpeg"):
        pytest.skip("no ffmpeg")
    make(tmp_path / "all.mp4", size="1280x720")
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(tmp_path / "all.mp4"), "-c", "copy", "-f", "segment", "-segment_time", "2", "-segment_format", "mpegts",
                    "-initial_offset", "10", str(tmp_path / "%05d.ts")], check=True)
    count = len(list(tmp_path.glob("*.ts")))
    asked = []
    part = lambda i: [{"id": i, "key": f"/library/parts/{i}/1/file.mkv", "Stream": [  # noqa: E731
        {"id": 5, "streamType": 1}, {"id": 6, "streamType": 2, "extendedDisplayTitle": "English (EAC3 5.1)", "selected": True}, {"id": 7, "streamType": 2, "displayTitle": "French"},
        {"id": 8, "streamType": 3, "displayTitle": "English (SRT)"}]}]
    entry = {"ratingKey": "40", "type": "movie", "title": "Zz Kestrel", "year": 2024, "duration": 30000, "viewOffset": 12000, "Guid": [{"id": "imdb://tt0000001"}],
             "Media": [{"width": 3840, "bitrate": 60000, "Part": part(1)}, {"width": 1920, "bitrate": 9000, "Part": part(2)}, {"width": 720, "bitrate": 900, "Part": part(3)}]}

    def catalog(path, params=None):
        return {"Directory": [{"key": "1", "type": "movie"}]} if path == "/library/sections" else {"Metadata": [entry]}

    def upstream(path, params=None, range_header=None, method="GET", accept="", client_id=""):
        asked.append((method, path, dict(params or {})))
        if path.endswith("start.m3u8"):
            server.sid = params["session"]
            return Answer(f"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=4000000\nsession/{server.sid}/base/index.m3u8?X-Plex-Token=secret\n".encode())
        if path.endswith("index.m3u8"):
            lines = "".join(f"#EXTINF:2.000000, nodesc\n{server.prefix}{i:05d}.ts\n" for i in range(count))
            return Answer(("#EXTM3U\n" + lines + "#EXT-X-ENDLIST\n").encode())
        if path.endswith(".ts"):
            return Answer((tmp_path / path.rsplit("/", 1)[-1]).read_bytes())
        return Answer(b"")

    server.prefix = ""
    monkeypatch.setattr(watch.plex, "config", lambda: ("http://plex:32400", "secret"))
    monkeypatch.setattr(watch.plex, "catalog", catalog)
    monkeypatch.setattr(watch.plex, "upstream", upstream)
    server.asked = asked
    return server


def test_a_film_from_plex(client, server, tmp_path):
    begun = client.post(ALL + "/watch", json=FILM).json()
    assert begun["position"] == 12 and begun["duration"] == 30 and [t["id"] for t in begun["audio"]] == ["a6", "a7"] and begun["audio"][0]["name"] == "English (EAC3 5.1)"
    at = f"{ALL}/watch/{begun['id']}"
    jpegs, sound = pictures(client.get(at + "/stream", params={"position": 17}).content)
    seen, bar = colours(jpegs, tmp_path)
    assert bar != "black" and seen[0] == "green" and seen.index("blue") == pytest.approx(72, abs=3)
    assert len(jpegs) == pytest.approx(13 * 24, abs=4) and sound == pytest.approx(13 * 48000, rel=0.03)
    start = next(p for _, path, p in server.asked if path.endswith("start.m3u8"))
    assert start["mediaIndex"] == 1 and start["subtitles"] == "none"  # the 1080 copy: less work than 4K, better than the small one
    assert not any(path.endswith("00000.ts") for _, path, _ in server.asked)  # not from the start
    assert not any("X-Plex-Token" in p for _, _, p in server.asked) and not any(m == "PUT" for m, _, _ in server.asked)

    client.get(at + "/stream", params={"position": 28, "subtitles": "s8", "audio": "a7"})
    assert ("PUT", "/library/parts/2", {"audioStreamID": "7", "subtitleStreamID": "8", "allParts": 1}) in server.asked
    assert [p for _, path, p in server.asked if path.endswith("start.m3u8")][-1]["subtitles"] == "burn"
    client.post(at + "/progress", json={"position": 21, "state": "paused"})
    told = [p for _, path, p in server.asked if path == "/:/timeline"][-1]
    assert (told["time"], told["duration"], told["state"], told["ratingKey"]) == (21000, 30000, "paused", 40)
    time.sleep(0.2)
    assert sum(path.endswith("/stop") for _, path, _ in server.asked) == 2


def refusing(server, monkeypatch, code=400, decides=True, hears=True, segments=0):
    """Plex as its log shows it: whoever plays keeps the place until "stopped" is reported (ending the conversion does not free it), and
    without a decision nobody else may start."""
    plain, live, taken, decided = watch.plex.upstream, set(), set(), set()
    left = [segments]

    def upstream(path, params=None, **more):
        if path.endswith("/decision"):
            server.asked.append(("GET", path, dict(params)))
            if not decides:
                raise HTTPException(502, "Plex upstream returned HTTP 404")
            decided.add(params["session"])
            return Answer(b"{}")
        if path.endswith("start.m3u8") and params["session"] not in live:
            if taken and params["session"] not in decided:
                server.refused += 1
                raise HTTPException(502, f"Plex upstream returned HTTP {code}")
            live.add(params["session"])
            taken.add(params["session"])
        if path.endswith("/stop"):
            time.sleep(0.2)
            live.discard(params["session"])
        if path == "/:/timeline" and params["state"] == "stopped" and hears:
            taken.clear()
        if path.endswith(".ts") and left[0]:
            left[0] -= 1
            raise HTTPException(502, "Plex upstream returned HTTP 404")
        return plain(path, params, **more)
    server.refused = 0
    monkeypatch.setattr(watch.plex, "upstream", upstream)
    return live, taken


@pytest.mark.parametrize("decides, hears", [(True, True), (True, False), (False, True)])
def test_jumps(client, server, monkeypatch, tmp_path, decides, hears):
    live, _ = refusing(server, monkeypatch, decides=decides, hears=hears, segments=2)
    begun = client.post(ALL + "/watch", json=FILM).json()
    at = f"{ALL}/watch/{begun['id']}"
    # The first stream is still open, as when the panel's goodbye has not arrived yet.
    first = watch.watch_stream(begun["id"], position=0, audio=None, subtitles=None, width=720, height=400, quality=7, user_id=1)
    assert len(live) == 1
    client.post(at + "/progress", json={"position": 4, "state": "playing"})
    for place, colour in ((21, "blue"), (1, "red"), (21, "blue")):
        answer = client.get(at + "/stream", params={"position": place})
        assert answer.status_code == 200 and server.refused == 0
        assert colours(pictures(answer.content)[0], tmp_path)[0][0] == colour
    told = [p for _, path, p in server.asked if path == "/:/timeline" and p["state"] == "stopped"]
    assert [p["time"] for p in told] == [4000, 21000, 1000]  # where it was, not where it goes
    assert first._film._process.returncode is not None  # and the old one is gone
    until = time.monotonic() + 3
    while live and time.monotonic() < until:
        time.sleep(0.02)
    assert not live


def test_a_place_left_taken(client, server, monkeypatch):
    """As after a panel that lost its power: the first try is refused, then Plex is told."""
    _, taken = refusing(server, monkeypatch, decides=False)
    taken.add("before the power cut")
    begun = client.post(ALL + "/watch", json=FILM).json()
    assert client.get(f"{ALL}/watch/{begun['id']}/stream").status_code == 200 and server.refused == 1


def test_plex_that_does_not_come_round(client, server, monkeypatch):
    monkeypatch.setattr(watch, "PATIENCE", 1)
    begun = client.post(ALL + "/watch", json=FILM).json()
    at = f"{ALL}/watch/{begun['id']}/stream"
    refusing(server, monkeypatch, decides=False, hears=False)[1].add("somebody else")
    assert client.get(at).status_code == 502 and server.refused > 1
    refusing(server, monkeypatch, code=401, decides=False, hears=False)[1].add("somebody else")
    assert client.get(at).status_code == 502 and server.refused == 1  # asking again would not help


@pytest.mark.parametrize("prefix", ["http://evil.example/", "/library/parts/1/1/file.mkv?x=", "../../../../../x/"])
def test_opens_only_its_own_conversion(client, server, prefix):
    begun = client.post(ALL + "/watch", json=FILM).json()
    server.prefix = prefix
    assert client.get(f"{ALL}/watch/{begun['id']}/stream").status_code == 502


def test_plex_is_for_admins(client, server):
    sign_in(2)
    assert client.post(ALL + "/watch", json=FILM).headers["x-nomad-reason"] == "not_found"
