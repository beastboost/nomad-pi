"""Compatibility facade for the Nomad 2.x playback routers."""

import sys
from urllib.parse import quote

from app.routers import debrid as _debrid_router_module
from app.routers import playback_core as _core
from app.routers.debrid_universal import router as _debrid_universal_router
from app.routers.debrid_manifest import router as _debrid_manifest_router
from app.services.debrid_lite import install_debrid_lite_search_policy
from app.services.download_queue_runtime import install_download_queue_runtime
from app.services import gallery_privacy as _gallery_privacy  # noqa: F401 - import applies idempotent privacy migration
from app.services.playback.appliance_runtime import (
    assert_source_readable,
    install_appliance_runtime,
)
from app.services.playback.cache_guard import install_playback_cache_guard
from app.services.playback.remux_stability import install_remux_stability
from app.services.playback.runtime_abr_policy import install_runtime_abr_policy

# Install low-resource runtime policy before feature routers instantiate their
# own managers or requests begin. The debrid router resolves search_torrentio
# dynamically from app.services.debrid, so installing its ranking overlay here
# also covers the already-imported router without duplicating legacy routes.
install_debrid_lite_search_policy()
install_download_queue_runtime()
install_appliance_runtime(_core)
install_playback_cache_guard()
install_remux_stability()
install_runtime_abr_policy()

# Universal search lives under the existing /api/debrid prefix. main.py imports
# the debrid module before this playback facade and only mounts it afterwards,
# so adding the child routers here is deterministic without another top-level
# app include or a second public prefix.
if not getattr(_debrid_router_module.router, "_nomad_universal_installed", False):
    _debrid_router_module.router.include_router(_debrid_universal_router)
    _debrid_router_module.router.include_router(_debrid_manifest_router)
    _debrid_router_module.router._nomad_universal_installed = True

from app.routers.playback_tracks import router as _tracks_router
from app.routers.playback_quality import router as _quality_router
from app.routers.playback_health import router as _health_router
from app.routers.playback_subtitles import router as _subtitle_router
from app.routers.playback_devices import router as _devices_router
from app.routers.playback_remote import router as _remote_router
from app.routers.playback_music import router as _music_router
from app.routers.playback_gallery import router as _gallery_router
from app.routers.playback_gallery_albums import router as _gallery_albums_router
from app.routers.playback_storage import router as _storage_router
from app.routers.playback_stream_keep import (
    manager as _stream_keep_manager,
    router as _stream_keep_router,
)
from app.routers.playback_stream_keep_control import router as _stream_keep_control_router
from app.routers.playback_offline import router as _offline_router
from app.routers.playback_intelligence import router as _intelligence_router
from app.routers.playback_profile_policy import router as _profile_policy_router
from app.routers.playback_reader import router as _reader_router
from app.routers.playback_watch_party import router as _watch_party_router
from app.routers.playback_abr import (
    abr_manager as _abr_manager,
    ensure_adaptive_session as _ensure_adaptive_session,
    router as _abr_router,
)
from app.services.playback.abr import ABRJobError
from app.services.playback.hls import HLSJobError
from app.services.playback.cedar_vod import vod_manager
from app.services.playback.lite_browser_policy import LiteBrowserPlaybackPlanner


_original_playback_urls = _core._playback_urls
_original_hls_stop = _core.hls_manager.stop
_original_hls_status = _core.hls_manager.status

# Nomad remains a small-appliance media server first. On sub-2 GiB systems the
# browser planner therefore prefers direct play and cheap stream-copy/audio-only
# conversion, and refuses automatic live video transcoding unless explicitly
# enabled. Pi and Radxa use this same planner; only the optional execution backend
# differs underneath it.
_core.planner = LiteBrowserPlaybackPlanner()


