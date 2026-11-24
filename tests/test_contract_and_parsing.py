"""Navigation contract, command parsing/validation, configuration gates and the subprocess adapters."""

from __future__ import annotations

import json
import sys
import time
import textwrap

import httpx
import pytest
from conftest import make_config

from robot_app.adapters import AlignToTableAdapter, LerobotRolloutAdapter
from robot_app.adapters.adjustment import port_holders
from robot_app.app import RealMotionNotConfirmedError, RobotApplication
from robot_app.commands import COMMAND_ADAPTER, NavigateCommand, ParsedIntent, PickUpAllCommand
from robot_app.config import AlignToTableConfig, AppConfig, LerobotRolloutConfig, load_config
from robot_app.navigation import (
    ExecutionFeedback,
    FinalResult,
    GoalAck,
    MalformedResponseError,
    NavigationRequest,
    parse_response,
)
from robot_app.ollama_client import OllamaClient
from robot_app.parser import ParseError, TaskParser
from robot_app.validation import validate

NOW = "2026-11-16T10:00:00Z"

# ------------------------------------------------------------------ contract


def test_readme_examples_parse_as_the_three_response_kinds():
    ack = parse_response({"task_id": "task_001", "operation_id": "nav_001", "accepted": True,
                          "message": "Goal accepted", "timestamp": NOW})
    feedback = parse_response({"task_id": "task_001", "operation_id": "nav_001", "status": "RUNNING",
                               "phase": "MOVING", "message": "Moving toward table B", "timestamp": NOW})
    final = parse_response({"task_id": "task_001", "operation_id": "nav_001", "status": "SUCCEEDED",
                            "goal_reached": True, "base_stopped": True, "error_code": None,
                            "message": "Target reached and robot stopped", "timestamp": NOW})
    assert isinstance(ack, GoalAck) and ack.accepted
    assert isinstance(feedback, ExecutionFeedback) and feedback.phase == "MOVING"
    assert isinstance(final, FinalResult)
    # The README example does not say navigation released the base, so it is not a handover by itself.
    assert not final.handover_ready
    released = parse_response({**final.to_wire(), "control_released": True})
    assert released.handover_ready and released.stop_confirmed


def test_readme_request_examples_round_trip():
    outbound = NavigationRequest(task_id="task_001", operation_id="nav_001", target_type="TABLE",
                                 target_id="table_B", capture_start_reference="task_001_start")
    assert outbound.to_wire() == {"task_id": "task_001", "operation_id": "nav_001", "target_type": "TABLE",
                                  "target_id": "table_B", "capture_start_reference": "task_001_start"}
    back = NavigationRequest(task_id="task_001", operation_id="nav_002", target_type="SAVED_START", target_id="task_001_start")
    assert back.to_wire() == {"task_id": "task_001", "operation_id": "nav_002", "target_type": "SAVED_START",
                              "target_id": "task_001_start"}


def test_missing_conditions_are_unknown_not_true():
    final = parse_response({"task_id": "t", "operation_id": "n", "status": "SUCCEEDED", "timestamp": NOW})
    assert final.goal_reached is None and final.base_stopped is None and final.control_released is None
    assert not final.handover_ready and not final.stop_confirmed
    partly = parse_response({"task_id": "t", "operation_id": "n", "status": "SUCCEEDED", "goal_reached": True,
                             "base_stopped": True, "timestamp": NOW})
    assert not partly.handover_ready and not partly.stop_confirmed


def test_rejection_without_a_reason_is_malformed():
    with pytest.raises(MalformedResponseError):
        parse_response({"task_id": "t", "operation_id": "n", "accepted": False, "timestamp": NOW})


def test_response_without_timestamp_or_ids_is_malformed():
    with pytest.raises(MalformedResponseError):
        parse_response({"task_id": "t", "operation_id": "n", "accepted": True})
    with pytest.raises(MalformedResponseError):
        parse_response({"task_id": "t", "status": "SUCCEEDED", "timestamp": NOW})


