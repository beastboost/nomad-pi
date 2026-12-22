"""Read-only TV catalogues. No provider additions, unlocks, selections or playback jobs."""
from datetime import datetime, timezone
from functools import lru_cache
import math
from pathlib import PurePosixPath
import re
import shutil
import time
import unicodedata
from urllib.parse import urljoin, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
import requests

from app.routers import debrid as providers, debrid_manifest as manifest, plex_provider as plex, media
from app.routers.auth import get_current_admin, get_current_user_id
from app.services import debrid
from app.services.profile_policy import profile_policy_guard

router = APIRouter(prefix="/api/tv", tags=["TV discovery"])
TABS = "^(popular|new|trending)$"


def unrestricted(uid=Depends(get_current_user_id), policy=Depends(profile_policy_guard)):
    if policy and policy.get("enabled"):
        raise HTTPException(403, "Discovery is unavailable on a restricted profile")
    return uid


def words(value):
    value = unicodedata.normalize("NFKD", str(value or "").lower())
    return re.findall(r"[^\W_]+", "".join(c for c in value if not unicodedata.combining(c)))


def matches(name, query, year):
    terms = words(query)
    parts = words(name)
    if terms and terms[0] == "the" and len(terms) > 1:
        terms = terms[1:]
    if not terms or " "+" ".join(terms)+" " not in " "+" ".join(parts)+" ":
        return False
    years = {p for p in parts if re.fullmatch(r"(19|20)\d\d", p)}
    return not year or not years or year in years


def active_files(rows, key, q, year):
    items, seen = [], set()
    matches_checked = 0
    for row in rows:
        if str(row.get("statusCode")) != "4" or not row.get("nbLinks", 1):
            continue
        name = row.get("filename") or ""
        if q and not matches(name, q, year):
            continue
        mid = str(row.get("id") or "")
        if not mid.isdigit() or mid in seen:
            continue
        seen.add(mid)
        matches_checked += 1
        if matches_checked > 8:
            break
        files = manifest._ad_files(key, mid)
        videos = []
        for f in files:
            filename = PurePosixPath(f["path"]).name
            if not f["video"] or f["bytes"] <= 0 or "sample" in words(filename):
                continue
            if not filename or "://" in filename:
                continue
            videos.append({k: f[k] for k in ("id", "path", "bytes", "season", "episode", "video")})
        if videos:
            items.append({"provider": "ad", "torrent_id": mid, "status": "downloaded",
                          "name": name, "files": sorted(videos, key=lambda f: -f["bytes"])[:200]})
    return items


@router.get("/ready")
def ready(q: str = Query("", max_length=160), year: str = Query("", pattern=r"^(\d{4})?$"),
          _=Depends(unrestricted), admin=Depends(get_current_admin)):
    # This is a shared provider account. Never expose its history to other users.
    if providers._provider(None) != "ad":
        return {"items": [], "supported": False}
    key = providers._key_for("ad")
    if not key:
        raise HTTPException(409, "Provider not configured")
    try:
        debrid._check_rate_limit("ad")
        reply = requests.post(debrid.AD_BASE_V41 + "/magnet/status",
                              headers=debrid._ad_headers(key), timeout=(4, 9), allow_redirects=False)
        reply.raise_for_status()
        payload = reply.json()
        if payload.get("status") != "success":
            raise ValueError("provider")
        rows = payload.get("data", {}).get("magnets", [])
        if isinstance(rows, dict):
            rows = [rows] if "id" in rows else list(rows.values())
        rows.sort(key=lambda x: int(x.get("completionDate") or 0), reverse=True)
        return {"supported": True, "items": active_files(rows, key, q.strip(), year)}
    except Exception:
        raise HTTPException(502, "Provider availability check failed") from None


def score(x):
    try:
        return max(0.0, float(x or 0))
    except (TypeError, ValueError):
        return 0.0


