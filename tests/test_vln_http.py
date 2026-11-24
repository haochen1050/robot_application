"""The HTTP navigation adapter against a fake VLN service on 127.0.0.1, mostly through the orchestrator.

Nothing here contacts the deployed navigation service.
"""

from __future__ import annotations

import pytest
from conftest import GO, PICK, Rig, http_config, make_config
from fake_vln import FORGET, NEVER_FINISHES, SUCCESS, FakeVln, failed, running, succeeded

from robot_app import cli
from robot_app.app import RobotApplication, build_navigation
from robot_app.config import AppConfig, load_config
from robot_app.navigation import (
    ExecutionMode,
    NavigationClient,
    NavigationRequest,
    NavOutcomeKind,
    NavTimeouts,
    TargetType,
)

STAGES_AFTER_OUTBOUND = ["ADJUST_POSE", "CONFIRM_MANIPULATION_READY", "VLA_PICK", "VERIFY_CLEARED", "PREPARE_FOR_TRAVEL"]


@pytest.fixture
def fake():
    service = FakeVln().start()
    yield service
    service.stop()


def rig_for(fake: FakeVln, navigation=None, http=None, config: AppConfig | None = None, **rig_options) -> Rig:
    config = config or http_config(fake.url, navigation, http)
    return Rig(config=config, navigation=build_navigation(config), **rig_options)


def feedback_phases(rig: Rig, operation_id: str) -> list[str]:
    return [e["response"]["phase"] for e in rig.events("nav_response")
            if e["response"]["kind"] == "feedback" and e["response"]["operation_id"] == operation_id]


# ------------------------------------------------------------------ success and the start reference


def test_full_pipeline_over_http_captures_and_reuses_the_start_reference(fake):
    fake.scripts = [[running("PLANNING"), running("MOVING"), running("MOVING"), running("MOVING"),
                     running("TURNING"), succeeded()], SUCCESS]
    rig = rig_for(fake)
    report = rig.run(PICK)
    assert report.success, report.summary()
    assert rig.stage_names(report) == ["START_TASK", "CHECK_NAVIGATION", "NAVIGATE_TO_TABLE",
                                       *STAGES_AFTER_OUTBOUND, "RETURN_TO_START"]
    outbound, back = fake.post_bodies()
    reference = f"{report.task_id}_start"
    assert outbound == {"api_version": "1.0", "task_id": report.task_id, "operation_id": outbound["operation_id"],
                        "execution_mode": "simulation", "target": {"type": "REGION", "id": "computer_table"},
                        "capture_start_reference": reference}
    assert back == {"api_version": "1.0", "task_id": report.task_id, "operation_id": back["operation_id"],
                    "execution_mode": "simulation", "target": {"type": "SAVED_START", "id": reference}}
    assert back["operation_id"] != outbound["operation_id"]
    assert report.start_reference == reference
    # Progress is logged once per change, not once per poll.
    assert feedback_phases(rig, outbound["operation_id"]) == ["PLANNING", "MOVING", "TURNING"]
    assert fake.cancels == [] and report.motion_blocked is None
    assert rig.calls == ["adjust:table_B", "vla_run", "ask_cleared", "prepare_for_travel", "ask_travel_ready"]
    # Navigation is real software in simulation mode: reported as simulated, never as a real-robot success.
    assert all(s.simulated for s in report.stages if s.stage != "START_TASK")


@pytest.mark.parametrize("echoed", [None, "another_start"])
def test_acceptance_without_the_requested_start_reference_is_not_trusted(fake, echoed):
    fake.ack_patch = {"start_reference": echoed}
    rig = rig_for(fake)
    report = rig.run(PICK)
    assert not report.success and report.failed_stage == "NAVIGATE_TO_TABLE"
    assert "navigation confirmed start reference" in report.reason
    assert len(fake.cancels) == 1 and "cancellation confirmed" in report.reason
    assert rig.calls == []


def test_navigation_only_command_only_navigates(fake):
    rig = rig_for(fake)
    report = rig.run(GO)
    assert report.success, report.summary()
    assert rig.stage_names(report) == ["START_TASK", "CHECK_NAVIGATION", "NAVIGATE_TO_TABLE"]
    [goal] = fake.post_bodies()
    assert goal["target"] == {"type": "REGION", "id": "computer_table"} and "capture_start_reference" not in goal
    assert rig.calls == [] and report.start_reference is None


