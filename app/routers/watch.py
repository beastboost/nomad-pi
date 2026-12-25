"""Whole films and episodes on a wall panel, the way trailers.py sends trailers.

The panel's chip decodes JPEG and nothing else. A film from Plex is first made small by Plex itself (its
own HLS conversion, the one Nomad's web player uses), so that this small computer only has to turn 720
lines of plain H.264 into pictures; one of Nomad's own files is read by ffmpeg directly.

Seeking, another sound track and going on after a long pause are all the same thing: a new stream from
another position.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import shutil
import subprocess
import threading
import time
import urllib.parse
from typing import Any, Dict, Iterator, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app import database
from app.routers import plex_provider as plex
from app.routers import playback_remote as remote
from app.routers.auth import get_current_user_id
from app.routers.playback_tracks import _resolve as file_of
from app.services.playback.probe import ProbeError
from app.services.playback.tracks import probe_tracks

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/playback/remote", tags=["watch"])

SOUND = 24000
TRACKS = 24                 # as many as the panel shows
KEEP = 8 * 3600             # a film that was paused at dinner can go on
PATIENCE = 20               # seconds for Plex to come round, when it refuses at first
LANGUAGES = {"eng": "English", "en": "English", "fra": "French", "fre": "French", "deu": "German", "ger": "German", "spa": "Spanish", "ita": "Italian",
             "jpn": "Japanese", "kor": "Korean", "por": "Portuguese", "dut": "Dutch", "nld": "Dutch", "pol": "Polish", "rus": "Russian", "chi": "Chinese",
             "zho": "Chinese", "swe": "Swedish", "dan": "Danish", "nor": "Norwegian", "fin": "Finnish", "ara": "Arabic", "hin": "Hindi", "tur": "Turkish"}

_watching: Dict[str, Dict[str, Any]] = {}
_lock = threading.Lock()
_running = threading.BoundedSemaphore(2)


class WatchRequest(BaseModel):
    """A title by name, or what a device is playing now (device_id)."""
    device_id: Optional[str] = Field(default=None, min_length=1, max_length=200)
    user_id: Optional[int] = None
    kind: Literal["movie", "series"] = "movie"
    title: Optional[str] = Field(default=None, min_length=1, max_length=300)
    year: Optional[int] = Field(default=None, ge=1870, le=2200)
    imdb_id: Optional[str] = Field(default=None, pattern=r"^tt\d{5,12}$")
    season: Optional[int] = Field(default=None, ge=0, le=200)
    episode: Optional[int] = Field(default=None, ge=0, le=5000)
    position: Optional[float] = Field(default=None, ge=0, le=360000)  # else where this account left off


class WatchProgress(BaseModel):
    position: float = Field(ge=0, le=360000)
    state: Literal["playing", "paused", "stopped"] = "playing"


# ------------------------------------------------------------------ what to play

def _name(language: Optional[str], title: Optional[str], extra: str = "") -> str:
    language = LANGUAGES.get((language or "").lower(), "" if (language or "und") == "und" else language)
    parts = [language, title if title and title != language else "", extra]
    return " · ".join(p for p in parts if p)[:60] or "Unknown"


def _local(path: str) -> Dict[str, Any]:
    try:
        found = probe_tracks(file_of(path))
        length = _duration(file_of(path))
    except ProbeError:
        raise HTTPException(503, "Nomad cannot read that file") from None
    chosen = next((t["ordinal"] for t in found["audio"] if t["default"]), 0)
    channels = {1: "mono", 2: "stereo", 6: "5.1", 8: "7.1"}
    return {
        "path": path, "duration": length,
        "audio": [{"id": f"a{t['ordinal']}", "name": _name(t["language"], t["title"], channels.get(t["channels"], "")), "on": t["ordinal"] == chosen}
                  for t in found["audio"][:TRACKS]],
        "subtitles": [{"id": f"s{t['ordinal']}", "name": _name(t["language"], t["title"]), "on": False} for t in found["subtitles"][:TRACKS]],
        "text": {f"s{t['ordinal']}": t["text_supported"] for t in found["subtitles"]},
    }


def _duration(file: str) -> float:
    try:
        done = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", file], capture_output=True, text=True, timeout=30, check=False)
        return max(0.0, float(json.loads(done.stdout)["format"]["duration"]))
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
        return 0.0


def _smallest_good(media: List[Dict[str, Any]]) -> int:
    """The copy that is the least work and still has more lines than the panel. Without Plex Pass a processor does it all."""
    usable = [i for i, m in enumerate(media) if len(m.get("Part") or []) == 1]
    if not usable:
        raise HTTPException(409, "Plex has no copy of it that can be played here")
    return min(usable, key=lambda i: (int(media[i].get("width") or 0) < 1200, int(media[i].get("width") or 0), int(media[i].get("bitrate") or 0)))


def _from_plex(path: str) -> Dict[str, Any]:
    key = int(path.removeprefix("plex:"))
    entry = (plex.catalog(f"/library/metadata/{key}").get("Metadata") or [{}])[0]
    if entry.get("type") not in ("movie", "episode") or not entry.get("Media"):
        raise HTTPException(409, "Plex does not have it any more")
    version = _smallest_good(entry["Media"])
    part = entry["Media"][version]["Part"][0]
    streams = [s for s in part.get("Stream") or [] if str(s.get("id", "")).isdigit()]

    def listed(kind: int, letter: str) -> List[Dict[str, Any]]:
        return [{"id": f"{letter}{s['id']}", "name": str(s.get("extendedDisplayTitle") or s.get("displayTitle") or s.get("language") or "Unknown")[:60],
                 "on": bool(s.get("selected"))} for s in streams if s.get("streamType") == kind][:TRACKS]
    return {
        "path": path, "key": key, "version": version, "part": int(part["id"]), "duration": float(entry.get("duration") or 0) / 1000,
        "resume": float(entry.get("viewOffset") or 0) / 1000, "audio": listed(2, "a"), "subtitles": listed(3, "s"),
    }


@router.post("/watch", status_code=201)
def watch(request: WatchRequest, user_id: int = Depends(get_current_user_id)):
    """Finds the title and says what there is to choose from. The pictures are at /watch/{id}/stream."""
    admin = remote._is_admin(user_id)
    position = request.position
    if request.device_id:
        now = remote._playing_on(remote._target(user_id, request.device_id, request.user_id))
        path = now["path"]
        position = float(now.get("position") or 0) if position is None else position
    else:
        if not request.title:
            raise HTTPException(400, "Say which title")
        if request.kind == "series" and (request.season is None or request.episode is None):
            raise HTTPException(400, "Say which episode")
        asked = remote.PlayRequest(**request.model_dump(include={"kind", "title", "year", "imdb_id", "season", "episode"}))
        found = remote.find_local(asked) or (remote.find_plex(asked) if admin else None)
        if not found:
            raise remote._refuse("not_found", f"{request.title} is not on Nomad")
        path = found["path"]
    from_plex = bool(re.fullmatch(r"plex:\d{1,12}", path))
    if from_plex and not admin:  # Nomad lets only admins at the Plex library
        raise remote._refuse("not_found", "This account cannot play from Plex")

    film = _from_plex(path) if from_plex else _local(path)
    facts = remote._describe_plex(film["key"]) if from_plex else remote._describe_local(path)
    if position is None:
        position = film.get("resume") if from_plex else remote._progress(user_id, path)
    position = float(position or 0)
    if film["duration"] and position > film["duration"] * 0.95:
        position = 0.0
    film.update(user_id=user_id, seen=time.monotonic(), client=secrets.token_hex(16))
    sid = secrets.token_hex(16)
    with _lock:
        for old in [k for k, v in _watching.items() if time.monotonic() - v["seen"] > KEEP]:
            del _watching[old]
        while len(_watching) >= 20:
            del _watching[min(_watching, key=lambda k: _watching[k]["seen"])]
        _watching[sid] = film
    answer = {
        "id": sid, "title": facts.get("title") or request.title or "", "episode_title": facts.get("episode_title"), "imdb_id": facts.get("imdb_id") or request.imdb_id,
        "duration": film["duration"], "position": position, "audio": film["audio"], "subtitles": film["subtitles"],
        **{way: {k: facts[way][k] for k in ("season", "episode")} for way in ("next", "previous") if facts.get(way)},
    }
    return {key: value for key, value in answer.items() if value is not None}


def _mine(sid: str, user_id: int) -> Dict[str, Any]:
    with _lock:
        film = _watching.get(sid)
        if not film or film["user_id"] != user_id:
            raise HTTPException(409, "Start it again", headers={"X-Nomad-Reason": "gone"})
        film["seen"] = time.monotonic()
        return film


@router.post("/watch/{sid}/progress")
def watch_progress(sid: str, body: WatchProgress, user_id: int = Depends(get_current_user_id)):
    """Where the panel is, so that any other device goes on from there."""
    film = _mine(sid, user_id)
    position = min(body.position, film["duration"]) if film["duration"] else body.position
    if "key" not in film:
        database.update_progress(user_id, film["path"], position, film["duration"])
    else:
        _tell_plex(film, position, body.state)
        film["at"] = position
    return {"saved": True}


def _tell_plex(film: Dict[str, Any], position: float, state: str) -> None:
    if film["duration"]:
        with plex.upstream("/:/timeline", {
            "ratingKey": film["key"], "key": f"/library/metadata/{film['key']}", "identifier": "com.plexapp.plugins.library",
            "time": int(position * 1000), "duration": int(film["duration"] * 1000), "state": state,
        }, client_id=film["client"]) as answer:
            answer.read(8192)


def _let_go(film: Dict[str, Any], position: float) -> None:
    """Ending a conversion is not enough: Plex keeps its place taken until it hears that the playing stopped."""
    try:
        _tell_plex(film, min(film.get("at", position), film["duration"]), "stopped")
    except (HTTPException, OSError) as error:
        logger.info("Plex did not hear of the end: %s", error)


# ------------------------------------------------------------------ pictures and sound

def command(source: List[str], width: int, height: int, quality: int, *, late: float = 0, audio: str = "0:a:0?", overlay: str = "", burn: str = "", hdr: bool = False) -> list:
    """The whole picture, with black where it does not fill the panel. Shapes near 16:9 lose a line or two instead."""
    wide = "gte(dar,1.7)"
    shape = (f"scale=w='if({wide},{width},2*trunc({height}*dar/2))':h='if({wide},2*trunc({width}/dar/2),{height})':flags=bicubic,setsar=1,"
             f"crop='min(iw,{width})':'min(ih,{height})',pad={width}:{height}:(ow-iw)/2:(oh-ih)/2")
    tone = "zscale=t=linear:npl=203,format=gbrpf32le,zscale=p=bt709,tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv," if hdr else ""
    finish = "scale=out_range=pc,format=yuvj420p"
    if overlay:  # subtitles that are pictures are drawn on the film as it is
        graph = f"[0:v:0][{overlay}]overlay=eof_action=pass,fps=24:start_time=0,{shape},{tone}{finish}[v]"
        video = ["-filter_complex", graph, "-map", "[v]"]
    else:
        video = ["-map", "0:v:0", "-vf", f"fps=24:start_time=0,{shape},{tone}{burn}{finish}"]
    return [
        shutil.which("ffmpeg") or "ffmpeg", "-hide_banner", "-loglevel", "error", *source, *(["-ss", f"{late:.3f}"] if late > 0.05 else []),
        *video, "-map", audio, "-c:v", "mjpeg", "-q:v", str(quality), "-huffman", "default",
        # Voices have to come through one small loudspeaker: quiet parts louder, loud ones not.
        "-af", "aresample=async=1:first_pts=0,acompressor=threshold=0.08:ratio=4:attack=5:release=250:makeup=2.5,alimiter=limit=0.95",
        "-c:a", "pcm_s16le", "-ac", "1", "-ar", str(SOUND), "-f", "avi", "-flush_packets", "1", "pipe:1",
    ]


def _is_hdr(file: str) -> bool:
    try:
        done = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=color_transfer", "-of", "csv=p=0", file],
                              capture_output=True, text=True, timeout=30, check=False)
        return done.stdout.strip().strip(",") in ("smpte2084", "arib-std-b67")
    except (OSError, subprocess.TimeoutExpired):
        return False


def _command_for_file(film: Dict[str, Any], position: float, width: int, height: int, quality: int, audio: str, subtitles: str) -> list:
    file = file_of(film["path"])
    overlay = burn = ""
    source = ["-nostdin", "-ss", f"{position:.3f}", "-i", file]
    if subtitles != "off":
        if film["text"][subtitles]:
            # The text is timed from the start of the film, the pictures from where this stream starts.
            quoted = re.sub(r"([\\':,;\[\]])", r"\\\1", file)
            quoted = re.sub(r"([\\'\[\],;])", r"\\\1", quoted)
            burn = f"setpts=PTS+{position:.3f}/TB,subtitles=filename={quoted}:si={subtitles[1:]}:force_style=FontSize=26,setpts=PTS-{position:.3f}/TB,"
        else:
            overlay = f"0:s:{subtitles[1:]}"
    return command(source, width, height, quality, audio=f"0:a:{audio[1:]}?", overlay=overlay, burn=burn, hdr=_is_hdr(file))


class _PlexFilm:
    """Plex's own small version, segment after segment. Only addresses of this very conversion are ever opened."""

    def __init__(self, film: Dict[str, Any], position: float, subtitles: bool):
        self.sid = secrets.token_hex(16)
        self._at = plex.PREFIX + "session/" + self.sid + "/"
        self._start = plex.PREFIX + "start.m3u8", {
            "path": f"/library/metadata/{film['key']}", "mediaIndex": film["version"], "partIndex": 0, "protocol": "hls",
            "session": self.sid, "X-Plex-Session-Identifier": self.sid, "X-Plex-Client-Profile-Name": "Generic", "X-Plex-Platform": "Generic",
            "X-Plex-Client-Profile-Extra": "add-transcode-target(type=videoProfile&context=streaming&protocol=hls&container=mpegts&videoCodec=h264&audioCodec=aac)",
            "directPlay": 0, "directStream": 0, "directStreamAudio": 0, "hasMDE": 1, "location": "lan", "offset": 0, "fastSeek": 1, "videoQuality": 100,
            "videoResolution": "1280x720", "maxVideoBitrate": 4000, "autoAdjustQuality": 0, "audioBoost": 100,
            **({"subtitles": "burn", "subtitleSize": 150} if subtitles else {"subtitles": "none", "subtitleStreamID": 0}),
        }
        self._list, self._closed = self._start, False
        try:
            self._decide()
            self._begin(position)
        except BaseException:
            self.close()  # Plex may have begun already
            raise

    def _decide(self) -> None:
        """Without a decision Plex starts only when nothing else is playing, else it answers 400 ("session lacking decision")."""
        try:
            with plex.upstream(plex.PREFIX + "decision", self._start[1], client_id=self.sid) as answer:
                answer.read(1024 * 1024)
        except (HTTPException, OSError) as error:
            logger.info("Plex gave no decision: %s", error)  # the start itself tells whether that matters

    def _begin(self, position: float) -> None:
        text = self._playlist()
        if "#EXT-X-STREAM-INF" in text:
            self._list = self._address(next(line for line in text.splitlines() if line and not line.startswith("#")))
            text = self._playlist()
        self._segments = self._read(text)
        for _ in range(20):  # Plex may still be thinking
            if self._segments:
                break
            time.sleep(1)
            self._segments = self._read(self._playlist())
        if not self._segments:
            raise HTTPException(503, "Plex could not convert it")
        self.first, begins = 0, 0.0
        for i, (length, _) in enumerate(self._segments):
            if begins + length > position:
                self.first = i
                break
            begins += length
        else:
            self.first, begins = len(self._segments) - 1, begins - self._segments[-1][0]
        self.late = max(0.0, position - begins)

    def _address(self, line: str) -> tuple:
        base, _ = plex.config()
        path, params = self._list
        parts = urllib.parse.urlsplit(urllib.parse.urljoin(base + path, line.strip()))
        if parts.scheme + "://" + parts.netloc != base or not parts.path.startswith(self._at) or ".." in urllib.parse.unquote(parts.path).split("/"):
            raise HTTPException(502, "Unexpected address from Plex")
        return parts.path, {k: v for k, v in urllib.parse.parse_qsl(parts.query) if k.lower() != "x-plex-token"}

    def _get(self, address: tuple, limit: int) -> bytes:
        with plex.upstream(*address, accept="*/*", client_id=self.sid) as answer:
            data = answer.read(limit + 1)
        if len(data) > limit:
            raise HTTPException(502, "Too much from Plex")
        return data

    def _playlist(self) -> str:
        text = self._get(self._list, 4 * 1024 * 1024).decode("utf-8-sig", "replace")
        if not text.lstrip().startswith("#EXTM3U"):
            raise HTTPException(502, "Plex did not return a playlist")
        self._complete = "#EXT-X-ENDLIST" in text
        return text

    def _read(self, text: str) -> list:
        found, length = [], 0.0
        for line in text.splitlines():
            if line.startswith("#EXTINF:"):
                length = float(re.match(r"[\d.]+", line[8:]).group())
            elif line and not line.startswith("#"):
                found.append((length, self._address(line)))
        return found

    def pieces(self) -> Iterator[bytes]:
        i, waited = self.first, 0
        while not self._closed:
            if i < len(self._segments):
                try:
                    piece = self._get(self._segments[i][1], 32 * 1024 * 1024)
                except HTTPException as error:  # far from the last one, Plex first has to begin again there
                    if not _may_pass(error) or waited > PATIENCE:
                        raise
                    time.sleep(1)
                    waited += 1
                    continue
                yield piece
                i, waited = i + 1, 0
            elif self._complete or waited > 60:
                return
            else:
                time.sleep(1)
                waited += 1
                self._segments = self._read(self._playlist())

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            plex._stop_remote(self.sid)