@lru_cache(maxsize=8)
def public_page(path, period):
    url = "https://cinemeta-catalogs.strem.io/" + path + "/catalog/movie/" + path + ".json"
    response = requests.get(url, timeout=(4, 8), allow_redirects=False)
    if response.status_code != 200:
        raise ValueError("Catalogue response")
    out = []
    for x in response.json()["metas"][:50]:
        imdb = x.get("imdb_id") or x.get("id")
        if not re.fullmatch(r"tt\d{5,12}", str(imdb or "")) or not x.get("name"):
            continue
        out.append({"imdb_id": imdb, "title": x["name"], "type": "movie",
                    "year": str(x.get("year") or x.get("releaseInfo") or "")[:4],
                    "released": str(x.get("released") or "")[:10],
                    "trend": score((x.get("popularities") or {}).get("trakt")),
                    "poster": "/api/tv/art/" + imdb})
    return out


@router.get("/discover")
def discover(tab: str = Query(..., pattern=TABS), _=Depends(unrestricted)):
    period = int(time.time() // 1800)
    try:
        popular = public_page("top", period)
        ranked = list(popular)
        if tab != "popular":
            ranked += public_page("year", period)
        today = datetime.now(timezone.utc).date().isoformat()
        ranked = list({x["imdb_id"]: x for x in ranked if not x["released"] or x["released"] <= today}.values())
        if tab == "new":
            ranked = sorted((x for x in ranked if x["released"]), key=lambda x: x["released"], reverse=True)
        if tab == "trending":
            ranked = sorted((x for x in ranked if x["trend"]), key=lambda x: x["trend"], reverse=True)
        return {"items": ranked[:30]}
    except Exception:
        raise HTTPException(502, "Movie catalogue unavailable") from None


@router.get("/art/{imdb}")
def art(imdb: str, _=Depends(unrestricted)):
    if not re.fullmatch(r"tt\d{5,12}", imdb):
        raise HTTPException(404)
    url = "https://images.metahub.space/poster/small/" + imdb + "/img"
    try:
        for _i in range(4):
            dest = urlsplit(url)
            if dest.scheme != "https" or dest.netloc not in {"images.metahub.space", "live.metahub.space", "image.tmdb.org", "m.media-amazon.com"}:
                break
            with requests.get(url, timeout=(3, 6), allow_redirects=False, stream=True) as r:
                if r.is_redirect:
                    url = urljoin(url, r.headers["Location"])
                    continue
                mime = r.headers.get("Content-Type", "").split(";")[0].lower()
                if r.status_code != 200 or mime not in ("image/jpeg", "image/png", "image/webp"):
                    break
                data = r.raw.read(1024 * 1024 + 1)
                if 0 < len(data) <= 1024 * 1024:
                    return Response(data, media_type=mime, headers={"Cache-Control": "private, max-age=3600"})
                break
    except Exception:
        pass
    raise HTTPException(404)


@router.get("/space")
def space(category: str = Query("movies", pattern="^(movies|shows)$"), _=Depends(unrestricted)):
    root = media.safe_fs_path_from_web_path(media.pick_effective_storage_root_web(category))
    try:
        return {"free": shutil.disk_usage(root).free}
    except OSError:
        raise HTTPException(503, "Storage unavailable") from None


@router.get("/plex")
def plex_movies(tab: str = Query(..., pattern="^(new|popular|trending|search)$"),
                q: str = Query("", max_length=160), _=Depends(plex.permitted)):
    rows = []
    now = time.time()
    ordering = {"popular": "viewCount:desc", "new": "originallyAvailableAt:desc",
                "trending": "lastViewedAt:desc", "search": "titleSort:asc"}
    for library in plex.libraries(_=_).get("libraries", []):
        if library["type"] != "movie":
            continue
        params = {"sort": ordering[tab], "X-Plex-Container-Start": 0, "X-Plex-Container-Size": 60}
        if tab == "search":
            if not q.strip():
                continue
            params["title"] = q.strip()
        page = plex.catalog("/library/sections/" + library["id"] + "/all", params)
        for x in page.get("Metadata", []):
            movie = plex.item(x)
            if not movie or movie["type"] != "movie":
                continue
            views = score(x.get("viewCount"))
            if tab == "new":
                rank = str(x.get("originallyAvailableAt") or x.get("year") or "")
            elif tab == "trending":
                if not x.get("lastViewedAt"):
                    continue
                age = max(0, (now - score(x.get("lastViewedAt"))) / 86400)
                rank = (1 + math.log1p(views)) / (1 + age/7)
            else:
                rank = views
            rows.append((rank, movie))
    rows.sort(key=lambda row: row[0], reverse=True)
    return {"items": [row[1] for row in rows[:40]]}