def test_auto_request_mode_sends_auto(fake):
    rig = rig_for(fake, http={"request_mode": "auto"})
    assert rig.run(GO).success
    assert fake.post_bodies()[0]["execution_mode"] == "auto"


# ------------------------------------------------------------------ rejections: nothing moved


@pytest.mark.parametrize("http_status, code", [(422, "NOT_READY"), (422, "UNKNOWN_TARGET"), (409, "BUSY")])
def test_rejected_goal_blocks_everything_and_needs_no_cancel(fake, http_status, code):
    fake.reject_next = (http_status, code)
    rig = rig_for(fake)
    report = rig.run(PICK)
    assert not report.success and report.failed_stage == "NAVIGATE_TO_TABLE"
    assert f"goal rejected [{code}]" in report.reason
    assert fake.cancels == [] and report.motion_blocked is None
    assert rig.calls == [] and len(fake.posts) == 1


def test_busy_service_rejects_and_nothing_advances(fake):
    fake.seed_active_operation()
    rig = rig_for(fake)
    report = rig.run(PICK)
    assert not report.success and "BUSY" in report.reason
    assert list(fake.ops) == ["someone_elses_op"] and fake.cancels == []
    assert rig.calls == [] and report.motion_blocked is None


def test_id_conflict_is_a_rejection(fake):
    config = http_config(fake.url)
    client = NavigationClient(build_navigation(config), ExecutionMode.SIMULATION, NavTimeouts(1, 3, 0.5, 5))
    first = NavigationRequest(task_id="task_x", operation_id="nav_fixed", target_type=TargetType.TABLE, target_id="table_B")
    assert client.execute(first).ok
    reused = NavigationRequest(task_id="task_x", operation_id="nav_fixed", target_type=TargetType.TABLE, target_id="table_A")
    outcome = client.execute(reused)
    assert outcome.kind is NavOutcomeKind.REJECTED and "ID_CONFLICT" in outcome.reason
    assert outcome.stop_confirmed  # nothing was accepted
    assert len(fake.ops) == 1 and fake.cancels == []


# ------------------------------------------------------------------ uncertain submission


def test_unanswered_submission_is_retried_with_the_same_operation_and_body(fake):
    # The service accepts the goal, then hangs up before answering. The retry gets the original
    # acknowledgement back (HTTP 200). It is older than max_response_age_s, and still counts: it was made
    # after the goal was sent.
    fake.post_faults = ["drop"]
    fake.drop_delay_s = 0.4
    rig = rig_for(fake, navigation={"max_response_age_s": 0.3}, http={"request_timeout_s": 2})
    report = rig.run(PICK)  # with a capture, the acknowledgement itself is required
    assert report.success, report.summary()
    outbound = fake.posts[:2]
    assert len(fake.posts) == 3 and outbound[0] == outbound[1]
    assert len(fake.ops) == 2 and not rig.events("nav_response_ignored")


def test_submission_without_any_answer_is_treated_as_possibly_moving(fake):
    fake.post_faults = ["hang"] * 3  # the request times out on every attempt
    rig = rig_for(fake, http={"request_timeout_s": 0.3})
    report = rig.run(PICK)
    assert not report.success and report.failed_stage == "NAVIGATE_TO_TABLE"
    assert "may have been accepted" in report.reason
    assert len(fake.posts) == 3 and len(set(fake.posts)) == 1  # one operation ID, identical bodies
    operation_id = fake.post_bodies()[0]["operation_id"]
    assert fake.cancels == [operation_id]
    # The service does not know the operation, which does not prove nothing moved.
    assert report.motion_blocked and "not confirmed" in report.motion_blocked
    assert rig.calls == []


def test_unanswered_submission_with_a_confirmed_cancel_does_not_block(fake):
    fake.post_faults = ["drop"] * 3  # accepted, but every answer is lost
    rig = rig_for(fake)
    report = rig.run(GO)
    assert not report.success and "may have been accepted" in report.reason
    assert "cancellation confirmed" in report.reason and report.motion_blocked is None
    assert len(fake.ops) == 1


# ------------------------------------------------------------------ what responses must say


