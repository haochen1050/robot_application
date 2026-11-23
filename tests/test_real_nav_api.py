"""Contract test: the HTTP adapter and the pipeline against room-map's real ``web/nav_api.py``.

The navigation code runs in a subprocess with room-map's own Python, on 127.0.0.1 and an ephemeral port, with a
stand-in simulator (tests/real_nav_api_server.py). The code is taken from room-map's committed
``feature/robot-app-integration`` branch with ``git archive`` into a temporary directory, whichever branch the
deployed folder has checked out. Skipped when room-map, that branch or its environment is not present.
"""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import httpx
import pytest
from conftest import GO, PICK, Rig, http_config

from robot_app.app import build_navigation
from robot_app.navigation import (
    ExecutionMode,
    HttpNavigationAdapter,
    NavigationClient,
    NavigationRequest,
    NavOutcomeKind,
    NavTimeouts,
    TargetType,
)

ROOM_MAP = Path("/home/hche984/determ/room-map-v1.0.0")
ROOM_MAP_PYTHON = ROOM_MAP / ".venv" / "bin" / "python"
HELPER = Path(__file__).with_name("real_nav_api_server.py")
BRANCH = "feature/robot-app-integration"
FAST = {"execution_timeout_s": 10, "ack_timeout_s": 3}


@pytest.fixture(scope="module")
def nav_api(tmp_path_factory):
    if not ROOM_MAP_PYTHON.exists():
        pytest.skip(f"room-map environment not found under {ROOM_MAP}")
    source = tmp_path_factory.mktemp("room_map_src")
    archive = subprocess.run(["git", "-C", str(ROOM_MAP), "archive", BRANCH, "web"], capture_output=True)
    if archive.returncode != 0:
        pytest.skip(f"room-map branch {BRANCH} not found: {archive.stderr.decode().strip()}")
    subprocess.run(["tar", "-x", "-C", str(source)], input=archive.stdout, check=True)
    env = {**os.environ, "PYTHONPATH": str(source), "PYTHONDONTWRITEBYTECODE": "1"}
    process = subprocess.Popen([str(ROOM_MAP_PYTHON), str(HELPER), "auto"], cwd=tmp_path_factory.mktemp("nav_api"),
                               env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        port = None
        for line in process.stdout:
            if line.startswith("PORT "):
                port = int(line.split()[1])
                break
        if port is None:
            pytest.fail(f"nav_api helper exited: {process.stderr.read()}")
        root = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 15
        while True:
            try:
                httpx.get(f"{root}/api/v1/health", timeout=1).raise_for_status()
                break
            except httpx.HTTPError:
                if time.monotonic() > deadline or process.poll() is not None:
                    pytest.fail(f"nav_api helper did not start: {process.stderr.read() if process.poll() is not None else 'timeout'}")
                time.sleep(0.1)
        yield root
    finally:
        process.terminate()
        process.wait(10)


def sim_state(root: str) -> dict:
    return httpx.get(f"{root}/test/sim", timeout=2).json()


def test_simulation_pipeline_against_the_real_nav_api(nav_api):
    url = f"{nav_api}/api/v1"
    before = len(sim_state(nav_api)["navigate_calls"])
    config = http_config(url, navigation=FAST, http={"poll_interval_s": 0.05})
    rig = Rig(config=config, navigation=build_navigation(config))
    report = rig.run(PICK)
    assert report.success, report.summary()
    assert rig.stage_names(report)[:3] == ["START_TASK", "CHECK_NAVIGATION", "NAVIGATE_TO_TABLE"]
    assert rig.stage_names(report)[-1] == "RETURN_TO_START"
    calls = sim_state(nav_api)["navigate_calls"][before:]
    # Outbound to the computer_table region's front point, then back to the pose captured before moving.
    assert calls == [{"x": 3.0, "y": -1.0, "face_heading": 0.0, "closed_loop": False},
                     {"x": 0.5, "y": 0.25, "face_heading": 45.0, "closed_loop": False}]
    requests = [e["request"] for e in rig.events("nav_request")]
    assert requests[0]["capture_start_reference"] == f"{report.task_id}_start"
    assert requests[1]["target_type"] == "SAVED_START" and "capture_start_reference" not in requests[1]
    finals = [e["response"] for e in rig.events("nav_response") if e["response"]["kind"] == "final"]
    assert [f["execution_mode"] for f in finals] == ["simulation", "simulation"]
    assert all(f["control_released"] is True for f in finals)


def test_explicit_and_auto_request_modes_are_accepted(nav_api):
    url = f"{nav_api}/api/v1"
    for request_mode in ("expected", "auto"):
        config = http_config(url, navigation=FAST, http={"poll_interval_s": 0.05, "request_mode": request_mode})
        rig = Rig(config=config, navigation=build_navigation(config))
        report = rig.run(GO)
        assert report.success, report.summary()
        sent = rig.events("nav_request")[0]
        assert sent["expected_execution_mode"] == "simulation"


def test_physical_expectation_is_refused_without_motion(nav_api):
    url = f"{nav_api}/api/v1"
    before = sim_state(nav_api)
    physical = http_config(url, navigation={**FAST, "expected_execution_mode": "physical"},
                           adjustment={"adapter": "mock"}, vla={"adapter": "mock"},
                           verification={"cups_cleared": "operator", "travel_ready": "operator"})
    # Through the pipeline: the readiness check sees the service in simulation and sends nothing.
    rig = Rig(config=physical, navigation=build_navigation(physical))
    report = rig.run(GO)
    assert report.failed_stage == "CHECK_NAVIGATION" and "expected physical" in report.reason
    # Straight to the service: a goal that asks for physical is rejected by nav_api.py itself.
    adapter = HttpNavigationAdapter(url, {"table_B": "computer_table"}, request_execution_mode="physical")
    client = NavigationClient(adapter, ExecutionMode.PHYSICAL, NavTimeouts(3, 10, 2, 5))
    request = NavigationRequest(task_id="task_physical_probe", operation_id="nav_physical_probe",
                                target_type=TargetType.TABLE, target_id="table_B")
    outcome = client.execute(request)
    assert outcome.kind is NavOutcomeKind.REJECTED and "NOT_READY" in outcome.reason
    assert sim_state(nav_api) == before  # nav_api.py never asked the simulator to move or stop
    assert httpx.get(f"{url}/navigation/nav_physical_probe", timeout=2).status_code == 404


def test_wheel_port_release_and_acquire_against_the_real_nav_api(nav_api):
    adapter = HttpNavigationAdapter(f"{nav_api}/api/v1", {}, "simulation", poll_interval_s=0.05)
    try:
        assert adapter.readiness().base_port_held is True
        released = adapter.release_base()
        assert released.ok and released.port_held is False, released
        assert adapter.readiness().base_port_held is False
        acquired = adapter.acquire_base()
        assert acquired.ok and acquired.port_held is True, acquired
        assert sim_state(nav_api)["bridge_sent"][-2:] == [{"type": "port", "open": False}, {"type": "port", "open": True}]
    finally:
        adapter.close()