def test_phases_are_extensible_and_extra_fields_are_kept():
    feedback = parse_response({"task_id": "t", "operation_id": "n", "status": "RUNNING", "phase": "DOCKING",
                               "remaining_distance_m": 1.2, "timestamp": NOW})
    assert feedback.phase == "DOCKING"
    assert feedback.to_wire()["remaining_distance_m"] == 1.2


# ------------------------------------------------------------------ typed commands, parsing, validation


def test_typed_command_interface():
    assert COMMAND_ADAPTER.validate_json('{"intent":"navigate","table_id":"table_B"}') == NavigateCommand(table_id="table_B")
    assert isinstance(COMMAND_ADAPTER.validate_python({"intent": "pick_up_all", "table_id": "table_B", "object": "cup"}), PickUpAllCommand)
    with pytest.raises(Exception):
        COMMAND_ADAPTER.validate_python({"intent": "dance", "table_id": "table_B"})
    with pytest.raises(Exception):
        COMMAND_ADAPTER.validate_python({"intent": "navigate", "table_id": "table_B", "speed": 9})


def fake_ollama(content: str, seen: list | None = None) -> OllamaClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(json.loads(request.content))
        return httpx.Response(200, json={"message": {"role": "assistant", "content": content}})

    return OllamaClient(model="qwen3:8b", transport=httpx.MockTransport(handler))


def test_parser_sends_schema_to_qwen_and_reads_the_answer():
    seen: list = []
    client = fake_ollama('<think>hm</think>{"intent":"pick_up","table":"table B","object":"cup","quantity":"all","reason":""}', seen)
    intent = TaskParser(client).parse("Pick up all cups at table B")
    assert intent == ParsedIntent(intent="pick_up", table="table B", object="cup", quantity="all")
    request = seen[0]
    assert request["model"] == "qwen3:8b" and request["stream"] is False and request["think"] is False
    assert request["format"]["required"] == ["intent", "table", "object", "quantity", "reason"]
    assert request["messages"][-1] == {"role": "user", "content": "Pick up all cups at table B"}


def test_parser_reports_bad_model_output_and_unreachable_server():
    with pytest.raises(ParseError, match="not JSON"):
        TaskParser(fake_ollama("sure, going to table B")).parse("go to table B")
    with pytest.raises(ParseError, match="expected fields"):
        TaskParser(fake_ollama('{"intent":"fly"}')).parse("go to table B")

    def refuse(request):
        raise httpx.ConnectError("connection refused")

    with pytest.raises(ParseError, match="Ollama request failed"):
        TaskParser(OllamaClient(transport=httpx.MockTransport(refuse))).parse("go to table B")


CONFIG = make_config()


def check(text, **intent):
    return validate(ParsedIntent(**intent), text, CONFIG)


def test_validation_accepts_the_two_supported_commands():
    pick = check("Pick up all cups at table B", intent="pick_up", table="table B", object="cup", quantity="all")
    assert pick.ok and pick.command == PickUpAllCommand(table_id="table_B", object="cup")
    go = check("Go to table A", intent="navigate", table="Table A")
    assert go.ok and go.command == NavigateCommand(table_id="table_A")
    mugs = check("clear every mug from table a", intent="pick_up", table="table A", object="mug", quantity="all")
    assert mugs.ok and mugs.command.object == "cup"


