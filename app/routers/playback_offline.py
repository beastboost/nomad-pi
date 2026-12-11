"""Persistent prepared-offline-copy API for Nomad Pi."""

from __future__ import annotations

import os
import copy
import shutil
import threading
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app.routers.auth import get_current_user_id
from app.routers import media
from app.services.offline_sync import (
    OfflineSyncManager, OfflineSyncStore, QUALITY,
    native_source_identity, native_space_required, native_timeline_supported, native_client_supported,
)
from app.routers import playback_core as core
from app.services.playback.planner import PlaybackMode
from app.services.playback.probe import probe_media, ProbeError
from app.services.profile_policy import profile_policy_guard
from app.services.playback.tickets import StreamTicketSigner, TicketError


router = APIRouter()
store = OfflineSyncStore()
manager = OfflineSyncManager(store)
ticket_signer = StreamTicketSigner()
manager.start_dispatcher()
_native_creation_lock = threading.Lock()


class OfflineCreateRequest(BaseModel):
    path: str = Field(min_length=1, max_length=4000)
    quality: str = Field(default="720p", max_length=32)


def _public(job) -> dict:
    data = job.to_dict(include_fs=False)
    data["ready"] = bool(job.status == "ready" and job.output_path and os.path.isfile(job.output_path))
    if data["ready"]:
        data["download"] = {"ticket_required": True, "filename": job.output_name}
    return data


def _resolve_local(path: str) -> str:
    try:
        fs_path = media.safe_fs_path_from_web_path(path)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid media path")
    if not os.path.isfile(fs_path):
        raise HTTPException(status_code=404, detail="Media file not found")
    return fs_path


@router.get("/offline/profiles")
def offline_profiles(user_id: int = Depends(get_current_user_id)):
    return {
        "profiles": [
            {"id": key, **value} for key, value in QUALITY.items() if key != "native-timeline"
        ]
    }


@router.post("/offline")
def create_offline_copy(
    request: OfflineCreateRequest,
    user_id: int = Depends(get_current_user_id),
):
    quality = request.quality.strip().lower()
    if quality not in QUALITY or quality == "native-timeline":
        raise HTTPException(status_code=400, detail="Unknown offline quality profile")
    fs_path = _resolve_local(request.path)

    existing = store.find_existing(
        user_id=user_id,
        source_path=request.path,
        quality=quality,
    )
    if existing:
        if existing.status == "ready" and existing.output_path and os.path.isfile(existing.output_path):
            return {"created": False, "job": _public(existing)}
        if existing.status in {"queued", "preparing", "running"}:
            manager.start(existing)
            return {"created": False, "job": _public(existing)}

    job = store.create(
        user_id=user_id,
        source_path=request.path,
        source_fs_path=fs_path,
        quality=quality,
        metadata={"source_name": os.path.basename(fs_path)},
    )
    manager.start(job)
    return {"created": True, "job": _public(job)}


@router.get("/offline")
def list_offline_copies(
    limit: int = Query(default=200, ge=1, le=1000),
    user_id: int = Depends(get_current_user_id),
):
    jobs = store.list_for_user(user_id, limit)
    for job in jobs:
        if job.status == "queued":
            manager.start(job)
    return {"jobs": [_public(job) for job in jobs]}


@router.get("/offline/{job_id}")
def offline_copy_status(
    job_id: str,
    user_id: int = Depends(get_current_user_id),
):
    job = store.get(job_id, user_id=user_id)
    if not job:
        raise HTTPException(status_code=404, detail="Offline copy job not found")
    if job.status == "queued":
        manager.start(job)
    return {"job": _public(job)}


@router.post("/offline/{job_id}/retry")
def retry_offline_copy(
    job_id: str,
    user_id: int = Depends(get_current_user_id),
):
    job = store.get(job_id, user_id=user_id)
    if not job:
        raise HTTPException(status_code=404, detail="Offline copy job not found")
    return {"job": _public(manager.retry(job))}


@router.post("/offline/{job_id}/ticket")
def offline_download_ticket(
    job_id: str,
    user_id: int = Depends(get_current_user_id),
):
    job = store.get(job_id, user_id=user_id)
    if not job or job.status != "ready" or not job.output_path or not os.path.isfile(job.output_path):
        raise HTTPException(status_code=404, detail="Prepared offline copy is not ready")
    ticket = ticket_signer.issue(session_id=f"offline:{job.id}", user_id=user_id)
    return {
        "url": f"/api/playback/offline/{job.id}/download?ticket={quote(ticket, safe='')}",
        "expires_in": ticket_signer.ttl_seconds,
        "filename": job.output_name,
    }


@router.get("/offline/{job_id}/download")
def download_offline_copy(
    job_id: str,
    ticket: str = Query(...),
):
    try:
        payload = ticket_signer.verify(ticket, session_id=f"offline:{job_id}")
    except TicketError as exc:
        raise HTTPException(status_code=401, detail=str(exc))
    job = store.get(job_id, user_id=int(payload["uid"]))
    if not job or job.status != "ready" or not job.output_path:
        raise HTTPException(status_code=404, detail="Prepared offline copy is not ready")
    path = Path(job.output_path)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Prepared file no longer exists")
    return FileResponse(
        path,
        media_type="video/mp4",
        filename=job.output_name or path.name,
        headers={"Cache-Control": "private, no-store"},
    )


