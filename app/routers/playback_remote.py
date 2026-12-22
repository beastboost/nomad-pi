"""Remote control: play a title on one of the household's devices, and see who is watching what.

Made for a wall panel (Media Mount signs in with a Nomad account and asks on its behalf). An account
reaches its own devices; an admin reaches everyone's by naming the owner.
"""

from __future__ import annotations

import logging
import re
import threading
import time
import unicodedata
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app import database
from app.routers import playback_core as core
from app.routers import plex_provider as plex
from app.routers.auth import get_current_user_id
from app.routers.playback_devices import device_store
from app.services.playback.devices import IMMEDIATE_SECONDS, PlaybackDevice

logger = logging.getLogger(__name__)
router = APIRouter()
VIDEO = (".mkv", ".mp4", ".m4v", ".mov", ".avi", ".webm", ".ts", ".m2ts", ".wmv", ".mpg", ".mpeg")


class PlayRequest(BaseModel):
    user_id: Optional[int] = None
    kind: Literal["movie", "series"] = "movie"
    title: str = Field(min_length=1, max_length=300)
    year: Optional[int] = Field(default=None, ge=1870, le=2200)
    imdb_id: Optional[str] = Field(default=None, pattern=r"^tt\d{5,12}$")
    season: Optional[int] = Field(default=None, ge=0, le=200)
    episode: Optional[int] = Field(default=None, ge=0, le=5000)
    resume: bool = True


class ControlRequest(BaseModel):
    user_id: Optional[int] = None
    action: Literal["pause", "resume", "stop", "seek", "skip", "audio", "subtitles", "next", "previous"]
    position: Optional[float] = Field(default=None, ge=0, le=360000)      # seek: seconds from the start
    seconds: Optional[float] = Field(default=None, ge=-3600, le=3600)     # skip: back or forward
    track: Optional[str] = Field(default=None, max_length=40, pattern=r"^[A-Za-z0-9._:-]+$")  # "off" for no subtitles


class MoveRequest(BaseModel):
    user_id: Optional[int] = None         # owner of the device it plays on
    to: str = Field(min_length=1, max_length=200)
    to_user_id: Optional[int] = None


def _refuse(reason: str, detail: str) -> HTTPException:
    """409 rather than 404, whose text the app replaces. The caller can tell the reasons apart by the header."""
    return HTTPException(status_code=409, detail=detail, headers={"X-Nomad-Reason": reason})


def _is_admin(user_id: int) -> bool:
    user = database.get_user_by_id(user_id)
    return bool(user and user.get("is_admin"))


def _target(user_id: int, device_id: str, owner: Optional[int]) -> PlaybackDevice:
    if owner is not None and owner != user_id and not _is_admin(user_id):
        raise HTTPException(status_code=403, detail="Only an admin can use someone else's device")
    device = device_store.get(user_id=owner if owner is not None else user_id, device_id=device_id)
    if not device:
        raise _refuse("no_device", "That device is not known to Nomad")
    if not device.to_dict()["online"]:
        raise _refuse("closed", f"Nomad is not open on {device.name}")
    return device


# ------------------------------------------------------------------ who and where

@router.get("/remote/devices")
def household_devices(user_id: int = Depends(get_current_user_id)):
    """The devices this account can send to, with what each is playing. An admin gets everyone's."""
    admin = _is_admin(user_id)
    devices = device_store.list_all() if admin else device_store.list_for_user(user_id, 100)
    names = {user["id"]: user["username"] for user in database.get_all_users()}
    result = []
    for device in devices:
        data = device.to_dict()
        now = data["now_playing"]
        if data["online"] and not now and device.current_session_id:
            now = _from_session(device)
        if now and now.get("path"):
            facts = _known_about(now["path"], _is_admin(device.user_id))
            now = {**now, **{key: value for key, value in facts.items() if key not in ("next", "previous")}}
            plays = device.capabilities.get("remote_play") is True
            now["can"] = _actions(device) + [way for way in ("previous", "next") if plays and facts.get(way)]
        result.append({
            "id": device.device_id,
            "user_id": device.user_id,
            "user": names.get(device.user_id, "Unknown"),
            "name": device.name,
            "kind": device.kind,
            "online": data["online"],
            "last_seen": device.last_seen,
            # What the device can be asked to do; the ones that do not say are older apps.
            "can": [c for c in ("play", "plex", "control") if device.capabilities.get(f"remote_{c}") is True],
            "now_playing": now,
        })
    return {"devices": result, "all_accounts": admin}