@pytest.mark.parametrize("patch", [{"operation_id": "nav_somebody_else"}, {"task_id": "task_somebody_else"}])
def test_poll_bodies_for_another_operation_are_ignored(fake, patch):
    fake.default_script = SUCCESS
    fake.poll_patch = patch
    rig = rig_for(fake, navigation={"execution_timeout_s": 0.5})
    report = rig.run(PICK)
    assert not report.success and report.failed_stage == "NAVIGATE_TO_TABLE"
    assert "no final result" in report.reason
    assert rig.events("nav_response_ignored")
    assert "cancellation confirmed" in report.reason and report.motion_blocked is None
    assert rig.calls == []


PHYSICAL_HEALTH = {"tracking_live": True, "bridge_connected": True, "base_port_held": True}


def test_simulation_result_is_refused_when_physical_is_expected(fake):
    fake.health_mode = "physical"  # the service claims physical, then runs the goal in simulation
    fake.health_extra = dict(PHYSICAL_HEALTH)
    config = make_config(
        tables={"table_B": {"aliases": ["table b"], "navigation_region": "computer_table"}},
        navigation={"adapter": "http", "expected_execution_mode": "physical", "ack_timeout_s": 1,
                    "execution_timeout_s": 3, "cancel_timeout_s": 0.5,
                    "http": {"base_url": fake.url, "poll_interval_s": 0.02, "request_mode": "auto"}},
        adjustment={"adapter": "mock"}, vla={"adapter": "mock"},
        verification={"cups_cleared": "operator", "travel_ready": "operator"},
    )
    rig = rig_for(fake, config=config)
    report = rig.run(PICK)
    assert not report.success and report.failed_stage == "NAVIGATE_TO_TABLE"
    assert "execution mode 'simulation', expected 'physical'" in report.reason
    assert fake.cancels == [fake.post_bodies()[0]["operation_id"]]
    assert "cancellation confirmed" in report.reason
    assert rig.calls == []
    assert not any(s.simulated for s in report.stages if s.stage in ("CHECK_NAVIGATION", "NAVIGATE_TO_TABLE"))


def test_mode_change_mid_operation_is_refused(fake):
    fake.default_script = [running("PLANNING"), running("MOVING", execution_mode="physical"), running("TURNING"), succeeded()]
    rig = rig_for(fake)
    report = rig.run(PICK)
    assert not report.success and "execution mode 'physical', expected 'simulation'" in report.reason
    assert len(fake.cancels) == 1 and rig.calls == []


@pytest.mark.parametrize("final, unconfirmed", [
    (succeeded(base_stopped=None), "base_stopped is unknown"),
    (succeeded(control_released=False), "control_released is false"),
])
def test_goal_reached_without_stop_or_release_is_not_a_handover(fake, final, unconfirmed):
    fake.default_script = [running("MOVING"), final]
    rig = rig_for(fake)
    report = rig.run(PICK)
    assert not report.success and report.failed_stage == "NAVIGATE_TO_TABLE"
    assert unconfirmed in report.reason
    assert rig.calls == []  # adjustment never started
    assert len(fake.cancels) == 1
    # The frozen result still does not confirm it, so the cancel cannot either.
    assert report.motion_blocked


def test_navigation_failure_with_stop_confirmed_needs_no_cancel(fake):
    fake.default_script = [running("PLANNING"), failed("NO_PATH")]
    rig = rig_for(fake)
    report = rig.run(PICK)
    assert not report.success and report.failed_stage == "NAVIGATE_TO_TABLE"
    assert "navigation failed [NO_PATH]" in report.reason
    assert fake.cancels == [] and report.motion_blocked is None


def test_malformed_and_wrong_version_bodies_are_dropped(fake):
    valid_failure = {"api_version": "1.0", "task_id": "x", "operation_id": "x", "timestamp": "2026-11-19T00:00:00Z",
                     "execution_mode": "simulation", "sequence": 9, **failed()}
    fake.raw_polls = ["not json", {**valid_failure, "api_version": "2.0"}, {**valid_failure, "sequence": "9"}]
    rig = rig_for(fake)
    report = rig.run(GO)
    assert report.success, report.summary()  # none of the FAILED claims was used
    assert len(rig.events("nav_response_malformed")) == 3


# ------------------------------------------------------------------ lost service


def test_connection_loss_mid_operation_is_not_a_stop(fake):
    fake.default_script = NEVER_FINISHES
    fake.stop_after_polls = 2
    rig = rig_for(fake)
    report = rig.run(GO)
    assert not report.success and report.failed_stage == "NAVIGATE_TO_TABLE"
    assert "lost the operation" in report.reason
    assert rig.events("nav_cancel_requested") and not rig.events("nav_cancel_confirmed")
    assert report.motion_blocked and "not confirmed" in report.motion_blocked


