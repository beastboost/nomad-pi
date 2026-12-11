from pathlib import Path

import pytest

from app.services.playback.encoders import (
    _parse_encoders,
    is_hardware_encoder,
    video_encoder_args,
    video_encoder_candidates,
)
from app.services.playback.hls import HLSJobError, build_hls_command


def _arg_after(cmd, flag):
    return cmd[cmd.index(flag) + 1]


def test_parse_ffmpeg_encoder_listing():
    text = """
 V..... libx264              libx264 H.264 / AVC
 V..... h264_v4l2m2m        V4L2 mem2mem H.264 encoder wrapper
 A..... aac                  AAC (Advanced Audio Coding)
"""
    found = _parse_encoders(text)
    assert {"libx264", "h264_v4l2m2m", "aac"} <= found


def test_auto_prefers_sbc_hardware_then_software():
    available = {"h264_v4l2m2m", "libx264"}
    assert video_encoder_candidates("h264", available=available, policy="auto") == [
        "h264_v4l2m2m",
        "libx264",
    ]


def test_auto_accepts_ffmpeg_openmax_then_software():
    available = {"h264_omx", "libx264"}
    assert video_encoder_candidates("h264", available=available, policy="auto") == [
        "h264_omx",
        "libx264",
    ]
    assert is_hardware_encoder("h264_omx") is True


def test_a733_prefers_openmax_over_generic_v4l2_then_software():
    available = {"h264_v4l2m2m", "h264_omx", "libx264"}
    assert video_encoder_candidates(
        "h264", available=available, policy="auto", model="Radxa Cubie A7Z A733"
    ) == ["h264_omx", "libx264"]


def test_hardware_policy_off_forces_software_candidate():
    available = {"h264_v4l2m2m", "libx264"}
    assert video_encoder_candidates("h264", available=available, policy="off") == ["libx264"]


def test_hardware_force_requires_detected_supported_encoder():
    assert video_encoder_candidates("h264", available={"libx264"}, policy="force") == []


def test_hardware_rate_control_uses_bitrate():
    args = video_encoder_args("h264_v4l2m2m", max_bitrate=4_000_000)
    assert _arg_after(args, "-b:v") == "4000000"
    assert _arg_after(args, "-maxrate") == "4000000"
    assert is_hardware_encoder("h264_v4l2m2m") is True


def test_openmax_rate_control_uses_bitrate():
    args = video_encoder_args("h264_omx", max_bitrate=4_000_000)
    assert _arg_after(args, "-b:v") == "4000000"


def test_pgs_burn_command_overlays_before_scaling(tmp_path):
    cmd = build_hls_command(
        source_path="movie.mkv",
        output_dir=Path(tmp_path),
        mode="transcode_video",
        target_video_codec="h264",
        target_audio_codec="aac",
        subtitle_stream_index=5,
        video_encoder_override="libx264",
        source_width=3840,
        source_height=2160,
        max_width=1280,
        max_height=720,
    )
    graph = _arg_after(cmd, "-filter_complex")
    assert "[0:v:0][0:5]overlay[vsub]" in graph
    assert "[vsub]scale=1280:720[vout]" in graph
    assert _arg_after(cmd, "-map") == "[vout]"
    assert _arg_after(cmd, "-c:v") == "libx264"
    assert _arg_after(cmd, "-pix_fmt") == "yuv420p"


def test_h264_transcode_forces_8bit_yuv420p(tmp_path):
    cmd = build_hls_command(
        source_path="main10.mkv",
        output_dir=Path(tmp_path),
        mode="transcode_video",
        target_video_codec="h264",
        target_audio_codec="aac",
        video_encoder_override="libx264",
    )
    assert _arg_after(cmd, "-pix_fmt") == "yuv420p"


def test_hevc_remux_uses_apple_hvc1_sample_entry(tmp_path):
    cmd = build_hls_command(
        source_path="movie.mkv",
        output_dir=Path(tmp_path),
        mode="remux",
        target_video_codec=None,
        target_audio_codec=None,
        source_video_codec="hevc",
    )
    assert _arg_after(cmd, "-tag:v") == "hvc1"
    assert _arg_after(cmd, "-c:v") == "copy"


def test_image_subtitle_cannot_be_burned_without_video_transcode(tmp_path):
    with pytest.raises(HLSJobError):
        build_hls_command(
            source_path="movie.mkv",
            output_dir=Path(tmp_path),
            mode="remux",
            target_video_codec=None,
            target_audio_codec=None,
            subtitle_stream_index=4,
        )