def _actions(device: PlaybackDevice) -> List[str]:
    """What works on what is playing there. An app says so itself; the first ones only knew three."""
    if device.capabilities.get("remote_control") is not True:
        return []
    told = device.capabilities.get("remote_actions")
    more = [a for a in ("seek", "skip", "audio", "subtitles") if isinstance(told, list) and a in told]
    return ["pause", "resume", "stop"] + more


def _from_session(device: PlaybackDevice) -> Optional[Dict[str, Any]]:
    """A browser does not say what it plays, but its playback session does."""
    session = core.session_store.get(device.current_session_id, user_id=device.user_id)
    if not session or session.state not in {"ready", "playing", "paused", "buffering"}:
        return None
    return {
        "title": _title_of(session.path), "path": session.path,
        "state": "paused" if session.state == "paused" else "playing",
        "position": float(session.position or 0), "duration": float(session.duration or 0),
    }


def _title_of(path: str) -> str:
    conn = database.get_db()
    try:
        row = conn.execute(
            """SELECT COALESCE(fm.custom_title, fm.title, li.name) AS title
               FROM library_index li LEFT JOIN file_metadata fm ON fm.path = li.path WHERE li.path = ?""",
            (path,),
        ).fetchone()
    finally:
        database.return_db(conn)
    return (row["title"] if row and row["title"] else path.rsplit("/", 1)[-1]) or "Unknown"


# ------------------------------------------------------------------ what exactly is playing

# A device names what it plays the way its own list did: an episode by its own title, a file by its
# name. Nomad has the item itself, so it says which film or episode of which series that is.
KEEP_KNOWN, KEEP_UNKNOWN = 3600, 60
_known: Dict[str, tuple] = {}  # path -> (until, facts)
_asking: set = set()
_known_lock = threading.Lock()


def _known_about(path: str, admin: bool) -> Dict[str, Any]:
    """title, imdb_id, year and, for an episode, episode_title; only what is known for certain."""
    from_plex = re.fullmatch(r"plex:(\d{1,12})", path)
    if from_plex and not admin:  # Nomad lets only admins at the Plex library
        return {}
    with _known_lock:
        until, facts = _known.get(path, (0, {}))
        if time.monotonic() < until or path in _asking:
            return facts
        if from_plex:
            _asking.add(path)
    if not from_plex:
        return _remember(path, _describe_local(path))
    # Plex can take long to answer or be off: whoever asks who is watching does not wait for that.
    threading.Thread(target=_ask_plex, args=(path, int(from_plex.group(1))), daemon=True).start()
    return facts


def _remember(path: str, facts: Dict[str, Any]) -> Dict[str, Any]:
    with _known_lock:
        if len(_known) > 200:
            _known.clear()
        _known[path] = (time.monotonic() + (KEEP_KNOWN if facts.get("imdb_id") else KEEP_UNKNOWN), facts)
        _asking.discard(path)
    return facts


def _ask_plex(path: str, key: int) -> None:
    facts: Dict[str, Any] = {}
    try:
        facts = _describe_plex(key)
    except Exception as error:
        logger.info("Plex could not say what is playing: %s", type(error).__name__)
    finally:
        _remember(path, facts)


def _facts(title: Optional[str], imdb: Optional[str], year: Any, episode: Optional[tuple] = None, episode_title: Optional[str] = None) -> Dict[str, Any]:
    if not title:
        return {}
    if episode:
        title = f"{title} S{episode[0]:02d}E{episode[1]:02d}"
    year = re.search(r"(?:19|20)\d{2}", str(year or ""))
    facts = {
        "title": title, "imdb_id": imdb if re.fullmatch(r"tt\d{5,12}", imdb or "") else None,
        "year": int(year.group()) if year else None, "episode_title": episode_title,
    }
    return {key: value for key, value in facts.items() if value is not None}