def _ensure_hls_with_selected_streams(session, fs_path=None):
    """Rebuild the correct HLS engine while preserving selected streams."""
    metadata = session.metadata or {}
    if metadata.get("abr"):
        try:
            return _ensure_adaptive_session(session, fs_path=fs_path)
        except ABRJobError as exc:
            raise HLSJobError(str(exc)) from exc

    source = metadata.get("source") or {}
    target = metadata.get("target") or {}
    caps = metadata.get("capabilities") or {}
    if fs_path is None:
        try:
            fs_path = _core.safe_fs_path_from_web_path(session.path)
        except Exception as exc:
            raise HLSJobError("Playback source is no longer available") from exc

    # Turn USB/filesystem EIO into one controlled playback failure before a new
    # FFmpeg/GStreamer process is spawned. This is particularly important for
    # seek/restart paths, which otherwise can repeatedly touch a dead drive.
    try:
        assert_source_readable(fs_path)
    except Exception as exc:
        detail = getattr(exc, "detail", None) or str(exc)
        raise HLSJobError(str(detail)) from exc

    if metadata.get("cedar_vod"):
        with _core.hls_manager._lock:
            if any(job.process and job.process.poll() is None
                   for job in _core.hls_manager._jobs.values()):
                raise HLSJobError("Playback converter busy; close the other player")
        try:
            vod_manager.start(session.id,fs_path,caps)
        except Exception as exc:
            raise HLSJobError(str(exc)) from exc
        return None

    if vod_manager.ids():
        raise HLSJobError("Finite video converter busy; close the other player")
    burn_subtitle = metadata.get("burn_subtitle")
    _core.hls_manager.ensure_job(
        session_id=session.id,
        source_path=fs_path,
        mode=session.mode,
        target_video_codec=target.get("video_codec"),
        target_audio_codec=target.get("audio_codec"),
        audio_stream_index=session.audio_track,
        subtitle_stream_index=(session.subtitle_track if burn_subtitle else None),
        source_video_codec=source.get("video_codec"),
        compatibility_ts="aac" in (caps.get("audio_codecs") or []),
        source_width=source.get("width"),
        source_height=source.get("height"),
        max_width=caps.get("max_width"),
        max_height=caps.get("max_height"),
        max_bitrate=caps.get("max_bitrate"),
        start_position=session.position,
    )
    return _core.hls_manager.wait_until_ready(session.id)


def _playback_urls_with_adaptive(session, ticket: str) -> dict:
    if (session.metadata or {}).get("abr"):
        return {
            "type": "hls",
            "adaptive": True,
            "url": f"/api/playback/abr/{session.id}/master.m3u8?ticket={quote(ticket, safe='')}",
        }
    return _original_playback_urls(session, ticket)


def _stop_all_hls(session_id: str, *, remove_cache: bool = False) -> None:
    vod_manager.stop(session_id)
    _original_hls_stop(session_id, remove_cache=remove_cache)
    _abr_manager.stop(session_id, remove_cache=remove_cache)


def _status_all_hls(session_id: str) -> dict:
    session = _core.session_store.get(session_id)
    if session and (session.metadata or {}).get("cedar_vod"):
        return vod_manager.status(session_id)
    if session and (session.metadata or {}).get("abr"):
        return {"adaptive": True, **_abr_manager.status(session_id)}
    return _original_hls_status(session_id)


_core._ensure_hls = _ensure_hls_with_selected_streams
_core._playback_urls = _playback_urls_with_adaptive
_core.hls_manager.stop = _stop_all_hls
_core.hls_manager.status = _status_all_hls

# Keep the core router stable while feature routers remain independently
# testable and small. All of these endpoints live below /api/playback.
for _router in (
    _tracks_router,
    _quality_router,
    _health_router,
    _subtitle_router,
    _abr_router,
    _devices_router,
    _remote_router,
    _music_router,
    _gallery_router,
    _gallery_albums_router,
    _storage_router,
    _stream_keep_router,
    _stream_keep_control_router,
    _offline_router,
    _intelligence_router,
    _profile_policy_router,
    _reader_router,
    _watch_party_router,
):
    _core.router.include_router(_router)

# Reattach any interrupted Stream + Keep local copies after process startup.
# The worker keeps its stable .part file and resumes with HTTP Range where the
# debrid host supports it; this call is intentionally non-blocking.
_stream_keep_manager.schedule_recovery()

# Preserve imports such as ``from app.routers import playback`` while keeping
# the main playback implementation and optional controls modular.
sys.modules[__name__] = _core