@pytest.mark.parametrize(
    "text, intent, expected",
    [
        ("Pick up all cups at table Z", dict(intent="pick_up", table="table Z", object="cup", quantity="all"), "unknown table"),
        ("Pick up all cups", dict(intent="pick_up", table=None, object="cup", quantity="all"), "no table"),
        ("Pick up all plates at table B", dict(intent="pick_up", table="table B", object="plate", quantity="all"), "unsupported object"),
        ("Pick up a cup at table B", dict(intent="pick_up", table="table B", object="cup", quantity="one"), "only 'pick up all"),
        ("Pick up all cups at table B", dict(intent="pick_up", table="table B", object=None, quantity="all"), "no object"),
        ("What time is it", dict(intent="unsupported", reason="Not a task"), "unsupported command"),
        # The model names a table or object the operator never mentioned.
        ("Pick up all cups", dict(intent="pick_up", table="table B", object="cup", quantity="all"), "does not name table_B"),
        ("Tidy table B", dict(intent="pick_up", table="table B", object="cup", quantity="all"), "does not name a cup"),
        ("Go to table A then table B", dict(intent="navigate", table="table A"), "more than one table"),
    ],
)
def test_validation_rejects(text, intent, expected):
    result = check(text, **intent)
    assert not result.ok and result.command is None
    assert any(expected in e for e in result.errors), result.errors


def test_rejected_command_never_reaches_the_pipeline(tmp_path):
    config = make_config(log_dir=str(tmp_path / "logs"), runtime_dir=str(tmp_path / "runtime"))
    client = fake_ollama('{"intent":"pick_up","table":"table Z","object":"cup","quantity":"all","reason":""}')
    app = RobotApplication(config, parser=TaskParser(client))
    report = app.run_text("Pick up all cups at table Z")
    assert not report.success and report.failed_stage == "VALIDATE_COMMAND"
    assert app.navigation.goals == []


def test_text_command_runs_the_whole_mock_pipeline_and_writes_a_task_log(tmp_path):
    config = make_config(log_dir=str(tmp_path / "logs"), runtime_dir=str(tmp_path / "runtime"))
    config.navigation.mock.step_delay_s = 0.01
    config.adjustment.mock.duration_s = config.vla.mock.duration_s = 0
    client = fake_ollama('{"intent":"pick_up","table":"table B","object":"cup","quantity":"all","reason":""}')
    app = RobotApplication(config, parser=TaskParser(client))
    assert "MOCK NAVIGATION" in app.banner()
    report = app.run_text("Pick up all cups at table B")
    assert report.success, report.summary()
    assert [s.stage for s in report.stages][:2] == ["PARSE_COMMAND", "VALIDATE_COMMAND"]
    events = [json.loads(line) for line in open(report.log_path)]
    assert events[0]["event"] == "task_received" and "navigation" in events[0]["simulated"]
    assert events[-1]["event"] == "task_finished" and events[-1]["success"] is True
    assert any(e["event"] == "nav_request" and e["mock"] is True for e in events)


@pytest.mark.ollama
def test_live_qwen_parses_the_readme_command():
    client = OllamaClient()
    try:
        client.check()
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"Ollama/qwen3:8b not available: {e}")
    text = "Pick up all cups at table B"
    result = validate(TaskParser(client).parse(text), text, CONFIG)
    assert result.ok and result.command == PickUpAllCommand(table_id="table_B", object="cup")
    text = "Go to table A"
    result = validate(TaskParser(client).parse(text), text, CONFIG)
    assert result.ok and result.command == NavigateCommand(table_id="table_A")


# ------------------------------------------------------------------ configuration gates


def test_shipped_default_config_is_all_mock():
    config = load_config("config/default.yaml")
    assert not config.moves_robot
    assert config.navigation.adapter == "mock" and config.adjustment.adapter == "mock" and config.vla.adapter == "mock"
    assert config.ollama.model == "qwen3:8b"


def test_real_motion_needs_config_flag_and_command_line_flag():
    example = load_config("config/robot.example.yaml")
    assert example.moves_robot and example.navigation.adapter == "mock"
    with pytest.raises(RealMotionNotConfirmedError):
        RobotApplication(example)  # no --confirm-real-motion
    example.safety.allow_real_motion = False
    with pytest.raises(RealMotionNotConfirmedError):
        RobotApplication(example, confirm_real_motion=True)  # flag alone is not enough