def test_404_after_accept_on_the_return_invalidates_the_start_reference(fake):
    fake.scripts = [SUCCESS, [running("PLANNING"), FORGET]]
    rig = rig_for(fake, http={"connection_loss_timeout_s": 5})  # a 404 needs no waiting
    report = rig.run(PICK)
    assert not report.success and report.failed_stage == "RETURN_TO_START"
    assert "lost the operation: navigation answered 404" in report.reason
    [invalidated] = rig.events("start_reference_invalidated")
    assert invalidated["reference"] == f"{report.task_id}_start"
    assert report.motion_blocked  # the restarted service cannot confirm a stop


def test_restart_between_legs_rejects_the_return(fake):
    rig = rig_for(fake)
    real_run = rig.vla.run

    def run_then_restart(task_id, instruction):
        result = real_run(task_id, instruction)
        fake.restart()
        return result

    rig.vla.run = run_then_restart
    report = rig.run(PICK)
    assert not report.success and report.failed_stage == "RETURN_TO_START"
    assert "INVALID_START_REFERENCE" in report.reason
    assert report.motion_blocked is None and fake.cancels == []


# ------------------------------------------------------------------ cancellation


def test_cancelling_is_not_a_confirmed_cancel(fake):
    fake.default_script = NEVER_FINISHES
    fake.cancel_mode = "pending"
    rig = rig_for(fake, navigation={"execution_timeout_s": 0.3})
    report = rig.run(GO)
    assert not report.success and report.motion_blocked
    assert len(rig.events("nav_cancel_requested")) == 1 and not rig.events("nav_cancel_confirmed")
    statuses = [e["response"].get("status") for e in rig.events("nav_response")]
    assert statuses[-1] == "CANCELLING"


def test_cancel_confirmed_after_cancelling(fake):
    fake.default_script = NEVER_FINISHES
    fake.cancel_mode = "pending_then_confirm"
    rig = rig_for(fake, navigation={"execution_timeout_s": 0.3})
    report = rig.run(GO)
    assert not report.success and report.motion_blocked is None
    assert len(rig.events("nav_cancel_confirmed")) == 1
    statuses = [e["response"].get("status") for e in rig.events("nav_response")]
    assert statuses[-2:] == ["CANCELLING", "CANCELLED"]


def test_return_failure_is_reported_as_the_failed_stage(fake):
    fake.scripts = [SUCCESS, [running("PLANNING"), failed("NO_PATH")]]
    rig = rig_for(fake)
    report = rig.run(PICK)
    assert not report.success and report.failed_stage == "RETURN_TO_START"
    assert rig.stage_names(report)[-1] == "PREPARE_FOR_TRAVEL"
    assert "navigation failed [NO_PATH]" in report.reason and report.motion_blocked is None


# ------------------------------------------------------------------ CHECK_NAVIGATION


@pytest.mark.parametrize("break_it, expected", [
    (lambda f: setattr(f, "ready", False), "navigation is not ready"),
    (lambda f: setattr(f, "mode", "physical"), "navigation execution mode is physical, expected simulation"),
    (lambda f: f.regions.pop(), "navigation does not know region 'computer_table' for table_B"),
])
def test_check_navigation_refuses_before_any_goal(fake, break_it, expected):
    break_it(fake)
    rig = rig_for(fake)
    report = rig.run(PICK)
    assert not report.success and report.failed_stage == "CHECK_NAVIGATION"
    assert expected in report.reason
    assert fake.posts == [] and rig.calls == []


def test_check_navigation_refuses_an_unreachable_service(fake):
    url = fake.url
    fake.stop()
    rig = rig_for(fake, config=http_config(url))
    report = rig.run(GO)
    assert report.failed_stage == "CHECK_NAVIGATION" and "readiness is unknown" in report.reason


# ------------------------------------------------------------------ configuration, banner, doctor