@router.delete("/offline/{job_id}")
def delete_offline_copy(
    job_id: str,
    user_id: int = Depends(get_current_user_id),
):
    job = store.get(job_id, user_id=user_id)
    if not job:
        raise HTTPException(status_code=404, detail="Offline copy job not found")
    return {"job": _public(manager.delete(job))}


class NativeTimelineRequest(BaseModel):
    path: str = Field(min_length=1, max_length=4000)
    position: float = Field(default=0, ge=0, allow_inf_nan=False)


def resolve_native_timeline(session, source_path: str) -> str:
    job_id = (session.metadata or {}).get("native_copy_id")
    job = store.get(job_id, user_id=session.user_id) if job_id else None
    if (not job or job.quality != "native-timeline" or job.source_path != session.path
            or job.status != "ready" or not job.output_path
            or not os.path.isfile(job.output_path)):
        raise HTTPException(status_code=404, detail="Prepared full timeline is unavailable")
    if job.metadata.get("native_source") != native_source_identity(source_path):
        raise HTTPException(status_code=409, detail="Source changed; prepare a new timeline")
    return job.output_path


def get_or_prepare_native_copy(user_id, web_path, source_path, source):
    """One shared preparation/cache path for automatic and explicit native playback."""
    try:
        identity = native_source_identity(source_path)
    except OSError as exc:
        raise HTTPException(status_code=404, detail="Media source is unavailable") from exc
    with _native_creation_lock:
        job = store.find_existing(user_id=user_id, source_path=web_path, quality="native-timeline")
        if job and job.metadata.get("native_source") == identity:
            if job.status == "ready" and job.output_path and os.path.isfile(job.output_path):
                return job
            if job.status in {"queued", "preparing", "running"}:
                if job.status == "queued":
                    manager.start(job)
                return job
        if shutil.disk_usage(manager.root).free < native_space_required(source_path, float(source.duration)):
            raise HTTPException(status_code=507, detail="Not enough free disk space for a seekable MP4")
        job = store.create(
            user_id=user_id, source_path=web_path, source_fs_path=source_path,
            quality="native-timeline", metadata={"native_source": identity,
                "source_name": os.path.basename(source_path)},
        )
        manager.start(job)
        return job


@router.post("/sessions/{session_id}/native-timeline")
def prepare_native_timeline(
    session_id: str,
    request: NativeTimelineRequest,
    user_id: int = Depends(get_current_user_id),
    _policy=Depends(profile_policy_guard),
):
    """Prepare a complete seekable MP4; keep the current HLS session alive.

    Once ready, return a normal ticketed direct-play session referring to the
    original library item. The browser retires its previous session only after
    the new attachment succeeds.
    """
    old = core.session_store.get(session_id, user_id=user_id)
    if not old or old.state in {"stopped", "failed"}:
        raise HTTPException(status_code=404, detail="Active playback session not found")
    if request.path != old.path:
        raise HTTPException(status_code=409, detail="Playback source mismatch")
    if _policy and _policy.get("enabled") and not _policy.get("allow_offline_sync", True):
        raise HTTPException(status_code=403, detail="This profile cannot prepare offline copies")
    metadata = old.metadata or {}
    if (old.mode not in {PlaybackMode.REMUX.value, PlaybackMode.TRANSCODE_AUDIO.value}
            or old.audio_track is not None or old.subtitle_track is not None
            or metadata.get("abr") or metadata.get("burn_subtitle")):
        raise HTTPException(status_code=422, detail="Full timeline supports local H.264 with default audio and no burned subtitles")
    caps = metadata.get("capabilities") or {}
    if "aac" not in (caps.get("audio_codecs") or []) or "mp4" not in (caps.get("containers") or []):
        raise HTTPException(status_code=422, detail="Client does not advertise MP4/AAC support")
    source_path = _resolve_local(old.path)
    try:
        source = probe_media(source_path)
    except (ProbeError, OSError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    client = core._client_capabilities(core.ClientCapabilitiesRequest(**caps))
    if not native_timeline_supported(source) or not native_client_supported(source, client):
        raise HTTPException(status_code=422, detail="Full timeline requires client-compatible 8-bit H.264 or HEVC Main up to 1080p")

    job = get_or_prepare_native_copy(user_id, old.path, source_path, source)
    if job.status != "ready":
        return {"job": _public(job)}

    new_metadata = copy.deepcopy(metadata)
    new_metadata["native_copy_id"] = job.id
    new_metadata["target"] = {"container": "mp4",
                              "video_codec": "hevc" if source.video_codec in {"hevc", "h265"} else "h264",
                              "audio_codec": "aac" if source.has_audio else None}
    position = min(float(request.position), max(0.0, float(source.duration) - 0.5))
    session = core.session_store.create(
        user_id=user_id, path=old.path, mode=PlaybackMode.DIRECT_PLAY.value,
        duration=float(source.duration), position=position, quality="original",
        device_id=old.device_id, metadata=new_metadata,
    )
    session = core.session_store.update(session.id, user_id=user_id, state="ready") or session
    ticket = core.ticket_signer.issue(session_id=session.id, user_id=user_id)
    return {"job": _public(job), "session": session.to_dict(),
            "playback": core._playback_urls(session, ticket), "source_offset": 0,
            "ticket_expires_in": core.ticket_signer.ttl_seconds}
