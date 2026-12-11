"""Nomad Pi 2.x playback API: planning, sessions, tickets and HLS."""

from __future__ import annotations

import mimetypes
import logging
from datetime import datetime, timedelta, timezone
import os
import re
from pathlib import Path
from typing import List, Optional, Tuple
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from app.routers.auth import get_current_user_id
from app.routers.media import safe_fs_path_from_web_path
from app.services.profile_policy import profile_policy_guard
from app.services.playback import ClientCapabilities, PlaybackMode, PlaybackPlanner
from app.services.playback.hls import HLSJobError, HLSManager
from app.services.playback.planner import PlaybackPlan
from app.services.playback.probe import ProbeError, probe_media
from app.services.playback.store import PlaybackSession, PlaybackSessionStore
from app.services.playback.tickets import StreamTicketSigner, TicketError
from app.services.playback.cedar_vod import vod_manager, enabled as cedar_vod_enabled


router = APIRouter(prefix="/api/playback", tags=["playback"])
planner = PlaybackPlanner()
session_store = PlaybackSessionStore()
ticket_signer = StreamTicketSigner()
hls_manager = HLSManager()


class ClientCapabilitiesRequest(BaseModel):
    containers: List[str] = Field(default_factory=list)
    video_codecs: List[str] = Field(default_factory=list)
    audio_codecs: List[str] = Field(default_factory=list)
    subtitle_formats: List[str] = Field(default_factory=list)
    max_width: Optional[int] = Field(default=None, gt=0)
    max_height: Optional[int] = Field(default=None, gt=0)
    max_bitrate: Optional[int] = Field(default=None, gt=0)


class PlaybackPlanRequest(BaseModel):
    path: str
    capabilities: ClientCapabilitiesRequest


class PlaybackStartRequest(PlaybackPlanRequest):
    device_id: Optional[str] = Field(default=None, max_length=200)
    quality: Optional[str] = Field(default="auto", max_length=32)
    position: float = Field(default=0, ge=0)
    audio_track: Optional[int] = Field(default=None, ge=0)
    subtitle_track: Optional[int] = Field(default=None, ge=0)
    # Native-browser clients can ask for a real finite timeline before playback.
    prefer_seekable: bool = False


class PlaybackHeartbeatRequest(BaseModel):
    position: Optional[float] = Field(default=None, ge=0)
    duration: Optional[float] = Field(default=None, ge=0)
    state: Optional[str] = Field(default=None, max_length=32)


class PlaybackSeekRequest(BaseModel):
    position: float = Field(ge=0)


def _client_capabilities(caps: ClientCapabilitiesRequest) -> ClientCapabilities:
    return ClientCapabilities.from_values(
        containers=caps.containers,
        video_codecs=caps.video_codecs,
        audio_codecs=caps.audio_codecs,
        subtitle_formats=caps.subtitle_formats,
        max_width=caps.max_width,
        max_height=caps.max_height,
        max_bitrate=caps.max_bitrate,
    )


def _resolve_and_probe(web_path: str):
    try:
        fs_path = safe_fs_path_from_web_path(web_path)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid media path")
    if not os.path.isfile(fs_path):
        raise HTTPException(status_code=404, detail="Media file not found")
    try:
        source = probe_media(fs_path)
    except ProbeError as exc:
        message = str(exc)
        status_code = 503 if "not installed" in message else 422
        raise HTTPException(status_code=status_code, detail=message)
    return fs_path, source


def _plan_dict(source, plan) -> dict:
    return {
        "mode": plan.mode.value,
        "requires_ffmpeg": plan.requires_ffmpeg,
        "reasons": list(plan.reasons),
        "source": {
            "container": source.container,
            "video_codec": source.video_codec,
            "audio_codec": source.audio_codec,
            "width": source.width,
            "height": source.height,
            "bitrate": source.bitrate,
            "duration": source.duration,
        },
        "target": {
            "container": plan.target_container,
            "video_codec": plan.target_video_codec,
            "audio_codec": plan.target_audio_codec,
        },
    }


