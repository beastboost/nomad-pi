from pathlib import Path

from app.services.offline_sync import OfflineSyncManager, OfflineSyncStore, QUALITY
from app.services.playback.planner import MediaProbe


def test_offline_store_persists_and_is_user_scoped(tmp_path):
    db = str(tmp_path / "offline.db")
    first = OfflineSyncStore(db_path=db)
    job = first.create(
        user_id=4,
        source_path="/data/movies/Test.mkv",
        source_fs_path=str(tmp_path / "Test.mkv"),
        quality="720p",
        metadata={"source_name": "Test.mkv"},
    )
    first.update(job.id, user_id=4, status="running", progress=25.5, duration=120.0)

    # A fresh store represents a service restart; in-flight work is requeued.
    second = OfflineSyncStore(db_path=db)
    restored = second.get(job.id, user_id=4)
    assert restored is not None
    assert restored.status == "queued"
    assert restored.progress == 25.5
    assert restored.duration == 120.0
    assert second.get(job.id, user_id=99) is None


def test_find_existing_deduplicates_active_or_ready_copy(tmp_path):
    store = OfflineSyncStore(db_path=str(tmp_path / "offline.db"))
    job = store.create(
        user_id=1,
        source_path="/data/movies/A.mkv",
        source_fs_path="/tmp/A.mkv",
        quality="1080p",
    )
    assert store.find_existing(user_id=1, source_path=job.source_path, quality="1080p").id == job.id
    store.update(job.id, user_id=1, status="cancelled")
    assert store.find_existing(user_id=1, source_path=job.source_path, quality="1080p") is None


def test_scale_filter_preserves_aspect_and_never_upscales(tmp_path):
    manager = OfflineSyncManager(
        OfflineSyncStore(db_path=str(tmp_path / "offline.db")),
        root=str(tmp_path / "out"),
    )
    source_4k = MediaProbe(container="mkv", video_codec="hevc", audio_codec="ac3", width=3840, height=2160)
    assert manager._scale_filter(source_4k, QUALITY["1080p"]) == "scale=1920:1080"
    assert manager._scale_filter(source_4k, QUALITY["720p"]) == "scale=1280:720"
    source_720 = MediaProbe(container="mp4", video_codec="h264", audio_codec="aac", width=1280, height=720)
    assert manager._scale_filter(source_720, QUALITY["1080p"]) is None


def test_compatible_h264_aac_uses_stream_copy(monkeypatch, tmp_path):
    store = OfflineSyncStore(db_path=str(tmp_path / "offline.db"))
    manager = OfflineSyncManager(store, root=str(tmp_path / "out"))
    source = tmp_path / "movie.mp4"
    source.write_bytes(b"x")
    job = store.create(
        user_id=1,
        source_path="/data/movies/movie.mp4",
        source_fs_path=str(source),
        quality="original",
    )
    probe = MediaProbe(container="mp4", video_codec="h264", audio_codec="aac", width=1920, height=1080)
    output = tmp_path / "out.mp4"
    commands = manager._commands(job, probe, output)
    assert len(commands) == 1
    label, cmd = commands[0]
    assert label == "copy"
    assert cmd[cmd.index("-c:v") + 1] == "copy"
    assert cmd[cmd.index("-c:a") + 1] == "copy"
    assert "-vf" not in cmd


def test_incompatible_source_builds_hardware_then_software_candidates(monkeypatch, tmp_path):
    store = OfflineSyncStore(db_path=str(tmp_path / "offline.db"))
    manager = OfflineSyncManager(store, root=str(tmp_path / "out"))
    source = tmp_path / "movie.mkv"
    source.write_bytes(b"x")
    job = store.create(
        user_id=1,
        source_path="/data/movies/movie.mkv",
        source_fs_path=str(source),
        quality="720p",
    )
    probe = MediaProbe(container="mkv", video_codec="hevc", audio_codec="ac3", width=3840, height=2160)
    monkeypatch.setattr(
        "app.services.offline_sync.video_encoder_candidates",
        lambda codec: ["h264_v4l2m2m", "libx264"],
    )
    monkeypatch.setattr(
        "app.services.offline_sync.video_encoder_args",
        lambda encoder, max_bitrate=None: ["-b:v", str(max_bitrate or 1)],
    )
    commands = manager._commands(job, probe, tmp_path / "out.mp4")
    assert [label for label, _ in commands] == ["h264_v4l2m2m", "libx264"]
    for _label, cmd in commands:
        assert cmd[cmd.index("-c:a") + 1] == "aac"
        assert cmd[cmd.index("-vf") + 1] == "scale=1280:720"
        assert cmd[cmd.index("-b:v") + 1] == "4000000"


def test_retry_only_requeues_failed_or_cancelled(tmp_path):
    store = OfflineSyncStore(db_path=str(tmp_path / "offline.db"))
    manager = OfflineSyncManager(store, root=str(tmp_path / "out"))
    job = store.create(
        user_id=1,
        source_path="/data/movies/movie.mkv",
        source_fs_path="/missing/movie.mkv",
        quality="480p",
    )
    # Do not actually launch a worker in this focused state test.
    manager.start = lambda _job: None
    assert manager.retry(job).status == "queued"
    failed = store.update(job.id, user_id=1, status="failed", error="boom")
    retried = manager.retry(failed)
    assert retried.status == "queued"
    assert retried.progress == 0
    assert retried.error is None