def test_real_stages_cannot_use_simulated_verification_or_skip_adjustment():
    base = make_config().model_dump(by_alias=True)
    base["adjustment"] = {"adapter": "align_to_table", "align_to_table": {"dry_run": False}}
    with pytest.raises(ValueError, match="no repository can measure"):
        AppConfig.model_validate(base)
    base = make_config().model_dump(by_alias=True)
    base["vla"] = {"adapter": "lerobot_rollout"}
    base["verification"] = {"cups_cleared": "operator", "travel_ready": "operator"}
    with pytest.raises(ValueError, match="never aligned"):
        AppConfig.model_validate(base)


# ------------------------------------------------------------------ subprocess adapters (fake scripts, no hardware)

FAKE_ALIGN = textwrap.dedent(
    """
    import json, signal, sys, time
    mode = sys.argv[1]
    assert "--yes" in sys.argv, "the adapter must skip the interactive prompt"
    if "--dry-run" in sys.argv:
        if mode != "no_tag":
            print("Current error: distance +1.0 cm, lateral -0.5 cm, heading +2.0 deg. Correcting: heading")
        else:
            print("Tag not usable yet (expected one tag, saw []). Will rotate CCW to find it")
        print("Dry run: no motion."); sys.exit(0)
    def summary(state, reason="", name="trial.jsonl"):
        with open(name, "w") as f:
            f.write(json.dumps({"event": "trial"}) + "\\n")
            f.write(json.dumps({"event": "summary", "state": state, "reason": reason, "steps": 3}) + "\\n")
        print("Log: " + name)
    if mode == "ready_after_retry":  # like --retries: a faulted attempt, then a retry that reaches BASE_READY
        summary("FAULT", "orbit would take the tag out of view", "attempt0.jsonl")
        print("Retry 1 of 3 in 2 s (Ctrl+C aborts)")
        summary("BASE_READY", "", "attempt1.jsonl"); sys.exit(0)
    if mode == "fault_after_retries":
        summary("BASE_READY", "", "attempt0.jsonl")  # never happens for real; proves the last log is the one read
        summary("FAULT", "tag lost", "attempt1.jsonl"); sys.exit(1)
    if mode == "ready":
        summary("BASE_READY"); sys.exit(0)
    if mode == "fault":
        summary("FAULT", "tag lost"); sys.exit(1)
    if mode == "unconfirmed":
        summary("FAULT", "stop not confirmed"); sys.exit(2)
    if mode == "crash":
        raise RuntimeError("bus error")
    if mode == "refuse":
        raise SystemExit("No taught target; run teach first")
    if mode == "zero_without_ready":
        sys.exit(0)
    if mode == "hang":
        def stop(*_):
            summary("ABORTED"); print("Aborted"); sys.exit(1)
        signal.signal(signal.SIGTERM, stop)
        time.sleep(60)
    if mode == "deaf":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        time.sleep(3)
    """
)


def align(tmp_path, mode, dry_run=False, timeout_s=10.0):
    (tmp_path / "align_to_table.py").write_text(FAKE_ALIGN)
    config = AlignToTableConfig(workdir=str(tmp_path), python=sys.executable, args=[mode], dry_run=dry_run,
                                timeout_s=timeout_s, stop_grace_s=1.0)
    adapter = AlignToTableAdapter(config, tmp_path / "logs")
    return adapter.run("task_t", "table_B", ["--tag-edge-offset", "0.3"])


def test_align_adapter_passes_table_args_and_never_prompts(tmp_path):
    config = AlignToTableConfig(workdir=str(tmp_path), python="py", args=["--axes", "heading"], dry_run=False)
    command = AlignToTableAdapter(config, tmp_path).command(["--tag-edge-offset", "0.3"])
    assert command == ["py", "align_to_table.py", "--axes", "heading", "--tag-edge-offset", "0.3", "--yes"]
    config.dry_run = True
    assert AlignToTableAdapter(config, tmp_path).command([])[-1] == "--dry-run"


