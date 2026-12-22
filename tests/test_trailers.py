"""Trailers: the right one is found, only Plex's own addresses are opened, and ffmpeg never stays behind."""
import asyncio
import gc
import subprocess
import time

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.main import app
from app.routers import auth, trailers

AT = "/api/playback/remote/trailer"
FILM = {"imdb_id": "tt0000001", "title": "Zz Kestrel: Part Two", "year": 2024}
GOOD = "https://video.internetvideoarchive.net/video.mp4?x="


@pytest.fixture
def client():
    trailers._known.clear()
    app.dependency_overrides[auth.get_current_user_id] = lambda: 1
    yield TestClient(app)
    app.dependency_overrides.pop(auth.get_current_user_id, None)


def hit(key, title, year, kind="movie"):
    return {"Metadata": {"ratingKey": key, "title": title, "year": year, "type": kind}}


def media(url, lines="720"):
    return {"url": url, "videoResolution": lines, "container": "mp4"}


@pytest.fixture
def plex(monkeypatch):
    """What Plex answers, by path; asked holds the paths."""
    answers = {
        "/library/search": {"SearchResults": [{"SearchResult": [
            hit("aaaaaaaaaaaa", "Zz Kestrel: Part Three", 2024), hit("bbbbbbbbbbbb", "Zz Kestrel: Part Two", 1998),
            hit("cccccccccccc", "Zz Kestrel - Part Two", 2024), hit("dddddddddddd", "Zz Kestrel: Part Two", 2025)]}]},
        "/library/metadata/cccccccccccc": {"Metadata": [{"Guid": [{"id": "imdb://tt9999999"}]}]},
        "/library/metadata/dddddddddddd": {"Metadata": [{"Guid": [{"id": "tmdb://5"}, {"id": "imdb://tt0000001"}]}]},
        "/library/metadata/dddddddddddd/extras": {"Metadata": [
            {"subtype": "sceneOrSample", "duration": 90000, "Media": [media(GOOD + "scene")]},
            {"subtype": "trailer", "duration": 30000, "Media": [media(GOOD + "teaser")]},
            {"subtype": "trailer", "duration": 144000, "Media": [media(GOOD + "hd", "1080"), media(GOOD + "right"), media(GOOD + "small", "sd")]},
            {"subtype": "trailer", "duration": 150000, "Media": [media("http://192.168.0.1/video.mp4")]}]},
    }
    asked = []

    def ask(url, params=None):
        path = url.split(".plex.tv", 1)[1]
        asked.append(path)
        if isinstance(answers[path], Exception):
            raise answers[path]
        return answers[path]

    monkeypatch.setattr(trailers, "_ask", ask)
    return answers, asked


def test_finds_the_trailer_of_that_title_and_not_of_a_namesake(client, plex):
    assert client.get(AT, params=FILM).json() == {"found": True, "duration": 144.0}
    assert trailers.find("movie", "tt0000001", "x", None)["url"] == GOOD + "right"  # kept from the first look
    assert len(plex[1]) == 4


def test_none_is_not_an_error_and_an_outage_is(client, plex):
    answers, _ = plex
    answers["/library/search"] = {"SearchResults": []}
    assert client.get(AT, params=FILM).json()["found"] is False
    assert client.get(AT + "/stream", params=FILM).status_code == 404
    trailers._known.clear()
    answers["/library/search"] = OSError("off")
    assert client.get(AT, params=FILM).status_code == 503


@pytest.mark.parametrize("url", ["http://video.internetvideoarchive.net/a", "https://internetvideoarchive.net.example.com/a", "https://evil.example/a",
                                 "https://user@video.internetvideoarchive.net/a", "https://video.internetvideoarchive.net:8443/a", "file:///etc/passwd", ""])
def test_opens_nothing_but_plex(url):
    assert not trailers._allowed(url)


def test_needs_a_sign_in():
    app.dependency_overrides.pop(auth.get_current_user_id, None)
    assert TestClient(app).get(AT, params=FILM).status_code == 401


def test_streams_and_always_ends_ffmpeg(client, plex, monkeypatch):
    started = []
    real = subprocess.Popen

    def start(command, **options):
        assert command[command.index("-i") + 1] == GOOD + "right" and "720:400" in command[command.index("-vf") + 1]
        started.append(real(["sh", "-c", script], **options))
        return started[-1]

    monkeypatch.setattr(trailers.subprocess, "Popen", start)
    script = "printf RIFFsomething"
    for _ in range(3):  # more often than run at the same time
        answer = client.get(AT + "/stream", params=FILM)
        assert answer.status_code == 200 and answer.content == b"RIFFsomething" and answer.headers["content-type"] == "video/x-msvideo"
    script = "true"
    assert client.get(AT + "/stream", params=FILM).status_code == 503

    script = "while :; do printf xxxxxxxxxxxxxxxx; done"
    pieces = [trailers._Pieces(start(trailers.command(GOOD + "right", 720, 400, 24, 6), stdout=subprocess.PIPE), b"R") for _ in range(2) if trailers._running.acquire(blocking=False)]
    assert client.get(AT + "/stream", params=FILM).status_code == 503  # both places taken
    reading = iter(pieces[0])
    next(reading), next(reading)
    reading.close()     # the panel left
    pieces.pop()        # never read at all
    time.sleep(0.05)
    assert all(process.poll() is not None for process in started)
    assert trailers._running.acquire(blocking=False) and trailers._running.acquire(blocking=False)
    trailers._running.release(), trailers._running.release()


@pytest.mark.parametrize("panel_reads", [True, False])
def test_ends_ffmpeg_at_once_when_the_panel_leaves(plex, monkeypatch, panel_reads):
    started = []
    real = subprocess.Popen
    monkeypatch.setattr(trailers.subprocess, "Popen", lambda command, **options: started.append(
        real(["sh", "-c", "while :; do printf xxxxxxxxxxxxxxxx; done"], **options)) or started[-1])

    async def watch():
        left = asyncio.Event()

        async def receive():
            await left.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.body":
                asyncio.get_running_loop().call_later(0.05, left.set)
                await asyncio.sleep(0 if panel_reads else 60)

        answer = trailers.trailer_stream(imdb_id=FILM["imdb_id"], kind="movie", title=FILM["title"], year=FILM.get("year"), width=720, height=400, fps=24, quality=6, _=1)
        await asyncio.wait_for(answer({"type": "http", "asgi": {"spec_version": "2.3"}}, receive, send), 5)
        return answer  # still held on to, as a server may

    answer = None
    gc.disable()  # it must not depend on this
    try:
        answer = asyncio.run(watch())
        assert started[0].poll() is not None
        assert trailers._running.acquire(blocking=False) and trailers._running.acquire(blocking=False)
        trailers._running.release(), trailers._running.release()
    finally:
        gc.enable()
        del answer


def test_sizes_fit_the_decoder(client, plex):
    for bad in ({"width": 721}, {"height": 401}, {"width": 4000}, {"fps": 60}):
        assert client.get(AT + "/stream", params={**FILM, **bad}).status_code == 422