def test_local_h264_ts_keeps_video_and_downmixes(monkeypatch, tmp_path):
    monkeypatch.delenv("NOMAD_LOCAL_H264_TS", raising=False)
    source = tmp_path / "movie.mkv"
    source.touch()
    cmd = build_hls_command(source_path=str(source), output_dir=tmp_path,
                            mode="remux", target_video_codec=None,
                            target_audio_codec=None, source_video_codec="h264", compatibility_ts=True)
    assert _arg_after(cmd, "-hls_segment_type") == "mpegts"
    assert _arg_after(cmd, "-c:v") == "copy"
    assert _arg_after(cmd, "-c:a") == "aac"
    assert _arg_after(cmd, "-ac") == "2"
    assert "-hls_fmp4_init_filename" not in cmd
    monkeypatch.setenv("NOMAD_LOCAL_H264_TS", "0")
    cmd = build_hls_command(source_path=str(source), output_dir=tmp_path,
                            mode="remux", target_video_codec=None,
                            target_audio_codec=None, source_video_codec="h264", compatibility_ts=True)
    assert _arg_after(cmd, "-hls_segment_type") == "fmp4"


def test_remote_h264_keeps_fmp4(tmp_path):
    cmd = build_hls_command(source_path="https://example.invalid/movie.mkv", output_dir=tmp_path,
                            mode="remux", target_video_codec=None,
                            target_audio_codec=None, source_video_codec="h264", compatibility_ts=True)
    assert _arg_after(cmd, "-hls_segment_type") == "fmp4"


def test_unflagged_local_cache_keeps_fmp4(tmp_path):
    source = tmp_path / "remote-cache.mkv"
    source.touch()
    cmd = build_hls_command(source_path=str(source), output_dir=tmp_path,
                            mode="remux", target_video_codec=None,
                            target_audio_codec=None, source_video_codec="h264")
    assert _arg_after(cmd, "-hls_segment_type") == "fmp4"


def test_hardware_fallback_reaps_previous_process(tmp_path):
    from app.services.playback.hls import HLSManager, HLSJob
    from unittest.mock import Mock
    manager = HLSManager(root=str(tmp_path))
    process = Mock()
    process.poll.return_value = None
    job = HLSJob("test", "movie.mkv", tmp_path, process, tmp_path / "ffmpeg.log",
                 fallback_encoder="libx264", fallback_cmd=["ffmpeg"])
    manager._jobs["test"] = job
    replacement = Mock()
    def spawn(*args, **kwargs):
        process.terminate.assert_called_once()
        process.wait.assert_called_once()
        return replacement
    manager._spawn = spawn
    assert manager._try_fallback(job)
    assert job.process is replacement


def test_cedar_uses_verified_hardware_without_enabling_global_transcodes(monkeypatch):
    from app.services.playback import lite_browser_policy as policy
    from app.services.playback.planner import MediaProbe, ClientCapabilities, PlaybackMode
    monkeypatch.setenv("NOMAD_LITE_PLAYBACK", "1")
    monkeypatch.setenv("NOMAD_LIVE_VIDEO_TRANSCODE", "0")
    monkeypatch.setattr(policy, "cedar_available", lambda: True)
    source = MediaProbe(container="mkv", video_codec="hevc", audio_codec="aac", width=1918, height=802)
    caps = ClientCapabilities.from_values(containers=["mp4"], video_codecs=["h264", "hevc"], audio_codecs=["aac"])
    plan = policy.LiteBrowserPlaybackPlanner().plan(source, caps)
    assert plan.mode == PlaybackMode.TRANSCODE_VIDEO
    assert plan.target_video_codec == "h264"
    monkeypatch.setattr(policy, "cedar_available", lambda: False)
    assert policy.LiteBrowserPlaybackPlanner().plan(source, caps).mode == PlaybackMode.UNSUPPORTED

def test_verified_cedar_does_not_override_compatible_mp4(monkeypatch):
    from app.services.playback import lite_browser_policy as policy
    from app.services.playback.planner import MediaProbe, ClientCapabilities, PlaybackMode
    monkeypatch.setattr(policy, "cedar_available", lambda: True)
    source = MediaProbe(container="mp4", video_codec="h264", audio_codec="aac",
                        width=1920, height=800, pixel_format="yuv420p", video_profile="High")
    caps = ClientCapabilities.from_values(containers=["mp4"], video_codecs=["h264"], audio_codecs=["aac"])
    assert policy.LiteBrowserPlaybackPlanner().plan(source, caps).mode == PlaybackMode.DIRECT_PLAY


def test_idle_cedar_session_expiration_is_conditional(tmp_path):
    from app.services.playback.store import PlaybackSessionStore
    from datetime import datetime, timedelta, timezone
    store = PlaybackSessionStore(db_path=str(tmp_path/"sessions.db"))
    session = store.create(user_id=1,path="/movie.mkv",mode="transcode_video")
    now = datetime.now(timezone.utc)
    assert not store.expire_if_idle(session.id,(now-timedelta(seconds=90)).isoformat())
    assert store.expire_if_idle(session.id,(now+timedelta(seconds=1)).isoformat())
    assert store.update(session.id,state="playing").state == "stopped"