def _describe_plex(key: int) -> Dict[str, Any]:
    entry = (plex.catalog(f"/library/metadata/{key}", {"includeGuids": 1}).get("Metadata") or [{}])[0]
    if entry.get("type") != "episode":
        return _facts(entry.get("title"), _plex_imdb(entry), entry.get("year"))
    show: Dict[str, Any] = {}
    if str(entry.get("grandparentRatingKey", "")).isdigit():
        show = (plex.catalog(f"/library/metadata/{int(entry['grandparentRatingKey'])}", {"includeGuids": 1}).get("Metadata") or [{}])[0]
    if entry.get("parentIndex") is None or entry.get("index") is None:
        return _facts(entry.get("grandparentTitle"), _plex_imdb(show), show.get("year"), None, entry.get("title"))
    at = (int(entry["parentIndex"]), int(entry["index"]))
    leaves = plex.catalog(f"/library/metadata/{int(entry['grandparentRatingKey'])}/allLeaves").get("Metadata", []) if show else []
    episodes = {(int(e["parentIndex"]), int(e["index"])): f"plex:{int(e['ratingKey'])}" for e in leaves
                if e.get("parentIndex") is not None and e.get("index") is not None and str(e.get("ratingKey", "")).isdigit()}
    return {**_facts(entry.get("grandparentTitle"), _plex_imdb(show), show.get("year"), at, entry.get("title")), **_around(episodes, at)}


def _around(episodes: Dict[tuple, str], at: tuple) -> Dict[str, Any]:
    """The episodes before and after one. Specials (season 0) only follow each other."""
    order = sorted(e for e in episodes if (e[0] == 0) == (at[0] == 0))
    before, after = [e for e in order if e < at], [e for e in order if e > at]
    around = {"previous": before[-1] if before else None, "next": after[0] if after else None}
    return {way: {"path": episodes[e], "season": e[0], "episode": e[1]} for way, e in around.items() if e}


def _describe_local(path: str) -> Dict[str, Any]:
    conn = database.get_db()
    try:
        row = conn.execute(
            """SELECT li.category, li.name, li.year, fm.title, fm.custom_title, fm.imdb_id, fm.year AS meta_year
               FROM library_index li LEFT JOIN file_metadata fm ON fm.path = li.path WHERE li.path = ?""",
            (path,),
        ).fetchone()
    finally:
        database.return_db(conn)
    if not row:
        return {}
    episode = _episode_of(path) if row["category"] == "shows" else None
    if row["category"] == "movies":
        name, year = _readable(row["name"])
        return _facts(row["custom_title"] or row["title"] or name, row["imdb_id"], row["meta_year"] or year or row["year"])
    if not episode:
        return {}
    # Shows/Title (Year)/Season 01/file: the nearest folder that is not a season names the series.
    folders = [f for f in path.split("/")[:-1] if not re.fullmatch(r"(?i)(?:season|series|s)[\s._-]*\d+|specials", f)]
    if not folders or folders[-1].casefold() in ("", "shows", "data", "tv"):
        return {}
    name, year = _readable(folders[-1])
    return {**_facts(name, row["imdb_id"], year, episode), **_around(_episodes_in("/".join(folders)), episode)}


def _episodes_in(folder: str) -> Dict[tuple, str]:
    conn = database.get_db()
    try:
        rows = conn.execute("SELECT path FROM library_index WHERE category='shows' AND SUBSTR(path, 1, ?) = ? ORDER BY size",
                            (len(folder) + 1, folder + "/")).fetchall()
    finally:
        database.return_db(conn)
    # Two copies of an episode: the larger one, as when it is asked for by name.
    return {episode: row["path"] for row in rows if row["path"].lower().endswith(VIDEO) and (episode := _episode_of(row["path"]))}


def _readable(name: Optional[str]) -> tuple:
    """"The.Film.(2024).1080p.mkv" -> ("The Film", 2024)"""
    name = re.sub(r"\.(?:mkv|mp4|m4v|mov|avi|webm|m2ts|ts|wmv|mpe?g)$", "", name or "", flags=re.I)
    match = re.match(r"^(.+?)[\s._(\[-]+((?:19|20)\d{2})(?=$|[\s._)\]-])", name)
    title = match.group(1) if match else name
    if " " not in title:
        title = title.replace(".", " ").replace("_", " ")
    return title.strip(), int(match.group(2)) if match else None


# ------------------------------------------------------------------ finding the title

def _key(text: Optional[str]) -> str:
    plain = unicodedata.normalize("NFKD", text or "")
    plain = "".join(c for c in plain if not unicodedata.combining(c)).casefold().replace("&", " and ")
    return re.sub(r"[^\w]+", " ", re.sub(r"['’]", "", plain)).strip()


def _split(name: Optional[str]) -> tuple:
    """"The Film (2024) [1080p].mkv" -> ("the film", 2024)"""
    name = re.sub(r"\.\w{2,5}$", "", name or "")
    match = re.match(r"^(.+?)[\s._(\[-]+((?:19|20)\d{2})(?=$|[\s._)\]-])", name)
    if match:
        return _key(match.group(1).replace(".", " ").replace("_", " ")), int(match.group(2))
    return _key(name.replace(".", " ").replace("_", " ")), None


