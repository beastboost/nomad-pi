"""Trailers for a wall panel: found at Plex, and turned into something a small chip can play.

Plex has trailers for nearly every title, also ones in nobody's library, as plain MP4. The panel's
chip decodes JPEG in hardware and nothing else, so ffmpeg sends pictures and plain sound in an AVI,
which is only made while somebody watches.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Iterator, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse

from app.routers import plex_provider as plex
from app.routers.auth import get_current_user_id
from app.routers.playback_remote import _key, _plex_imdb, _years_fit

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/playback/remote", tags=["trailers"])

PLEX, SEARCH = "https://metadata.provider.plex.tv", "https://discover.provider.plex.tv"
HOSTS = ("internetvideoarchive.net", "plex.tv")  # where Plex keeps them; nothing else is ever opened
KEEP_FOUND, KEEP_MISSING, KEEP_FAILED = 3600, 6 * 3600, 60
LONGEST = 300
SOUND = 24000

_known: Dict[tuple, tuple] = {}
_lock = threading.Lock()
_running = threading.BoundedSemaphore(2)


def _ask(url: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    _, token = plex.config()
    request = urllib.request.Request(url + ("?" + urllib.parse.urlencode(params) if params else ""), headers={
        "Accept": "application/json", "X-Plex-Product": "Nomad Pi", "X-Plex-Client-Identifier": "nomad-pi-plex-preview"})
    request.add_unredirected_header("X-Plex-Token", token)
    with urllib.request.build_opener(plex.NoRedirect()).open(request, timeout=8) as response:
        return json.loads(response.read(4 * 1024 * 1024))["MediaContainer"]


def _allowed(url: str) -> bool:
    try:
        parts = urllib.parse.urlsplit(url)
        host = (parts.hostname or "").lower()
        return parts.scheme == "https" and parts.port in (None, 443) and not parts.username and any(host == h or host.endswith("." + h) for h in HOSTS)
    except ValueError:
        return False


def find(kind: str, imdb: str, title: str, year: Optional[int]) -> Optional[Dict[str, Any]]:
    """{"url", "duration"} of a title's trailer, or None when it has none. Raises 503 when Plex cannot say."""
    key = (kind, imdb)
    with _lock:
        until, found = _known.get(key, (0, None))
    if time.monotonic() < until:
        if isinstance(found, HTTPException):
            raise found
        return found
    keep = KEEP_FAILED
    try:
        found = _look(kind, imdb, title, year)
        keep = KEEP_FOUND if found else KEEP_MISSING
        return found
    except HTTPException as error:
        found = error
        raise
    except urllib.error.HTTPError as error:
        error.close()
        if error.code == 404:
            found, keep = None, KEEP_MISSING
            return None
        logger.warning("Plex refused to look for a trailer: HTTP %s", error.code)
        found = HTTPException(503, "Plex did not allow it. Check the Plex token in Nomad." if error.code in (401, 403) else "Plex cannot be reached right now")
        raise found from None
    except (OSError, ValueError, KeyError, TypeError) as error:
        logger.warning("Could not look for a trailer: %s", type(error).__name__)
        found = HTTPException(503, "Plex cannot be reached right now")
        raise found from None
    finally:
        with _lock:
            if len(_known) > 500:
                _known.clear()
            _known[key] = (time.monotonic() + keep, found)


def _look(kind: str, imdb: str, title: str, year: Optional[int]) -> Optional[Dict[str, Any]]:
    # Plex has no way to ask by IMDb ID, so it is searched by name, and what it finds is checked.
    rating_key = None
    answer = _ask(SEARCH + "/library/search", {"query": title, "limit": 8, "searchTypes": "movies" if kind == "movie" else "tv",
                                               "searchProviders": "discover", "includeMetadata": 1})
    for hit in (r.get("Metadata") or {} for group in answer.get("SearchResults") or [] for r in group.get("SearchResult") or []):
        key = str(hit.get("ratingKey", ""))
        if (hit.get("type") != ("movie" if kind == "movie" else "show") or not re.fullmatch(r"[0-9a-f]{12,40}", key)
                or _key(hit.get("title")) != _key(title) or not _years_fit(year, hit.get("year"))):
            continue
        details = (_ask(PLEX + f"/library/metadata/{key}", {"includeGuids": 1}).get("Metadata") or [{}])[0]
        if (_plex_imdb(details) or imdb) == imdb:
            rating_key = key
            break
    if not rating_key:
        return None
    best = None
    for extra in _ask(PLEX + f"/library/metadata/{rating_key}/extras").get("Metadata") or []:
        media = [m for m in extra.get("Media") or [] if _allowed(str(m.get("url") or ""))]
        if extra.get("subtype") != "trailer" or not media:
            continue
        # 720 lines is more than the panel shows; anything larger only takes longer.
        chosen = min(media, key=lambda m: abs(int(re.sub(r"\D", "", str(m.get("videoResolution") or "")) or 480) - 720))
        found = {"url": chosen["url"], "duration": round(float(chosen.get("duration") or extra.get("duration") or 0) / 1000, 1)}
        if best is None or (best["duration"] < 60 <= found["duration"] <= LONGEST):  # a teaser only when that is all there is
            best = found
    return best


