"""Opt-in native CedarC encoder on a verified Allwinner A733 installation."""
import os
from pathlib import Path
import shutil
import sys
from app.services.platform_info import platform_info
from .encoders import hardware_policy

CEDAR_NAME = "cedar:h264"


def cedar_paths():
    root = Path.home() / "nomad-cedar"
    return root / "nomad-cedar-high", root / ".live-verified", root / "live.lock"


def cedar_available():
    encoder, verified, _ = cedar_paths()
    return bool(
        hardware_policy() != "off"
        and os.environ.get("NOMAD_CEDAR_LIVE", "auto").lower() not in {"0", "off", "false"}
        and platform_info().get("is_allwinner_a733")
        and encoder.is_file() and os.access(encoder, os.X_OK)
        and verified.is_file()
        and verified.stat().st_mtime >= encoder.stat().st_mtime
        and shutil.which("ffmpeg") and shutil.which("ffprobe")
    )


def cedar_source_supported(codec, width, height):
    return bool(codec in {"h264", "avc", "hevc", "h265"}
                and width and height and width <= 1920 and height <= 1080)


def cedar_backend_allowed(*, source_codec, source_width, source_height,
                          target_codec, target_audio, audio_stream_index, subtitle_stream_index,
                          source_path):
    return bool(cedar_available() and os.path.isfile(source_path)
                and cedar_source_supported(source_codec, source_width, source_height)
                and target_codec in {None, "h264", "avc"}
                and target_audio in {None, "aac"}
                and audio_stream_index is None and subtitle_stream_index is None)


def build_cedar_command(*, source_path, output_dir, start_position, max_width,
                        max_height, max_bitrate):
    encoder, _, lock = cedar_paths()
    worker = Path(__file__).with_name("cedar_worker.py")
    return [sys.executable, str(worker), "--source", source_path, "--output", str(output_dir),
            "--encoder", str(encoder), "--lock", str(lock), "--start", str(start_position),
            "--width", str(min(1920, max_width or 1920)),
            "--height", str(min(1080, max_height or 1080)),
            "--bitrate", str(min(4000000, max_bitrate or 4000000))]