def _metadata_for_session(source, plan, caps: ClientCapabilitiesRequest) -> dict:
    return {
        "source": {
            "container": source.container,
            "video_codec": source.video_codec,
            "audio_codec": source.audio_codec,
            "width": source.width,
            "height": source.height,
            "bitrate": source.bitrate,
            "duration": source.duration,
        },
        "target": {
            "container": plan.target_container,
            "video_codec": plan.target_video_codec,
            "audio_codec": plan.target_audio_codec,
        },
        "capabilities": caps.dict(),
        "reasons": list(plan.reasons),
    }


def _playback_urls(session: PlaybackSession, ticket: str) -> dict:
    escaped = quote(ticket, safe="")
    if (session.metadata or {}).get("cedar_vod"):
        return {"type":"hls","finite":True,
                "url":f"/api/playback/vod/{session.id}/master.m3u8?ticket={escaped}"}
    if session.mode == PlaybackMode.DIRECT_PLAY.value:
        return {
            "type": "direct",
            "url": f"/api/playback/stream/{session.id}?ticket={escaped}",
        }
    return {
        "type": "hls",
        "url": f"/api/playback/hls/{session.id}/index.m3u8?ticket={escaped}",
    }


def is_cedar_session(session):
    return bool(session and "Verified CedarC H.264 hardware encoder available"
                in (session.metadata or {}).get("reasons", []))


def reap_cedar_sessions(*, shutdown=False, idle_seconds=90):
    """Reap only the experimental Cedar jobs, not unrelated playback."""
    cutoff = (datetime.now(timezone.utc)-timedelta(seconds=idle_seconds)).isoformat()
    with hls_manager._lock:
        ids = [sid for sid, job in hls_manager._jobs.items()
               if job.encoder == "cedar:h264"]
    ids = set(ids).union(vod_manager.ids())
    for sid in ids:
        try:
            session = session_store.get(sid)
            if shutdown or session is None or session.state in {"stopped", "failed"}:
                if session is not None and shutdown:
                    session_store.update(sid, state="stopped")
            elif not session_store.expire_if_idle(sid, cutoff):
                continue
            hls_manager.stop(sid, remove_cache=True)
            logging.getLogger(__name__).info("Released Cedar playback session %s", sid)
        except Exception:
            logging.getLogger(__name__).exception("Cedar session cleanup failed: %s", sid)


def _require_ticket_session(session_id: str, ticket: str) -> PlaybackSession:
    if not ticket:
        raise HTTPException(status_code=401, detail="Stream ticket required")
    try:
        payload = ticket_signer.verify(ticket, session_id=session_id)
    except TicketError as exc:
        raise HTTPException(status_code=401, detail=str(exc))
    session = session_store.get(session_id, user_id=int(payload["uid"]))
    if not session:
        raise HTTPException(status_code=404, detail="Playback session not found")
    if session.state in {"stopped", "failed"}:
        raise HTTPException(status_code=410, detail="Playback session has ended")
    # Media retries may continue after the browser closes. Only control
    # heartbeats renew the Cedar lease; ordinary media GETs cannot keep it alive.
    if is_cedar_session(session):
        updated = session_store.get(session.id, user_id=session.user_id)
    else:
        updated = session_store.update(session.id, user_id=session.user_id, touch=True)
    if not updated or updated.state in {"stopped", "failed"}:
        raise HTTPException(status_code=410, detail="Playback session has ended")
    return updated


def _ensure_hls(session: PlaybackSession, fs_path: Optional[str] = None) -> Path:
    metadata = session.metadata or {}
    source = metadata.get("source") or {}
    target = metadata.get("target") or {}
    caps = metadata.get("capabilities") or {}
    if fs_path is None:
        try:
            fs_path = safe_fs_path_from_web_path(session.path)
        except Exception as exc:
            raise HLSJobError("Playback source is no longer available") from exc
    if not os.path.isfile(fs_path):
        raise HLSJobError("Playback source is no longer available")

    hls_manager.ensure_job(
        session_id=session.id,
        source_path=fs_path,
        mode=session.mode,
        target_video_codec=target.get("video_codec"),
        target_audio_codec=target.get("audio_codec"),
        source_video_codec=source.get("video_codec"),
        compatibility_ts="aac" in (caps.get("audio_codecs") or []),
        source_width=source.get("width"),
        source_height=source.get("height"),
        max_width=caps.get("max_width"),
        max_height=caps.get("max_height"),
        max_bitrate=caps.get("max_bitrate"),
        start_position=session.position,
    )
    return hls_manager.wait_until_ready(session.id)