def test_simulation_navigation_refuses_real_adjustment_and_vla():
    operator = {"cups_cleared": "operator", "travel_ready": "operator"}
    real_adjustment = {"adapter": "align_to_table", "align_to_table": {"dry_run": False}}
    url = "http://127.0.0.1:9/api/v1"
    with pytest.raises(ValueError, match="'simulation' mode"):
        http_config(url, adjustment=real_adjustment, verification=operator)
    with pytest.raises(ValueError, match="'simulation' mode"):
        http_config(url, adjustment=real_adjustment, vla={"adapter": "lerobot_rollout"}, verification=operator)
    with pytest.raises(ValueError, match="MOCK navigation only"):
        http_config(url, adjustment=real_adjustment, verification=operator,
                    safety={"allow_real_stages_without_navigation_motion": True})
    # Mock navigation: refused unless the bench override says the robot was placed at the table by hand.
    with pytest.raises(ValueError, match="allow_real_stages_without_navigation_motion"):
        make_config(adjustment=real_adjustment, verification=operator)
    assert make_config(adjustment=real_adjustment, verification=operator,
                       safety={"allow_real_stages_without_navigation_motion": True}).moves_robot
    # Dry-run adjustment with the mock VLA moves nothing and is allowed with simulation navigation.
    assert not http_config(url, adjustment={"adapter": "align_to_table"}).moves_robot


def test_navigation_configuration_is_checked_at_load():
    url = "http://127.0.0.1:9/api/v1"
    operator = {"cups_cleared": "operator", "travel_ready": "operator"}
    with pytest.raises(ValueError, match="navigation.adapter is not 'http'"):
        make_config(navigation={"expected_execution_mode": "physical"}, verification=operator)
    with pytest.raises(ValueError, match="no navigation_region: table_A"):
        make_config(navigation={"adapter": "http"}, tables={"table_A": {}})
    with pytest.raises(ValueError, match="set adjustment.adapter explicitly"):
        http_config(url, navigation={"expected_execution_mode": "physical"},
                    verification={"cups_cleared": "operator", "travel_ready": "operator"})
    with pytest.raises(ValueError):
        make_config(navigation={"adapter": "real"})  # the old placeholder name is gone
    physical = http_config(url, navigation={"expected_execution_mode": "physical"}, adjustment={"adapter": "mock"},
                           vla={"adapter": "mock"}, verification={"cups_cleared": "operator", "travel_ready": "operator"})
    assert physical.moves_robot and physical.navigation_moves_robot


def test_shipped_vln_sim_config_is_simulation_with_mock_stages():
    config = load_config("config/vln_sim.yaml")
    assert config.navigation.adapter == "http" and config.navigation.http.base_url == "http://localhost:8000/api/v1"
    assert config.navigation.expected_execution_mode is ExecutionMode.SIMULATION
    assert config.navigation.request_execution_mode == "simulation"
    assert not config.moves_robot and config.adjustment.adapter == "mock" and config.vla.adapter == "mock"
    assert {t: config.navigation_region(t) for t in config.tables} == {"coffee_table": "coffee_table", "computer_table": "computer_table"}


@pytest.mark.parametrize("name", ["vln_sim", "vln_sim_handover", "physical_nav", "physical_adjust"])
def test_shipped_vln_configs_use_the_dashboard_table_names(name):
    from robot_app.commands import ParsedIntent
    from robot_app.validation import validate
    config = load_config(f"config/{name}.yaml")
    assert set(config.tables) == {"coffee_table", "computer_table"}
    pick = validate(ParsedIntent(intent="pick_up", table="coffee table", object="cup", quantity="all"),
                    "Pick up all cups at the coffee table", config)
    assert pick.ok and pick.command.table_id == "coffee_table"
    go = validate(ParsedIntent(intent="navigate", table="Computer Table"), "Go to the Computer Table", config)
    assert go.ok and go.command.table_id == "computer_table"
    assert not validate(ParsedIntent(intent="navigate", table="table A"), "Go to table A", config).ok


def test_shipped_physical_nav_config_moves_only_the_base_and_needs_confirmation(tmp_path):
    config = load_config("config/physical_nav.yaml")
    assert config.navigation.expected_execution_mode is ExecutionMode.PHYSICAL
    assert config.navigation.request_execution_mode == "physical"  # a disarmed service refuses without moving
    assert config.navigation_moves_robot and not config.adjustment_moves_robot and not config.vla_moves_robot
    assert config.adjustment.adapter == "mock" and config.vla.adapter == "mock"
    assert config.verification.cups_cleared == "operator" and config.verification.travel_ready == "operator"
    # The file allows real motion, but the command line must confirm it.
    config = config.model_copy(update={"log_dir": str(tmp_path / "logs"), "runtime_dir": str(tmp_path / "runtime")})
    with pytest.raises(Exception, match="confirm-real-motion"):
        RobotApplication(config)