def test_align_adapter_maps_script_results(tmp_path):
    ready = align(tmp_path, "ready")
    assert ready.ready and ready.stopped is True and not ready.simulated
    fault = align(tmp_path, "fault")
    assert not fault.ready and fault.stopped is True and "tag lost" in fault.reason
    unconfirmed = align(tmp_path, "unconfirmed")
    assert not unconfirmed.ready and unconfirmed.stopped is False
    crash = align(tmp_path, "crash")
    assert not crash.ready and crash.stopped is None  # a crash proves nothing about the wheels
    refused = align(tmp_path, "refuse")
    assert not refused.ready and refused.stopped is True and "teach" in refused.reason
    assert not align(tmp_path, "zero_without_ready").ready  # exit 0 alone is not BASE_READY


def test_align_adapter_reads_the_last_attempt_when_the_script_retries(tmp_path):
    retried = align(tmp_path, "ready_after_retry")
    assert retried.ready and retried.stopped is True and retried.details["summary"]["log_path"].endswith("attempt1.jsonl")
    assert not align(tmp_path, "fault_after_retries").ready


def test_align_adapter_dry_run_is_marked_simulated(tmp_path):
    result = align(tmp_path, "ready", dry_run=True)
    assert result.ready and result.simulated and "NOT moved" in result.reason and "heading +2.0 deg" in result.reason


def test_align_adapter_dry_run_without_a_tag_in_view_is_not_a_measurement(tmp_path):
    result = align(tmp_path, "no_tag", dry_run=True)
    assert not result.ready and result.stopped is True and "saw []" in result.reason


def test_align_adapter_timeout_asks_the_script_to_stop(tmp_path):
    stopped = align(tmp_path, "hang", timeout_s=1.0)
    assert not stopped.ready and stopped.stopped is True and "timed out" in stopped.reason
    deaf = align(tmp_path, "deaf", timeout_s=0.5)
    assert not deaf.ready and deaf.stopped is None  # did not exit: unknown, and not killed


def test_align_adapter_missing_script_is_a_clean_failure(tmp_path):
    config = AlignToTableConfig(workdir=str(tmp_path), python=str(tmp_path / "no-python"))
    adapter = AlignToTableAdapter(config, tmp_path)
    assert len(adapter.preflight()) == 2
    result = adapter.run("task_t", "table_B", [])
    assert not result.ready and "could not be started" in result.reason


FAKE_ROLLOUT = textwrap.dedent(
    """
    import sys
    mode = [a for a in sys.argv if a.startswith("--mode=")][0].split("=")[1]
    assert any(a.startswith("--task=pick up") for a in sys.argv)
    assert "--return_to_initial_position=true" in sys.argv
    if mode == "done":
        print("Duration limit reached (2s)"); print("Rollout finished"); sys.exit(0)
    if mode == "fault":
        print("Rollout ended by a terminal fault: boom"); sys.exit(1)
    raise RuntimeError("camera not found")
    """
)


def rollout(tmp_path, mode):
    script = tmp_path / "fake_rollout.py"
    script.write_text(FAKE_ROLLOUT)
    launcher = tmp_path / "lerobot-rollout"
    launcher.write_text(f"#!/bin/sh\nexec {sys.executable} {script} \"$@\"\n")
    launcher.chmod(0o755)
    config = LerobotRolloutConfig(executable=str(launcher), workdir=str(tmp_path), policy_path=str(tmp_path / "pi05"),
                                  robot_args=["--robot.type=xlerobot"], extra_args=[f"--mode={mode}"],
                                  duration_s=2, startup_margin_s=10, stop_grace_s=1)
    adapter = LerobotRolloutAdapter(config, tmp_path / "logs")
    return adapter, adapter.run("task_t", "pick up all the cups on the table")