def _episode_of(path: str) -> Optional[tuple]:
    match = re.search(r"(?i)(?:^|[^a-z0-9])s(\d{1,3})[\s._-]*e(\d{1,4})(?!\d)", path.rsplit("/", 1)[-1])
    return (int(match.group(1)), int(match.group(2))) if match else None


def _years_fit(wanted: Optional[int], found: Any) -> bool:
    match = re.search(r"(?:19|20)\d{2}", str(found or ""))
    return not wanted or not match or abs(int(match.group()) - wanted) <= 1


def find_local(request: PlayRequest) -> Optional[Dict[str, Any]]:
    """The title among Nomad's own files: by IMDb ID when that is known, else by exact name."""
    conn = database.get_db()
    try:
        rows = [dict(row) for row in conn.execute(
            """SELECT li.path, li.name, li.folder, li.size, li.year, fm.title, fm.imdb_id, fm.year AS meta_year
               FROM library_index li LEFT JOIN file_metadata fm ON fm.path = li.path WHERE li.category = ?""",
            ("movies" if request.kind == "movie" else "shows",),
        ).fetchall()]
    finally:
        database.return_db(conn)
    wanted = _key(request.title)
    found = []
    for row in rows:
        path = row["path"]
        if not path.lower().endswith(VIDEO):
            continue
        if request.kind == "series" and _episode_of(path) != (request.season, request.episode):
            continue
        rank = None
        if request.imdb_id and row["imdb_id"] == request.imdb_id:
            rank = 0
        else:
            names = [(_key(row["title"]), row["meta_year"])] if request.kind == "movie" else []
            names += [_split(part) for part in ([row["name"]] if request.kind == "movie" else []) + path.split("/")[:-1]]
            if any(name == wanted and _years_fit(request.year, year if year else row["year"]) for name, year in names if name):
                rank = 1
        if rank is not None:
            found.append((rank, -(row["size"] or 0), path))
    if not found:
        return None
    path = min(found)[2]
    return {"source": "nomad", "path": path}


def _plex_imdb(entry: Dict[str, Any]) -> Optional[str]:
    for guid in [{"id": entry.get("guid")}, *(entry.get("Guid") or [])]:
        match = re.search(r"imdb://(tt\d+)", str((guid or {}).get("id") or ""))
        if match:
            return match.group(1)
    return None


def find_plex(request: PlayRequest) -> Optional[Dict[str, Any]]:
    """The title in the Plex server that Nomad is connected to, or None (also when there is none)."""
    try:
        plex.config()
    except HTTPException:
        return None
    movie = request.kind == "movie"
    wanted = _key(request.title)

    def matches(entry: Dict[str, Any]) -> bool:
        imdb = _plex_imdb(entry)
        if request.imdb_id and imdb:
            return imdb == request.imdb_id
        return _key(entry.get("title")) == wanted and _years_fit(request.year, entry.get("year"))

    for section in plex.catalog("/library/sections").get("Directory", []):
        if not str(section.get("key", "")).isdigit() or section.get("type") != ("movie" if movie else "show"):
            continue
        entries = plex.catalog(f"/library/sections/{section['key']}/all",
                               {"type": 1 if movie else 2, "title": request.title, "includeGuids": 1}).get("Metadata", [])
        for entry in filter(matches, entries):
            if not movie:
                leaves = plex.catalog(f"/library/metadata/{int(entry['ratingKey'])}/allLeaves").get("Metadata", [])
                entry = next((e for e in leaves if e.get("parentIndex") == request.season and e.get("index") == request.episode), None)
                if entry is None:
                    continue
            media = entry.get("Media") or []
            if not media:
                continue
            return _from_plex(entry, media)
    return None


def _from_plex(entry: Dict[str, Any], media: List[Dict[str, Any]]) -> Dict[str, Any]:
    # Several copies: the largest picture, as Plex itself would pick at home.
    version = max(range(len(media)), key=lambda i: int(media[i].get("width") or 0))
    return {
        "source": "plex", "path": f"plex:{int(entry['ratingKey'])}",
        "url": f"/api/plex/stream/{int(entry['ratingKey'])}/{version}",
        "plex_position": float(entry.get("viewOffset") or 0) / 1000,
        "duration": float(entry.get("duration") or 0) / 1000,
    }