def test_shipped_physical_adjust_config_hands_the_wheel_port_to_the_real_alignment(tmp_path):
    config = load_config("config/physical_adjust.yaml")
    assert config.navigation.expected_execution_mode is ExecutionMode.PHYSICAL
    assert config.navigation.base_handover  # the bridge must free the port before align_to_table.py opens it
    assert config.adjustment.adapter == "align_to_table" and not config.adjustment.align_to_table.dry_run
    assert config.navigation_moves_robot and config.adjustment_moves_robot and not config.vla_moves_robot
    assert config.verification.cups_cleared == "operator" and config.verification.travel_ready == "operator"
    for table in config.tables.values():
        assert "--tag-mount" in table.adjustment_args
    assert config.back_off.adapter == "wheels" and config.back_off.distance_m == 0.15
    assert config.back_off.wheels.port == "/dev/serial/by-id/usb-1a86_USB_Single_Serial_5B14114980-if00"
    config = config.model_copy(update={"log_dir": str(tmp_path / "logs"), "runtime_dir": str(tmp_path / "runtime")})
    with pytest.raises(Exception, match="confirm-real-motion"):
        RobotApplication(config)


def test_banner_names_the_service_mode_and_real_motion(tmp_path):
    url = "http://127.0.0.1:9/api/v1"
    dirs = {"log_dir": str(tmp_path / "logs"), "runtime_dir": str(tmp_path / "runtime")}
    simulation = RobotApplication(http_config(url, **dirs)).banner()
    assert url in simulation and "expected execution mode simulation" in simulation
    assert "REAL MOTION" not in simulation and "MOCK NAVIGATION" not in simulation
    physical_config = http_config(url, navigation={"expected_execution_mode": "physical"}, adjustment={"adapter": "mock"},
                                  vla={"adapter": "mock"}, verification={"cups_cleared": "operator", "travel_ready": "operator"},
                                  safety={"allow_real_motion": True}, **dirs)
    with pytest.raises(Exception, match="--confirm-real-motion"):
        RobotApplication(physical_config)
    physical = RobotApplication(physical_config, confirm_real_motion=True).banner()
    assert "[REAL MOTION]" in physical and "REAL ROBOT MOTION IS ENABLED for: navigation" in physical


def test_doctor_reports_the_service_with_read_only_requests(fake, tmp_path, capsys):
    fake.regions.pop(1)  # coffee_table is missing
    config = tmp_path / "vln.yaml"
    config.write_text(f"""
ollama: {{base_url: "http://127.0.0.1:9"}}
tables:
  table_A: {{navigation_region: coffee_table}}
  table_B: {{navigation_region: computer_table}}
objects:
  cup: {{vla_task: pick up all the cups}}
navigation:
  adapter: http
  http: {{base_url: "{fake.url}"}}
log_dir: {tmp_path / 'logs'}
runtime_dir: {tmp_path / 'runtime'}
""")
    cli.main(["--config", str(config), "doctor"])
    out = capsys.readouterr().out
    assert f"[ok] HTTP adapter: {fake.url}; expected execution mode simulation" in out
    assert "[ok] ready: true" in out
    assert "[ok] effective execution mode: simulation (expected simulation)" in out
    assert "[ok] regions: home, computer_table" in out
    assert "[!!] table_A -> region 'coffee_table': NOT FOUND" in out
    assert "[ok] table_B -> region 'computer_table': found" in out
    assert fake.gets == ["/health", "/regions"] and fake.posts == [] and fake.cancels == []


# ------------------------------------------------------------------ wheel-port handover and physical readiness


def physical_config(fake: FakeVln) -> AppConfig:
    return make_config(
        tables={"table_B": {"aliases": ["table b"], "navigation_region": "computer_table"}},
        navigation={"adapter": "http", "expected_execution_mode": "physical", "ack_timeout_s": 1,
                    "execution_timeout_s": 3, "cancel_timeout_s": 0.5,
                    "http": {"base_url": fake.url, "poll_interval_s": 0.02}},
        adjustment={"adapter": "mock"}, vla={"adapter": "mock"},
        verification={"cups_cleared": "operator", "travel_ready": "operator"},
    )