def test_rollout_adapter_maps_results_and_never_claims_cups_cleared(tmp_path):
    adapter, done = rollout(tmp_path, "done")
    assert done.completed and done.stopped is True
    assert not hasattr(done, "cups_cleared")
    assert f"--policy.path={tmp_path / 'pi05'}" in done.details["command"]
    assert "--duration=2" in done.details["command"]
    _, fault = rollout(tmp_path, "fault")
    assert not fault.completed and fault.stopped is True and "terminal fault" in fault.reason
    _, crash = rollout(tmp_path, "crash")
    assert not crash.completed and crash.stopped is None
    assert adapter.prepare_for_travel().performed is None  # the real adapter cannot stow the arms


def test_align_adapter_refuses_to_start_while_another_program_holds_the_wheel_port(tmp_path):
    """The room-map bridge keeps the wheel port open and writes zero velocities while it runs."""
    import subprocess
    port = tmp_path / "ttyFAKE"
    port.write_text("")
    holder = subprocess.Popen([sys.executable, "-c", f"f = open({str(port)!r}); import time; time.sleep(30)"])
    try:
        for _ in range(50):
            if port_holders(str(port)):
                break
            time.sleep(0.05)
        (tmp_path / "align_to_table.py").write_text(FAKE_ALIGN)
        config = AlignToTableConfig(workdir=str(tmp_path), python=sys.executable, args=["ready", "--port", str(port)],
                                    dry_run=False, timeout_s=10.0, stop_grace_s=1.0)
        adapter = AlignToTableAdapter(config, tmp_path / "logs")
        result = adapter.run("task_t", "table_B", [])
        assert not result.ready and result.stopped is True and "stop_bridge.sh" in result.reason
        assert not (tmp_path / "trial.jsonl").exists()  # the script never ran
        assert any("in use" in problem for problem in adapter.preflight())
        # With navigation.base_handover the bridge frees the port at RELEASE_BASE: expected now, checked in run().
        assert not any("in use" in problem for problem in adapter.preflight(port_released_first=True))
        config.dry_run = True  # a dry-run never opens the wheels, so it is allowed
        assert align(tmp_path, "ready", dry_run=True).ready
    finally:
        holder.terminate(); holder.wait()
    assert port_holders(str(port)) == []


FAKE_BACK_OFF = """import sys
mode = open(sys.argv[0] + '.mode').read().strip()
print(' '.join(sys.argv[1:]))
if mode == 'done':
    print('BACKED_OFF commanded 0.150 m in 3.00 s; stop confirmed'); sys.exit(0)
if mode == 'refused':
    print('REFUSED: could not open the wheel bus'); sys.exit(1)
if mode == 'unconfirmed':
    sys.exit(2)
raise RuntimeError('crash')
"""


def test_wheel_back_off_adapter_reads_the_script_result(tmp_path):
    from robot_app.adapters import WheelBackOffAdapter
    from robot_app.config import BackOffConfig

    script = tmp_path / "back_off.py"
    script.write_text(FAKE_BACK_OFF)
    port = tmp_path / "ttyFREE"
    port.write_text("")
    config = BackOffConfig(adapter="wheels", distance_m=0.15,
                           wheels={"python": sys.executable, "script": str(script), "port": str(port)})
    adapter = WheelBackOffAdapter(config, tmp_path / "logs")
    assert adapter.preflight() == []
    expected = {"done": (True, True), "refused": (False, True), "unconfirmed": (False, False), "crash": (False, None)}
    for mode, (done, stopped) in expected.items():
        (tmp_path / "back_off.py.mode").write_text(mode)
        result = adapter.run(f"task_{mode}")
        assert (result.done, result.stopped) == (done, stopped), (mode, result)
    assert "--distance 0.15 --speed 0.05" in (tmp_path / "logs" / "task_done_back_off.log").read_text()