def _by_path(path: str, device: PlaybackDevice) -> Dict[str, Any]:
    """What a device needs to play something that is named by where it is, on this Nomad or on Plex."""
    from_plex = re.fullmatch(r"plex:(\d{1,12})", path)
    if not from_plex:
        return {"source": "nomad", "path": path}
    if device.capabilities.get("remote_plex") is not True or not _is_admin(device.user_id):
        raise _refuse("not_found", f"{device.name} cannot play from Plex")
    entry = (plex.catalog(f"/library/metadata/{int(from_plex.group(1))}").get("Metadata") or [{}])[0]
    if not entry.get("Media"):
        raise _refuse("not_found", "Plex does not have it any more")
    return _from_plex(entry, entry["Media"])


# ------------------------------------------------------------------ asking a device

def _progress(user_id: int, path: str) -> float:
    conn = database.get_db()
    try:
        row = conn.execute(
            'SELECT "current_time" AS position, duration FROM progress WHERE user_id=? AND path=?', (user_id, path),
        ).fetchone()
    finally:
        database.return_db(conn)
    if not row:
        return 0.0
    position, duration = float(row["position"] or 0), float(row["duration"] or 0)
    return 0.0 if position < 60 or (duration and position > duration * 0.95) else position


@router.post("/remote/devices/{device_id}/play", status_code=202)
def play_on_device(device_id: str, request: PlayRequest, user_id: int = Depends(get_current_user_id)):
    """Finds the title and asks the device to play it. Follow the answer at /commands/{id} (as the owner)."""
    device = _target(user_id, device_id, request.user_id)
    if device.capabilities.get("remote_play") is not True:
        raise _refuse("outdated", f"Update the Nomad app on {device.name} first")
    if request.kind == "series" and (request.season is None or request.episode is None):
        raise HTTPException(status_code=400, detail="Say which episode")

    found = find_local(request)
    if not found and device.capabilities.get("remote_plex") is True and _is_admin(device.user_id):
        # Nomad only lets admin accounts at the Plex library, so the device's own account has to be one.
        found = find_plex(request)
    if not found:
        raise _refuse("not_found", f"{request.title} is not on Nomad")

    position = found.pop("plex_position", None)
    if position is None:
        position = _progress(device.user_id, found["path"])
    title = request.title
    if request.kind == "series":
        title = f"{title} S{request.season:02d}E{request.episode:02d}"
    command = device_store.enqueue(
        user_id=device.user_id, target_device_id=device.device_id, command="play",
        payload={**found, "title": title, "imdb_id": request.imdb_id, "position": position if request.resume else 0.0},
    )
    logger.info("Remote play on %s from %s", device.name, found["source"])
    return {"id": command.id, "status": "pending", "device": device.name, "source": found["source"]}


@router.post("/remote/devices/{device_id}/control", status_code=202)
def control_device(device_id: str, request: ControlRequest, user_id: int = Depends(get_current_user_id)):
    device = _target(user_id, device_id, request.user_id)
    if device.capabilities.get("remote_control") is not True:
        raise _refuse("outdated", f"Update the Nomad app on {device.name} first")
    if request.action in ("next", "previous"):
        return _go_to(device, request.action)
    if request.action not in _actions(device):
        raise _refuse("outdated", f"Update the Nomad app on {device.name} first")
    payload: Dict[str, Any] = {"action": request.action}
    needs = {"seek": "position", "skip": "seconds", "audio": "track", "subtitles": "track"}.get(request.action)
    if needs:
        value = getattr(request, needs)
        if value is None or (request.action == "audio" and value == "off"):
            raise HTTPException(status_code=400, detail=f"Say which {needs}")
        payload[needs] = value
    command = device_store.enqueue(user_id=device.user_id, target_device_id=device.device_id, command="control", payload=payload)
    return {"id": command.id, "status": "pending", "device": device.name}


def _playing_on(device: PlaybackDevice) -> Dict[str, Any]:
    now = device.to_dict()["now_playing"]
    if not now or not now.get("path"):
        raise _refuse("gone", f"Nothing is playing on {device.name}")
    return now