def _may_pass(error: HTTPException) -> bool:
    """Whether Plex refused in a way that is over in a moment."""
    found = re.search(r"returned HTTP (\d+)", str(error.detail))
    return bool(found) and found.group(1) not in ("401", "403")


def _convert(film: Dict[str, Any], position: float, subtitles: bool) -> _PlexFilm:
    """Every jump in a film is a new conversion, and Plex answers 400 while it counts the one before as playing."""
    until = time.monotonic() + PATIENCE
    while True:
        try:
            return _PlexFilm(film, position, subtitles)
        except HTTPException as error:
            if not _may_pass(error) or time.monotonic() > until:
                raise
            logger.info("%s; asking again", error.detail)
            _let_go(film, position)
        time.sleep(0.7)


class _Film:
    """What ffmpeg writes. Ends everything as soon as the panel leaves, even before the first piece was sent."""

    def __init__(self, process: subprocess.Popen, source: Optional[_PlexFilm] = None):
        self._process, self._source, self._done, self._stopped = process, source, threading.Lock(), threading.Event()
        if source:
            threading.Thread(target=self._feed, daemon=True).start()
        self.first = process.stdout.read1(65536)

    def _feed(self) -> None:
        try:
            for piece in self._source.pieces():
                self._process.stdin.write(piece)
        except (OSError, ValueError):
            pass  # ffmpeg is gone: the panel left
        except HTTPException as error:
            logger.warning("Plex stopped sending: %s", error.detail)
        except Exception:
            logger.exception("The film from Plex broke off")
        finally:
            try:
                self._process.stdin.close()
            except (OSError, ValueError):
                pass

    def __iter__(self) -> Iterator[bytes]:
        try:
            yield self.first
            while piece := self._process.stdout.read1(65536):
                yield piece
        finally:
            self.close()

    def close(self) -> None:
        if not self._done.acquire(blocking=False):
            return
        self._process.kill()
        self._process.wait()
        self._process.stdout.close()
        _running.release()
        if self._source:  # asks Plex to stop, which may take a while
            threading.Thread(target=self._stop_source, daemon=True).start()
        else:
            self._stopped.set()

    def _stop_source(self) -> None:
        try:
            self._source.close()
        finally:
            self._stopped.set()

    def finish(self, wait: float) -> None:
        """Ends it, and gives Plex the time to end its part."""
        self.close()
        self._stopped.wait(wait)