def test_wheel_back_off_refuses_while_another_program_holds_the_port(tmp_path):
    import subprocess
    from robot_app.adapters import WheelBackOffAdapter
    from robot_app.config import BackOffConfig

    port = tmp_path / "ttyFAKE"
    port.write_text("")
    script = tmp_path / "back_off.py"
    script.write_text(FAKE_BACK_OFF)
    (tmp_path / "back_off.py.mode").write_text("done")
    holder = subprocess.Popen([sys.executable, "-c", f"f = open({str(port)!r}); import time; time.sleep(30)"])
    try:
        for _ in range(50):
            if port_holders(str(port)):
                break
            time.sleep(0.05)
        config = BackOffConfig(adapter="wheels", wheels={"python": sys.executable, "script": str(script), "port": str(port)})
        adapter = WheelBackOffAdapter(config, tmp_path / "logs")
        result = adapter.run("task_busy")
        assert not result.done and result.stopped is True and "NOT moved" in result.reason
        assert not (tmp_path / "logs" / "task_busy_back_off.log").exists()  # the script never ran
        assert any("in use" in p for p in adapter.preflight())
        assert not any("in use" in p for p in adapter.preflight(port_released_first=True))
    finally:
        holder.terminate(); holder.wait()


FAKE_BASE_PACKAGE = """
import json, os
LOG = os.environ['FAKE_BASE_LOG']
BASE_RADIUS_M = 0.125
WHEEL_RADIUS_M = 0.05

def _log(*event):
    with open(LOG, 'a') as f:
        f.write(json.dumps(event) + '\\n')

class BaseStopError(RuntimeError):
    pass

class BaseLimits:
    def __init__(self, **kw):
        _log('limits', kw)

class _Result:
    confirmed = os.environ.get('FAKE_STOP', 'ok') == 'ok'
    elapsed_s = 3.0

class BaseController:
    def __init__(self, bus, **kw):
        pass
    def move_base_for(self, vx, vy, omega, duration):
        _log('move', vx, vy, omega, duration)
        if not _Result.confirmed:
            raise BaseStopError('stop not confirmed')
        return _Result()
    def stop_base(self):
        _log('stop')
        return _Result()

class _Bus:
    def disconnect(self, disable_torque):
        _log('disconnect', disable_torque)

def open_wheel_bus(port):
    _log('open', port)
    return _Bus()
"""


@pytest.mark.parametrize("stop, code", [("ok", 0), ("fail", 2)])
def test_back_off_script_reverses_along_minus_x_and_always_stops(tmp_path, stop, code):
    import os
    import subprocess
    from pathlib import Path

    package = tmp_path / "xlerobot_table_alignment" / "base"
    package.mkdir(parents=True)
    (package.parent / "__init__.py").write_text("")
    (package / "__init__.py").write_text(FAKE_BASE_PACKAGE)
    log = tmp_path / "calls.jsonl"
    script = Path(__file__).resolve().parents[1] / "scripts" / "back_off.py"
    env = {**os.environ, "PYTHONPATH": str(tmp_path), "FAKE_BASE_LOG": str(log), "FAKE_STOP": stop}
    done = subprocess.run([sys.executable, str(script), "--port", "/dev/fake", "--distance", "0.15", "--speed", "0.05"],
                          env=env, capture_output=True, text=True, timeout=30)
    assert done.returncode == code, done.stdout + done.stderr
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert calls[0] == ["open", "/dev/fake"]
    assert calls[1] == ["limits", {"max_vx_mps": 0.05, "max_vy_mps": 0.0, "max_omega_degps": 0.0, "max_pulse_s": pytest.approx(3.0)}]
    assert calls[2][:4] == ["move", -0.05, 0.0, 0.0] and calls[2][4] == pytest.approx(3.0)
    assert calls[-2:] == [["stop"], ["disconnect", True]]
    assert ("BACKED_OFF" in done.stdout) is (code == 0)