@router.post("/plan")
def create_playback_plan(
    request: PlaybackPlanRequest,
    user_id: int = Depends(get_current_user_id),
    _policy=Depends(profile_policy_guard),
):
    """Inspect a local source and return the cheapest viable playback mode."""
    _, source = _resolve_and_probe(request.path)
    plan = planner.plan(source, _client_capabilities(request.capabilities))
    return _plan_dict(source, plan)


@router.post("/start")
def start_playback(
    request: PlaybackStartRequest,
    user_id: int = Depends(get_current_user_id),
    _policy=Depends(profile_policy_guard),
):
    """Create a persistent playback session and return a playable URL."""
    fs_path, source = _resolve_and_probe(request.path)
    caps = _client_capabilities(request.capabilities)
    plan = planner.plan(source, caps)
    metadata = _metadata_for_session(source, plan, request.capabilities)
    if (request.prefer_seekable
            and request.audio_track is None and request.subtitle_track is None
            and (request.quality or "auto") in {"auto", "original"}
            and plan.mode != PlaybackMode.DIRECT_PLAY
            and not (plan.mode == PlaybackMode.TRANSCODE_VIDEO
                     and "Verified CedarC H.264 hardware encoder available" in plan.reasons)
            and not (_policy and _policy.get("enabled")
                     and not _policy.get("allow_offline_sync", True))):
        from app.routers.playback_offline import get_or_prepare_native_copy
        from app.services.offline_sync import native_timeline_supported, native_client_supported
        from app.services.playback.compat import BrowserPlaybackPlanner
        # The lite planner rejects live HEVC HLS even when video copy is
        # sufficient. A completed MP4 is not a live transcode: consult the
        # ordinary browser planner ONLY for this finite, copy-only path.
        copy_plan = BrowserPlaybackPlanner().plan(source, caps)
        if (copy_plan.mode in {PlaybackMode.REMUX, PlaybackMode.TRANSCODE_AUDIO}
                and native_timeline_supported(source)
                and native_client_supported(source, caps)):
            job = get_or_prepare_native_copy(user_id, request.path, fs_path, source)
            if job.status != "ready":
                # Do not spawn an EVENT HLS stream while preparing the MP4.
                # A separate status poll waits until the copy is complete.
                return {"preparation": {"id": job.id, "status": job.status,
                                        "progress": job.progress, "error": job.error}}
            plan = PlaybackPlan(
                mode=PlaybackMode.DIRECT_PLAY,
                reasons=("Prepared finite MP4 timeline for native seeking",),
                target_container="mp4",
                target_video_codec="hevc" if source.video_codec in {"hevc", "h265"} else "h264",
                target_audio_codec="aac" if source.has_audio else None,
            )
            metadata = _metadata_for_session(source, plan, request.capabilities)
            metadata["native_copy_id"] = job.id

    if plan.mode == PlaybackMode.UNSUPPORTED:
        raise HTTPException(status_code=422, detail={
            "message": "No viable playback path for this client",
            "reasons": list(plan.reasons),
        })

    # Recover expired converter capacity before admitting a new video job.
    if plan.mode == PlaybackMode.TRANSCODE_VIDEO:
        reap_cedar_sessions()
    if (cedar_vod_enabled() and request.prefer_seekable
            and plan.mode == PlaybackMode.TRANSCODE_VIDEO
            and "Verified CedarC H.264 hardware encoder available" in plan.reasons
            and source.audio_codec == "aac" and source.pixel_format == "yuv420p"
            and request.audio_track is None and request.subtitle_track is None
            and (request.quality or "auto") in {"auto","original"}):
        metadata["cedar_vod"] = True
    session = session_store.create(
        user_id=user_id,
        path=request.path,
        mode=plan.mode.value,
        duration=float(source.duration or 0),
        position=request.position,
        audio_track=request.audio_track,
        subtitle_track=request.subtitle_track,
        quality=request.quality or "auto",
        device_id=request.device_id,
        metadata=metadata,
    )

    try:
        if plan.mode == PlaybackMode.DIRECT_PLAY:
            session = session_store.update(session.id, user_id=user_id, state="ready") or session
        else:
            session_store.update(session.id, user_id=user_id, state="preparing")
            _ensure_hls(session, fs_path=fs_path)
            session = session_store.update(session.id, user_id=user_id, state="ready") or session
            if session.state in {"stopped", "failed"}:
                hls_manager.stop(session.id, remove_cache=True)
                raise HLSJobError("Playback session ended during preparation")
    except HLSJobError as exc:
        session_store.update(session.id, user_id=user_id, state="failed")
        hls_manager.stop(session.id, remove_cache=True)
        raise HTTPException(status_code=503, detail=f"Playback preparation failed: {exc}")

    ticket = ticket_signer.issue(session_id=session.id, user_id=user_id)
    return {
        "session": session.to_dict(),
        "plan": _plan_dict(source, plan),
        "playback": _playback_urls(session, ticket),
        "ticket_expires_in": ticket_signer.ttl_seconds,
    }