def _go_to(device: PlaybackDevice, way: str) -> Dict[str, Any]:
    now = _playing_on(device)
    facts = _known_about(now["path"], _is_admin(device.user_id))
    episode = facts.get(way)
    if not episode:
        raise _refuse("not_found", "There is no next episode" if way == "next" else "There is no episode before this one")
    found = _by_path(episode["path"], device)
    found.pop("plex_position", None)
    series = re.sub(r" S\d{2,3}E\d{2,4}$", "", facts["title"])
    command = device_store.enqueue(
        user_id=device.user_id, target_device_id=device.device_id, command="play",
        payload={**found, "title": f"{series} S{episode['season']:02d}E{episode['episode']:02d}", "imdb_id": facts.get("imdb_id"), "position": 0.0},
    )
    return {"id": command.id, "status": "pending", "device": device.name}


@router.post("/remote/devices/{device_id}/move", status_code=202)
def move_to_device(device_id: str, request: MoveRequest, user_id: int = Depends(get_current_user_id)):
    """Goes on with what plays on one device on another. The first one stops when the second one plays.

    The command to follow at /commands/{id} belongs to the owner of the second device.
    """
    source = _target(user_id, device_id, request.user_id)
    target = _target(user_id, request.to, request.to_user_id)
    if (source.user_id, source.device_id) == (target.user_id, target.device_id):
        raise HTTPException(status_code=400, detail="It is playing there already")
    if target.capabilities.get("remote_play") is not True:
        raise _refuse("outdated", f"Update the Nomad app on {target.name} first")
    now = _playing_on(source)
    found = _by_path(now["path"], target)
    found.pop("plex_position", None)
    facts = _known_about(now["path"], _is_admin(source.user_id))
    command = device_store.enqueue(
        user_id=target.user_id, target_device_id=target.device_id, command="play", source_device_id=source.device_id,
        payload={**found, "title": facts.get("title") or now["title"], "imdb_id": facts.get("imdb_id") or now.get("imdb_id"),
                 "position": float(now.get("position") or 0), "moved_from": {"user_id": source.user_id, "device_id": source.device_id}},
    )
    return {"id": command.id, "status": "pending", "device": target.name, "user_id": target.user_id}


@router.get("/remote/continue")
def continue_here(limit: int = Query(default=20, ge=1, le=50), user_id: int = Depends(get_current_user_id)):
    """This account's half-watched films and episodes among Nomad's own files, last watched first. Plex keeps its own list."""
    conn = database.get_db()
    try:
        rows = conn.execute(
            """SELECT p.path, p."current_time" AS position, p.duration, p.last_played
               FROM progress p JOIN library_index li ON li.path = p.path
               WHERE p.user_id = ? AND li.category IN ('movies', 'shows') AND p.duration > 0
                 AND p."current_time" >= 60 AND p."current_time" <= p.duration * 0.95
               ORDER BY p.last_played DESC LIMIT ?""", (user_id, limit)).fetchall()
    finally:
        database.return_db(conn)
    items = []
    for row in rows:
        facts = _known_about(row["path"], False)
        if not facts.get("title"):
            continue
        episode = _episode_of(row["path"]) if re.search(r" S\d{2,3}E\d{2,4}$", facts["title"]) else None
        entry = {
            "kind": "series" if episode else "movie",
            "title": re.sub(r" S\d{2,3}E\d{2,4}$", "", facts["title"]) if episode else facts["title"],
            "imdb_id": facts.get("imdb_id"), "year": facts.get("year"),
            "season": episode[0] if episode else None, "episode": episode[1] if episode else None,
            "position": float(row["position"]), "duration": float(row["duration"]), "last_played": str(row["last_played"]),
        }
        items.append({key: value for key, value in entry.items() if value is not None})
    return {"items": items}


@router.get("/remote/commands/{command_id}")
def remote_command(command_id: str, owner: Optional[int] = Query(default=None), user_id: int = Depends(get_current_user_id)):
    """pending, claimed (the device has it), completed, failed or rejected."""
    if owner is not None and owner != user_id and not _is_admin(user_id):
        raise HTTPException(status_code=403, detail="Only an admin can follow someone else's device")
    command = device_store.get_command(user_id=owner if owner is not None else user_id, command_id=command_id)
    if not command:
        raise HTTPException(status_code=404, detail="Playback command not found")
    if command.status in {"pending", "claimed"} and _age(command.created_at) > IMMEDIATE_SECONDS + 5:
        return {"id": command.id, "status": "failed", "detail": "The device did not answer in time"}
    return {"id": command.id, "status": command.status, "detail": command.result.get("detail")}


def _age(created_at: str) -> float:
    return (datetime.now(timezone.utc) - datetime.fromisoformat(created_at)).total_seconds()