@router.get("/trailer")
def trailer(imdb_id: str = Query(pattern=r"^tt\d{5,12}$"), kind: Literal["movie", "series"] = "movie",
            title: str = Query(min_length=1, max_length=300), year: Optional[int] = Query(default=None, ge=1870, le=2200), _: int = Depends(get_current_user_id)):
    found = find(kind, imdb_id, title, year)
    return {"found": bool(found), "duration": found["duration"] if found else 0}


def command(url: str, width: int, height: int, fps: int, quality: int) -> list:
    return [
        shutil.which("ffmpeg") or "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
        "-protocol_whitelist", "https,tls,tcp,crypto", "-rw_timeout", "10000000", "-i", url, "-t", str(LONGEST),
        "-map", "0:v:0", "-map", "0:a:0?",
        "-vf", f"fps={fps},scale={width}:{height}:force_original_aspect_ratio=increase:flags=bicubic:out_range=pc,crop={width}:{height},format=yuvj420p",
        "-c:v", "mjpeg", "-q:v", str(quality), "-huffman", "default",
        "-c:a", "pcm_s16le", "-ac", "1", "-ar", str(SOUND), "-f", "avi", "-flush_packets", "1", "pipe:1",
    ]


@router.get("/trailer/stream")
def trailer_stream(
    imdb_id: str = Query(pattern=r"^tt\d{5,12}$"), kind: Literal["movie", "series"] = "movie",
    title: str = Query(min_length=1, max_length=300), year: Optional[int] = Query(default=None, ge=1870, le=2200),
    width: int = Query(default=720, ge=160, le=1280, multiple_of=16), height: int = Query(default=400, ge=96, le=720, multiple_of=16),
    fps: int = Query(default=24, ge=10, le=30), quality: int = Query(default=6, ge=2, le=20), _: int = Depends(get_current_user_id),
):
    """An AVI with one JPEG per frame and 16-bit mono sound, made as fast as it is read."""
    found = find(kind, imdb_id, title, year)
    if not found:
        raise HTTPException(404, "No trailer")
    if not _running.acquire(blocking=False):
        raise HTTPException(503, "Other trailers are playing")
    try:
        process = subprocess.Popen(command(found["url"], width, height, fps, quality), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        first = process.stdout.read1(65536)
    except OSError:
        _running.release()
        raise HTTPException(503, "ffmpeg is not installed on Nomad") from None
    if not first:  # it ended without a picture
        process.wait()
        _running.release()
        with _lock:
            _known.pop((kind, imdb_id), None)  # the address may have run out
        raise HTTPException(503, "The trailer could not be opened")

    return _Trailer(_Pieces(process, first), media_type="video/x-msvideo", headers={"Cache-Control": "no-store"})


class _Trailer(StreamingResponse):
    """Ends ffmpeg as soon as the answer is over. Left to Python's garbage collection, a trailer the
    panel had closed would keep one of the places taken, for minutes on a quiet Nomad."""

    def __init__(self, pieces: "_Pieces", **options):
        super().__init__(pieces, **options)
        self._pieces = pieces

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._pieces.close()


class _Pieces:
    """What ffmpeg writes. Ends it when the panel goes away, even before the first piece was sent."""

    def __init__(self, process: subprocess.Popen, first: bytes):
        self._process, self._first, self._done = process, first, threading.Lock()

    def __iter__(self) -> Iterator[bytes]:
        try:
            yield self._first
            while piece := self._process.stdout.read1(65536):
                yield piece
        finally:
            self.close()

    def close(self) -> None:
        if not self._done.acquire(blocking=False):
            return
        self._process.kill()
        self._process.stdout.close()
        self._process.wait()
        _running.release()

    def __del__(self):
        self.close()