@router.get("/sessions")
def list_playback_sessions(
    limit: int = Query(default=50, ge=1, le=200),
    user_id: int = Depends(get_current_user_id),
):
    return {"sessions": [item.to_dict() for item in session_store.list_for_user(user_id, limit)]}


@router.get("/sessions/{session_id}")
def get_playback_session(session_id: str, user_id: int = Depends(get_current_user_id)):
    session = session_store.get(session_id, user_id=user_id)
    if not session:
        raise HTTPException(status_code=404, detail="Playback session not found")
    data = session.to_dict()
    if session.mode != PlaybackMode.DIRECT_PLAY.value:
        data["hls"] = hls_manager.status(session.id)
    return data


@router.post("/sessions/{session_id}/heartbeat")
def playback_heartbeat(
    session_id: str,
    request: PlaybackHeartbeatRequest,
    user_id: int = Depends(get_current_user_id),
):
    session = session_store.get(session_id, user_id=user_id)
    if not session:
        raise HTTPException(status_code=404, detail="Playback session not found")
    if session.state in {"stopped", "failed"}:
        raise HTTPException(status_code=410, detail="Playback session has ended")
    updated = session_store.update(
        session_id,
        user_id=user_id,
        state=request.state,
        position=request.position,
        duration=request.duration,
        touch=True,
    )
    if updated and updated.state in {"stopped", "failed"}:
        if request.state in {"stopped", "failed"}:
            hls_manager.stop(session_id, remove_cache=True)
        raise HTTPException(status_code=410, detail="Playback session has ended")
    ticket = ticket_signer.issue(session_id=session_id, user_id=user_id)
    return {
        "session": updated.to_dict() if updated else session.to_dict(),
        "ticket": ticket,
        "ticket_expires_in": ticket_signer.ttl_seconds,
    }


@router.post("/sessions/{session_id}/seek")
def seek_playback_session(
    session_id: str,
    request: PlaybackSeekRequest,
    user_id: int = Depends(get_current_user_id),
):
    """Seek to an absolute source timestamp.

    Direct-play clients can seek the original file themselves. HLS sessions
    restart their active media backend at the requested timestamp, avoiding a
    long transcode from the beginning on low-power SBCs.
    """
    session = session_store.get(session_id, user_id=user_id)
    if not session or session.state in {"stopped", "failed"}:
        raise HTTPException(status_code=404, detail="Active playback session not found")

    target = float(request.position)
    if session.mode == PlaybackMode.DIRECT_PLAY.value or (session.metadata or {}).get('cedar_vod'):
        updated = session_store.update(
            session_id, user_id=user_id, position=target, state="ready"
        ) or session
    else:
        hls_manager.stop(session_id, remove_cache=True)
        updated = session_store.update(
            session_id, user_id=user_id, position=target, state="preparing"
        ) or session
        if updated.state in {"stopped", "failed"}:
            raise HTTPException(status_code=410, detail="Playback session has ended")
        try:
            _ensure_hls(updated)
        except HLSJobError as exc:
            session_store.update(session_id, user_id=user_id, state="failed")
            hls_manager.stop(session_id, remove_cache=True)
            raise HTTPException(status_code=503, detail=f"Seek failed: {exc}")
        updated = session_store.update(
            session_id, user_id=user_id, state="ready"
        ) or updated
        if updated.state in {"stopped", "failed"}:
            hls_manager.stop(session_id, remove_cache=True)
            raise HTTPException(status_code=410, detail="Playback session has ended")

    ticket = ticket_signer.issue(session_id=session_id, user_id=user_id)
    return {
        "session": updated.to_dict(),
        "playback": _playback_urls(updated, ticket),
        "source_offset": target if updated.mode != PlaybackMode.DIRECT_PLAY.value and not (updated.metadata or {}).get("cedar_vod") else 0,
        "ticket_expires_in": ticket_signer.ttl_seconds,
    }


