"""The head-less robot plugin runs inside the XLeRobot environment (it needs lerobot), so its tests do too."""

import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins" / "lerobot_robot_xlerobot_nohead"
XLEROBOT_PYTHON = ROOT.parent / "XLeRobot" / ".venv" / "bin" / "python"


def test_nohead_plugin_suite_passes_in_the_xlerobot_environment():
    if not XLEROBOT_PYTHON.is_file():
        pytest.skip(f"{XLEROBOT_PYTHON} not found")
    probe = subprocess.run([str(XLEROBOT_PYTHON), "-c", "import lerobot_robot_xlerobot_nohead"], capture_output=True)
    if probe.returncode != 0:
        pytest.skip("lerobot_robot_xlerobot_nohead is not installed in the XLeRobot environment")
    run = subprocess.run(
        [str(XLEROBOT_PYTHON), "-m", "pytest", "-q", "-p", "no:cacheprovider", str(PLUGIN / "tests")],
        capture_output=True, text=True, cwd=PLUGIN,
    )
    assert run.returncode == 0, run.stdout[-3000:] + run.stderr[-2000:]