@pytest.mark.parametrize("health, missing", [
    ({}, "tracking is not live"),  # a service that does not report the fields is refused, not trusted
    ({"tracking_live": False, "base_port_held": True}, "tracking is not live"),
    ({"tracking_live": True, "base_port_held": False}, "does not hold the wheel port"),
])
def test_physical_check_needs_live_tracking_and_the_wheel_port(fake, health, missing):
    fake.mode = "physical"
    fake.health_extra = health
    rig = rig_for(fake, config=physical_config(fake))
    report = rig.run(PICK)
    assert not report.success and report.failed_stage == "CHECK_NAVIGATION"
    assert missing in report.reason
    assert fake.post_bodies() == [] and fake.base_requests == []


def test_physical_check_passes_with_live_tracking_and_the_wheel_port(fake):
    fake.mode = "physical"
    fake.health_extra = dict(PHYSICAL_HEALTH)
    rig = rig_for(fake, config=physical_config(fake))
    report = rig.run(GO)
    assert report.success, report.summary()


def test_base_handover_releases_at_the_table_and_acquires_before_returning(fake):
    fake.health_extra = {"bridge_connected": True, "base_port_held": True}
    rig = rig_for(fake, navigation={"base_handover": True})
    report = rig.run(PICK)
    assert report.success, report.summary()
    assert rig.stage_names(report) == ["START_TASK", "CHECK_NAVIGATION", "NAVIGATE_TO_TABLE", "RELEASE_BASE",
                                       *STAGES_AFTER_OUTBOUND, "ACQUIRE_BASE", "RETURN_TO_START"]
    assert fake.base_requests == ["release", "acquire"] and fake.base_port_held is True
    assert report.base_port is None


def test_unconfirmed_release_stops_before_the_adjustment(fake):
    fake.health_extra = {"bridge_connected": True, "base_port_held": True}
    fake.base_obey = False
    rig = rig_for(fake, navigation={"base_handover": True})
    report = rig.run(PICK)
    assert not report.success and report.failed_stage == "RELEASE_BASE"
    assert "BRIDGE_NO_CONFIRM" in report.reason or "504" in report.reason
    assert rig.calls == []
    assert report.base_port is None  # the bridge still holds the port


def test_failure_at_the_table_reports_the_port_left_released(fake):
    fake.health_extra = {"bridge_connected": True, "base_port_held": True}
    rig = rig_for(fake, navigation={"base_handover": True}, vla="fault")
    report = rig.run(PICK)
    assert not report.success and report.failed_stage == "VLA_PICK"
    assert fake.base_requests == ["release"]
    assert report.base_port and "base/acquire" in report.base_port
    assert "WHEEL PORT" in report.summary()


@pytest.mark.parametrize("recovery", [False, True])
def test_ctrl_c_at_the_table_is_reported_with_the_port_left_released(fake, recovery):
    fake.health_extra = {"bridge_connected": True, "base_port_held": True}
    config = http_config(fake.url, {"base_handover": True},
                         recovery={"return_after_manipulation_failure": recovery})
    rig = rig_for(fake, config=config)

    def interrupted(*args):
        raise KeyboardInterrupt

    rig.orchestrator.adjustment.run = interrupted
    report = rig.run(PICK)
    assert not report.success and report.failed_stage == "ADJUST_POSE"
    assert "interrupted by the operator" in report.reason
    assert fake.base_requests == ["release"]  # no acquire and no recovery return after an interrupt
    assert len(fake.post_bodies()) == 1
    assert report.base_port and "WHEEL PORT" in report.summary()
    assert report.motion_blocked is None


def test_back_off_runs_after_travel_is_confirmed_while_the_port_is_released(fake):
    fake.health_extra = {"bridge_connected": True, "base_port_held": True}
    config = http_config(fake.url, {"base_handover": True}, back_off={"adapter": "mock", "distance_m": 0.15})
    rig = rig_for(fake, config=config)
    port_during_back_off = []
    original = rig.back_off.run
    rig.back_off.run = lambda task_id: (port_during_back_off.append(fake.base_port_held), original(task_id))[1]
    asked = []
    rig.travel.confirm = lambda question: (asked.append(question), rig.calls.append("ask_travel_ready"), True)[2]
    report = rig.run(PICK)
    assert report.success, report.summary()
    assert rig.stage_names(report) == ["START_TASK", "CHECK_NAVIGATION", "NAVIGATE_TO_TABLE", "RELEASE_BASE",
                                       *STAGES_AFTER_OUTBOUND, "BACK_OFF", "ACQUIRE_BASE", "RETURN_TO_START"]
    assert rig.calls[-2:] == ["ask_travel_ready", "back_off"]
    assert port_during_back_off == [False]  # the bridge had let go of the wheels
    assert "reverse 0.15 m" in asked[0]
    assert "back-off" in config.mock_components()


