"""Refreshing the bundled browser files must never leave an offline box without them."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/vendor-assets.sh"
FILES = ["phosphor/regular.css", "phosphor/fill.css", "inter/inter.css", "epub/epub.min.js", "hls/hls.min.js"]


@pytest.fixture
def vendor(tmp_path):
    (tmp_path / "scripts").mkdir()
    shutil.copy(SCRIPT, tmp_path / "scripts")
    folder = tmp_path / "app/static/vendor"
    for name in FILES:
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text("old\n")
    return folder


def refresh(tmp_path, curl):
    """Runs the script with a stand-in for curl, which gets the file to write as $out."""
    tools = tmp_path / "bin"
    tools.mkdir()
    (tools / "curl").write_text('#!/bin/bash\nwhile [ $# -gt 0 ]; do [ "$1" = -o ] && out="$2"; shift; done\n' + curl)
    (tools / "curl").chmod(0o755)
    run = subprocess.run(["bash", "scripts/vendor-assets.sh"], cwd=tmp_path, capture_output=True, text=True,
                         env={**os.environ, "PATH": f"{tools}:{os.environ['PATH']}"})
    assert run.returncode == 0
    return run.stdout


def test_files_are_replaced(vendor, tmp_path):
    assert "no longer needs a CDN" in refresh(tmp_path, 'echo new > "$out"\n')
    assert all("new" in (vendor / name).read_text() for name in FILES)


@pytest.mark.parametrize("curl", ["exit 6\n", 'echo half > "$out"\nexit 18\n'], ids=["no connection", "cut off halfway"])
def test_a_failed_download_keeps_the_working_copy(vendor, tmp_path, curl):
    assert "could not be refreshed" in refresh(tmp_path, curl)
    assert [(vendor / name).read_text() for name in FILES] == ["old\n"] * len(FILES)
    assert not list(vendor.rglob("*.part"))