def test_native_timeline_never_encodes_video(tmp_path):
    store = OfflineSyncStore(db_path=str(tmp_path / "offline.db"))
    manager = OfflineSyncManager(store, root=str(tmp_path / "out"))
    source = tmp_path / "movie.mkv"
    source.touch()
    job = store.create(user_id=1, source_path="/data/movies/movie.mkv",
                       source_fs_path=str(source), quality="native-timeline")
    probe = MediaProbe(container="mkv", video_codec="h264", audio_codec="ac3",
                       pixel_format="yuv420p", width=1920, height=1080, duration=120)
    commands = manager._commands(job, probe, tmp_path / "native.mp4")
    assert len(commands) == 1
    _, cmd = commands[0]
    assert cmd[cmd.index("-c:v") + 1] == "copy"
    assert cmd[cmd.index("-c:a") + 1] == "aac"
    assert cmd[cmd.index("-ac") + 1] == "2"
    assert cmd[cmd.index("-movflags") + 1] == "+faststart"
    incompatible = MediaProbe(container="mkv", video_codec="hevc",
                              pixel_format="yuv420p", width=1920, height=1080, duration=120)
    assert manager._commands(job, incompatible, tmp_path / "native.mp4") == []


def test_native_timeline_real_media(tmp_path):
    import shutil
    import subprocess
    import pytest
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("FFmpeg required for media regression")
    source = tmp_path / "movie.mkv"
    subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc2=size=320x180:rate=24", "-f", "lavfi", "-i",
                    "sine=frequency=400:sample_rate=48000", "-t", "3",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-g", "24",
                    "-c:a", "aac", str(source)], check=True, timeout=30)
    store = OfflineSyncStore(db_path=str(tmp_path / "offline.db"))
    manager = OfflineSyncManager(store, root=str(tmp_path / "out"))
    job = store.create(user_id=1, source_path="/data/movies/movie.mkv",
                       source_fs_path=str(source), quality="native-timeline")
    from app.services.playback.probe import probe_media
    probe = probe_media(str(source))
    output = tmp_path / "native.mp4"
    _, command = manager._commands(job, probe, output)[0]
    subprocess.run(command, capture_output=True, check=True, timeout=30)
    def video_hashes(path):
        result = subprocess.run([ffmpeg, "-v", "error", "-i", str(path), "-map", "0:v:0",
                                 "-f", "framemd5", "-"], capture_output=True, text=True,
                                check=True, timeout=30)
        return [line.split(",")[-1].strip() for line in result.stdout.splitlines()
                if line and not line.startswith("#")]
    assert video_hashes(source) == video_hashes(output)
    subprocess.run([ffmpeg, "-v", "error", "-xerror", "-ss", "2", "-i", str(output),
                    "-t", "0.5", "-f", "null", "-"], check=True, timeout=30)
    assert 2.9 < probe_media(str(output)).duration < 3.2


def test_native_timeline_aac_is_fast_stream_copy(tmp_path):
    store = OfflineSyncStore(db_path=str(tmp_path / "offline.db"))
    manager = OfflineSyncManager(store, root=str(tmp_path / "out"))
    source = tmp_path / "movie.mkv"
    source.touch()
    job = store.create(user_id=1, source_path="/data/movies/movie.mkv",
                       source_fs_path=str(source), quality="native-timeline")
    probe = MediaProbe(container="mkv", video_codec="h264", audio_codec="aac",
                       pixel_format="yuv420p", width=1920, height=816, duration=5960)
    _, cmd = manager._commands(job, probe, tmp_path / "native.mp4")[0]
    assert cmd[cmd.index("-c:v") + 1] == "copy"
    assert cmd[cmd.index("-c:a") + 1] == "copy"
    assert "-ac" not in cmd
    assert cmd[cmd.index("-movflags") + 1] == "+faststart"


def test_native_hevc_main_copies_and_retags(tmp_path):
    from app.services.offline_sync import native_timeline_supported, native_client_supported
    from app.services.playback.planner import ClientCapabilities
    store = OfflineSyncStore(db_path=str(tmp_path / "offline.db"))
    manager = OfflineSyncManager(store, root=str(tmp_path / "out"))
    source = tmp_path / "movie.mkv"
    source.touch()
    job = store.create(user_id=1, source_path="/data/movies/movie.mkv",
                       source_fs_path=str(source), quality="native-timeline")
    probe = MediaProbe(container="mkv", video_codec="hevc", video_profile="Main",
                       audio_codec="aac", pixel_format="yuv420p", width=1918, height=802,
                       duration=6272, bitrate=2025188)
    assert native_timeline_supported(probe)
    caps = ClientCapabilities.from_values(containers=["mp4"], video_codecs=["hevc"], audio_codecs=["aac"])
    assert native_client_supported(probe, caps)
    assert not native_client_supported(probe, ClientCapabilities.from_values(containers=["mp4"], video_codecs=["h264"], audio_codecs=["aac"]))
    assert not native_client_supported(probe, ClientCapabilities.from_values(containers=["mp4"], video_codecs=["hevc"], audio_codecs=["aac"], max_width=1280))
    _, cmd = manager._commands(job, probe, tmp_path / "native.mp4")[0]
    assert cmd[cmd.index("-c:v") + 1] == "copy"
    assert cmd[cmd.index("-c:a") + 1] == "copy"
    assert cmd[cmd.index("-tag:v") + 1] == "hvc1"
    assert cmd[cmd.index("-movflags") + 1] == "+faststart"