@pytest.mark.parametrize("outcome, blocked", [("fault", False), ("stop_unconfirmed", True)])
def test_failed_back_off_does_not_drive_back(fake, outcome, blocked):
    fake.health_extra = {"bridge_connected": True, "base_port_held": True}
    config = http_config(fake.url, {"base_handover": True},
                         back_off={"adapter": "mock", "mock": {"outcome": outcome}},
                         recovery={"return_after_manipulation_failure": True})
    rig = rig_for(fake, config=config)
    report = rig.run(PICK)
    assert not report.success and report.failed_stage == "BACK_OFF"
    assert len(fake.post_bodies()) == 1 and fake.base_requests == ["release"]  # no acquire, no return goal
    assert (report.motion_blocked is not None) is blocked
    assert report.base_port is not None


def test_real_back_off_needs_the_wheel_port_from_navigation():
    common = dict(
        tables={"table_B": {"navigation_region": "computer_table"}},
        adjustment={"adapter": "mock"}, vla={"adapter": "mock"}, back_off={"adapter": "wheels"},
        safety={"allow_real_motion": True}, verification={"cups_cleared": "operator", "travel_ready": "operator"},
    )
    with pytest.raises(ValueError, match="base_handover"):
        make_config(navigation={"adapter": "http", "expected_execution_mode": "physical"}, **common)
    with pytest.raises(ValueError, match="simulation"):
        make_config(navigation={"adapter": "http", "base_handover": True}, **common)
    config = make_config(navigation={"adapter": "http", "expected_execution_mode": "physical", "base_handover": True},
                         **common)
    assert config.back_off_moves_robot and config.moves_robot
    with pytest.raises(ValueError):
        make_config(back_off={"distance_m": 0.5})


@pytest.mark.parametrize("match", [True, False])
def test_return_can_skip_the_start_heading(fake, match):
    rig = rig_for(fake, navigation={"return_match_heading": match})
    report = rig.run(PICK)
    assert report.success, report.summary()
    outbound, back = fake.post_bodies()
    assert "match_heading" not in outbound["target"]
    expected = {"type": "SAVED_START", "id": f"{report.task_id}_start"}
    assert back["target"] == (expected if match else {**expected, "match_heading": False})


def test_unconfirmed_acquire_does_not_drive_back(fake):
    fake.health_extra = {"bridge_connected": True, "base_port_held": True}
    rig = rig_for(fake, navigation={"base_handover": True})
    original = rig.orchestrator.navigation.acquire_base

    def refuse():
        fake.base_obey = False
        return original()

    rig.orchestrator.navigation.acquire_base = refuse
    report = rig.run(PICK)
    assert not report.success and report.failed_stage == "ACQUIRE_BASE"
    assert len(fake.post_bodies()) == 1  # the outbound goal only; no return goal was sent
    assert report.base_port is not None


@pytest.mark.parametrize("health", [{}, {"bridge_connected": False, "base_port_held": False}])
def test_base_handover_is_refused_before_driving_when_the_service_cannot_do_it(fake, health):
    fake.health_extra = health  # {}: a v1.1.0 service without the handover endpoints
    rig = rig_for(fake, navigation={"base_handover": True})
    report = rig.run(PICK)
    assert not report.success and report.failed_stage == "CHECK_NAVIGATION"
    assert "base_handover" in report.reason
    assert fake.post_bodies() == [] and fake.base_requests == []


def test_physical_with_real_stages_requires_base_handover():
    with pytest.raises(ValueError, match="base_handover"):
        make_config(
            tables={"table_B": {"aliases": ["table b"], "navigation_region": "computer_table"}},
            navigation={"adapter": "http", "expected_execution_mode": "physical"},
            adjustment={"adapter": "align_to_table", "align_to_table": {"dry_run": False}},
            vla={"adapter": "mock"},
            safety={"allow_real_motion": True},
            verification={"cups_cleared": "operator", "travel_ready": "operator"},
        )
