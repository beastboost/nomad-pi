"""The Update button has no terminal to type a password on: it finishes, or stops before changing anything."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def press_update(tmp_path):
    """Runs update.sh as an ordinary user without a terminal; sudo is a stand-in that notes what it is asked."""
    app, tools = tmp_path / "nomad", tmp_path / "bin"
    app.mkdir(), tools.mkdir()
    text = (ROOT / "update.sh").read_text()
    assert text.count('STATUS_FILE="/tmp/nomad-pi-update.json"') == 1
    (app / "update.sh").write_text(text.replace('STATUS_FILE="/tmp/nomad-pi-update.json"', f'STATUS_FILE="{tmp_path}/status.json"'))
    shutil.copytree(ROOT / "scripts", app / "scripts")

    def press(allowed):
        for name, body in {"id": "echo 1000", "sudo": f'echo "$*" >> {tmp_path}/asked\nexit {0 if allowed else 1}'}.items():
            (tools / name).write_text(f"#!/bin/bash\n{body}\n")
            (tools / name).chmod(0o755)
        run = subprocess.run(["bash", str(app / "update.sh")], cwd=app, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                             start_new_session=True, env={**os.environ, "USER": "nomad", "PATH": f"{tools}:{os.environ['PATH']}"})
        status = tmp_path / "status.json"
        return run.returncode, (tmp_path / "asked").read_text().splitlines(), status.read_text() if status.exists() else ""

    press.script = str(app / "update.sh")
    return press


def test_it_runs_as_the_policy_allows(press_update):
    code, asked, _ = press_update(allowed=True)
    assert (code, asked) == (0, [f"-n {press_update.script} --can-run", f"-n {press_update.script}"])


def test_it_stops_before_changing_anything_when_it_may_not_finish(press_update):
    code, asked, status = press_update(allowed=False)
    assert (code, asked) == (1, [f"-n {press_update.script} --can-run"])
    assert "over SSH" in status


def test_the_policy_allows_the_updater():
    policy = (ROOT / "scripts/nomad-sudoers.template").read_text()
    assert "NOMAD_UPDATE = __ROOT__/update.sh" in policy and "NOMAD_DIAG, NOMAD_UPDATE" in policy