@router.post("/sessions/{session_id}/ticket")
def refresh_stream_ticket(session_id: str, user_id: int = Depends(get_current_user_id)):
    session = session_store.get(session_id, user_id=user_id)
    if not session or session.state == "stopped":
        raise HTTPException(status_code=404, detail="Active playback session not found")
    return {
        "ticket": ticket_signer.issue(session_id=session_id, user_id=user_id),
        "expires_in": ticket_signer.ttl_seconds,
    }


@router.delete("/sessions/{session_id}")
def stop_playback_session(session_id: str, user_id: int = Depends(get_current_user_id)):
    session = session_store.get(session_id, user_id=user_id)
    if not session:
        raise HTTPException(status_code=404, detail="Playback session not found")
    updated = session_store.update(session_id, user_id=user_id, state="stopped")
    hls_manager.stop(session_id, remove_cache=True)
    return {"status": "stopped", "session": updated.to_dict() if updated else session.to_dict()}


def parse_byte_range(value: Optional[str], size: int) -> Optional[Tuple[int, int]]:
    """Parse one RFC 7233 byte range. Multiple ranges are intentionally rejected."""
    if not value:
        return None
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", value.strip())
    if not match:
        raise ValueError("Invalid Range header")
    start_raw, end_raw = match.groups()
    if not start_raw and not end_raw:
        raise ValueError("Invalid Range header")
    if not start_raw:
        suffix = int(end_raw)
        if suffix <= 0:
            raise ValueError("Invalid Range header")
        start = max(0, size - suffix)
        end = size - 1
    else:
        start = int(start_raw)
        end = int(end_raw) if end_raw else size - 1
        if start >= size or end < start:
            raise ValueError("Range not satisfiable")
        end = min(end, size - 1)
    return start, end


def _file_chunks(path: str, start: int, length: int, chunk_size: int = 1024 * 1024):
    remaining = length
    with open(path, "rb") as handle:
        handle.seek(start)
        while remaining > 0:
            chunk = handle.read(min(chunk_size, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk


@router.get("/stream/{session_id}")
def stream_direct_media(session_id: str, request: Request, ticket: str = Query(...)):
    session = _require_ticket_session(session_id, ticket)
    if session.mode != PlaybackMode.DIRECT_PLAY.value:
        raise HTTPException(status_code=409, detail="This session uses HLS playback")
    try:
        fs_path = safe_fs_path_from_web_path(session.path)
    except Exception:
        raise HTTPException(status_code=404, detail="Playback source not found")
    if not os.path.isfile(fs_path):
        raise HTTPException(status_code=404, detail="Playback source not found")

    if (session.metadata or {}).get("native_copy_id"):
        # Resolve the user-scoped prepared copy, never a client-supplied path.
        from app.routers.playback_offline import resolve_native_timeline
        fs_path = resolve_native_timeline(session, fs_path)

    size = os.path.getsize(fs_path)
    media_type = mimetypes.guess_type(fs_path)[0] or "application/octet-stream"
    try:
        byte_range = parse_byte_range(request.headers.get("range"), size)
    except ValueError:
        return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})

    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "private, no-store",
    }
    if byte_range is None:
        return FileResponse(fs_path, media_type=media_type, headers=headers)

    start, end = byte_range
    length = end - start + 1
    headers.update({
        "Content-Range": f"bytes {start}-{end}/{size}",
        "Content-Length": str(length),
    })
    return StreamingResponse(
        _file_chunks(fs_path, start, length),
        status_code=206,
        media_type=media_type,
        headers=headers,
    )