class _Watching(StreamingResponse):
    """Starlette ends the iterator only when it is thrown away; this does it the moment the panel is gone."""

    def __init__(self, film: _Film):
        super().__init__(film, media_type="video/x-msvideo", headers={"Cache-Control": "no-store"})
        self._film = film

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._film.close()


@router.get("/watch/{sid}/stream")
def watch_stream(
    sid: str, position: float = Query(default=0, ge=0, le=360000), audio: Optional[str] = Query(default=None, pattern=r"^a\d{1,12}$"),
    subtitles: Optional[str] = Query(default=None, pattern=r"^(?:off|s\d{1,12})$"),
    width: int = Query(default=720, ge=160, le=1280, multiple_of=16), height: int = Query(default=400, ge=96, le=720, multiple_of=16),
    quality: int = Query(default=6, ge=2, le=20), user_id: int = Depends(get_current_user_id),
):
    """An AVI with 24 JPEGs a second and 16-bit mono sound, made as fast as it is read. Without a track: the one that is on."""
    film = _mine(sid, user_id)
    for wanted, kind in ((audio, "audio"), (subtitles, "subtitles")):
        if wanted not in (None, "off") and wanted not in {t["id"] for t in film[kind]}:
            raise HTTPException(400, "It has no such track")
    before = {kind: next((t["id"] for t in film[kind] if t["on"]), "off") for kind in ("audio", "subtitles")}
    audio, subtitles = audio or before["audio"], subtitles or before["subtitles"]
    # A film is watched in one place at a time: what it sent before ends first.
    with _lock:
        previous = film.pop("live", None)
    if previous:
        previous.finish(8)
    if not _running.acquire(timeout=3):
        raise HTTPException(503, "Something else is playing already")
    source = None
    try:
        if "key" in film:
            if (audio, subtitles) != (before["audio"], before["subtitles"]):  # as Plex's own apps do; it remembers the choice
                with plex.upstream(f"/library/parts/{film['part']}", {
                    **({"audioStreamID": audio[1:]} if audio != "off" else {}), "subtitleStreamID": "0" if subtitles == "off" else subtitles[1:], "allParts": 1,
                }, method="PUT") as answer:
                    answer.read(4096)
            if "at" in film:
                _let_go(film, position)
            source = _convert(film, position, subtitles != "off")
            film["at"] = position
            line = command(["-f", "mpegts", "-i", "pipe:0"], width, height, quality, late=source.late)
        else:
            line = _command_for_file(film, position, width, height, quality, audio if audio != "off" else "a0", subtitles)
        for kind, chosen in (("audio", audio), ("subtitles", subtitles)):
            for track in film[kind]:
                track["on"] = track["id"] == chosen
        process = subprocess.Popen(line, stdin=subprocess.PIPE if source else subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except BaseException as error:
        _running.release()
        if source:
            source.close()
        if isinstance(error, FileNotFoundError):
            raise HTTPException(503, "ffmpeg is not installed on Nomad") from None
        raise
    pictures = _Film(process, source)
    if not pictures.first:  # it ended without a picture
        pictures.close()
        raise HTTPException(503, "It could not be played")
    with _lock:
        other, film["live"] = film.get("live"), pictures
    if other:  # two asked at the same time: the last one counts
        other.close()
    return _Watching(pictures)