def _ticketed_playlist(content: str, ticket: str) -> str:
    """Re-sign every URI in an HLS playlist with the caller's stream ticket.

    Segments and init maps are fetched by the player as separate requests, so
    each one has to carry the ticket that authorised the playlist. This lived
    inline in hls_playlist() while playback_abr and playback_stream_keep both
    called core._ticketed_playlist(), which did not exist — every adaptive and
    Stream + Keep playlist raised AttributeError instead of serving.
    """
    escaped = quote(ticket, safe="")
    lines = []
    for line in content.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            lines.append(f"{stripped}?ticket={escaped}")
        elif stripped.startswith(("#EXT-X-MAP:", "#EXT-X-MEDIA:")) and 'URI="' in stripped:
            lines.append(re.sub(r'URI="([^"]+)"', rf'URI="\1?ticket={escaped}"', line))
        else:
            lines.append(line)
    return "\n".join(lines) + "\n"


def _existing_hls_playlist(session):
    # Cedar workers belong to the start/seek control path only.
    # Late media requests cannot resurrect them.
    if "Verified CedarC H.264 hardware encoder available" in (session.metadata or {}).get("reasons", []):
        path = hls_manager.playlist_path(session.id)
        if not path.is_file():
            raise HLSJobError("Transcoded playlist unavailable; reopen playback")
        return path
    return _ensure_hls(session)


@router.get("/hls/{session_id}/index.m3u8")
def hls_playlist(session_id: str, ticket: str = Query(...)):
    session = _require_ticket_session(session_id, ticket)
    if session.mode == PlaybackMode.DIRECT_PLAY.value:
        raise HTTPException(status_code=409, detail="This session does not use HLS")
    try:
        playlist = _existing_hls_playlist(session)
    except HLSJobError as exc:
        raise HTTPException(status_code=503, detail=f"HLS unavailable: {exc}")
    content = playlist.read_text(encoding="utf-8")
    return Response(
        _ticketed_playlist(content, ticket),
        media_type="application/vnd.apple.mpegurl",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/hls/{session_id}/{asset_name}")
def hls_asset(session_id: str, asset_name: str, ticket: str = Query(...)):
    session = _require_ticket_session(session_id, ticket)
    if not re.fullmatch(r"(?:init\.mp4|segment_\d+\.(?:m4s|ts))", asset_name):
        raise HTTPException(status_code=404, detail="HLS asset not found")
    try:
        _existing_hls_playlist(session)
    except HLSJobError as exc:
        raise HTTPException(status_code=503, detail=f"HLS unavailable: {exc}")
    path = hls_manager.session_dir(session_id) / asset_name
    if not path.is_file():
        raise HTTPException(status_code=404, detail="HLS asset not ready")
    if asset_name == "init.mp4":
        media_type = "video/mp4"
    elif asset_name.endswith(".ts"):
        media_type = "video/mp2t"
    else:
        media_type = "video/iso.segment"
    return FileResponse(path, media_type=media_type, headers={"Cache-Control": "private, max-age=60"})



@router.api_route("/vod/{session_id}/{asset:path}", methods=["GET","HEAD"])
def cedar_vod_asset(session_id: str, asset: str, request: Request, ticket: str = Query(...)):
    session = _require_ticket_session(session_id,ticket)
    if not (session.metadata or {}).get("cedar_vod"):
        raise HTTPException(status_code=409,detail="Not a finite video session")
    try:
        data,mime=vod_manager.read(session_id,asset)
    except FileNotFoundError:
        raise HTTPException(status_code=404,detail="Finite video asset not found")
    except HLSJobError as exc:
        raise HTTPException(status_code=503,detail=str(exc))
    if asset.endswith(".m3u8"):
        data=_ticketed_playlist(data.decode("utf-8"),ticket).encode()
    headers={"Cache-Control":"private, no-store","Accept-Ranges":"bytes"}
    size=len(data)
    try:
        bounds=parse_byte_range(request.headers.get("range"),size)
    except ValueError:
        return Response(status_code=416,headers={"Content-Range":f"bytes */{size}"})
    status=200
    if bounds is not None:
        start,end=bounds
        data=data[start:end+1]
        headers["Content-Range"]=f"bytes {start}-{end}/{size}"
        status=206
    headers["Content-Length"]=str(len(data))
    return Response(data if request.method=="GET" else b"",status_code=status,media_type=mime,headers=headers)
