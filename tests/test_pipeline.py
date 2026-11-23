"""Full-pipeline behaviour with mock navigation, adjustment and VLA."""

from __future__ import annotations

import threading

from conftest import GO, PICK, Rig, make_config

from robot_app.navigation import FinalResult, TargetType, TerminalStatus
from robot_app.navigation.contract import utc_now


# ------------------------------------------------------------------ order and start reference


def test_full_pipeline_runs_every_stage_in_order():
    rig = Rig()
    report = rig.run()
    assert report.success, report.summary()
    assert rig.calls == [
        "nav_goal:TABLE:table_B",
        "adjust:table_B",
        "vla_run",
        "ask_cleared",
        "prepare_for_travel",
        "ask_travel_ready",
        f"nav_goal:SAVED_START:{report.task_id}_start",
    ]
    assert rig.stage_names(report) == [
        "START_TASK", "CHECK_NAVIGATION", "NAVIGATE_TO_TABLE", "ADJUST_POSE", "CONFIRM_MANIPULATION_READY",
        "VLA_PICK", "VERIFY_CLEARED", "PREPARE_FOR_TRAVEL", "RETURN_TO_START",
    ]
    assert report.failed_stage is None and report.motion_blocked is None


def test_success_report_says_what_was_simulated():
    report = Rig().run()
    assert "navigation" in report.simulated
    assert "SIMULATED" in report.summary()
    assert all(s.simulated for s in report.stages if s.stage != "START_TASK")


def test_start_reference_is_captured_outbound_and_reused_for_return():
    rig = Rig()
    report = rig.run()
    outbound, back = rig.nav.goals
    reference = f"{report.task_id}_start"
    assert outbound.target_type is TargetType.TABLE and outbound.target_id == "table_B"
    assert outbound.capture_start_reference == reference
    assert back.target_type is TargetType.SAVED_START and back.target_id == reference
    assert back.capture_start_reference is None
    assert outbound.operation_id != back.operation_id
    assert report.start_reference == reference
    assert reference in rig.nav.start_references  # the mock captured it on acceptance


def test_start_references_and_operation_ids_are_unique_across_runs():
    first_rig, second_rig = Rig(), Rig()  # two orchestrators, as in two application runs
    first, second = first_rig.run(), second_rig.run()
    assert first.success and second.success
    assert first.start_reference != second.start_reference
    operations = [goal.operation_id for goal in first_rig.nav.goals + second_rig.nav.goals]
    assert len(set(operations)) == 4


def test_navigation_not_ready_stops_the_task_before_any_goal():
    rig = Rig(nav_ready=False)
    report = rig.run()
    assert not report.success and report.failed_stage == "CHECK_NAVIGATION"
    assert "not ready" in report.reason
    assert rig.calls == []


def test_failed_start_pose_capture_rejects_the_goal_without_moving():
    rig = Rig(capture_fails=True)
    report = rig.run()
    assert not report.success and report.failed_stage == "NAVIGATE_TO_TABLE"
    assert "could not be captured" in report.reason
    assert rig.calls == ["nav_goal:TABLE:table_B"]
    assert rig.nav.start_references == {}


def test_return_is_refused_when_the_navigation_session_changed():
    rig = Rig()
    real_run = rig.vla.run

    def run_then_restart_navigation(task_id, instruction):
        result = real_run(task_id, instruction)
        rig.nav.new_session()  # navigation restarted while the robot was at the table
        return result

    rig.vla.run = run_then_restart_navigation
    report = rig.run()
    assert not report.success and report.failed_stage == "RETURN_TO_START"
    assert "no longer valid" in report.reason and "not substituting" in report.reason
    assert len(rig.nav.goals) == 1  # no return goal was sent anywhere


# ------------------------------------------------------------------ navigation failures


def test_navigation_rejection_blocks_everything_after_it():
    rig = Rig(outbound="rejected")
    report = rig.run()
    assert not report.success and report.failed_stage == "NAVIGATE_TO_TABLE"
    assert "rejected" in report.reason
    assert rig.calls == ["nav_goal:TABLE:table_B"]  # no cancel needed: nothing was accepted
    assert report.motion_blocked is None


def test_navigation_failure_blocks_downstream_work():
    rig = Rig(outbound="failure")
    report = rig.run()
    assert not report.success and report.failed_stage == "NAVIGATE_TO_TABLE"
    assert "MOCK_PATH_BLOCKED" in report.reason
    assert rig.calls == ["nav_goal:TABLE:table_B"]
    assert report.motion_blocked is None  # the failure result confirmed the base stopped


def test_execution_timeout_blocks_downstream_and_requests_cancel():
    rig = Rig(outbound="execution_timeout")
    report = rig.run()
    assert not report.success and report.failed_stage == "NAVIGATE_TO_TABLE"
    assert "no final result" in report.reason
    assert rig.calls == ["nav_goal:TABLE:table_B", f"nav_cancel:{rig.nav.goals[0].operation_id}"]
    assert "cancellation confirmed" in report.reason
    assert report.motion_blocked is None


def test_no_acknowledgement_blocks_downstream_and_requests_cancel():
    rig = Rig(outbound="no_ack")
    report = rig.run()
    assert not report.success and report.failed_stage == "NAVIGATE_TO_TABLE"
    assert "no acknowledgement" in report.reason
    assert rig.calls == ["nav_goal:TABLE:table_B", f"nav_cancel:{rig.nav.goals[0].operation_id}"]


def test_timeout_is_not_taken_as_stopped_when_cancel_is_unconfirmed():
    rig = Rig(outbound="execution_timeout", cancel="unconfirmed")
    report = rig.run()
    assert not report.success and report.failed_stage == "NAVIGATE_TO_TABLE"
    assert rig.events("nav_cancel_requested") and rig.events("nav_cancel_unconfirmed")
    assert not rig.events("nav_cancel_confirmed")
    assert report.motion_blocked and "not confirmed" in report.motion_blocked
    # The latch refuses the next task before anything is sent.
    rig.calls.clear()
    second = rig.run(GO)
    assert not second.success and second.failed_stage == "START_TASK" and "motion is blocked" in second.reason
    assert rig.calls == []
    rig.block.clear()
    rig.nav.outbound = rig.nav.outbound.SUCCESS
    assert rig.run(GO).success


def test_arrival_without_stop_confirmation_does_not_start_adjustment():
    rig = Rig(outbound="stop_unconfirmed")
    report = rig.run()
    assert not report.success and report.failed_stage == "NAVIGATE_TO_TABLE"
    assert "base_stopped is unknown" in report.reason
    assert "adjust:table_B" not in rig.calls and "vla_run" not in rig.calls
    assert rig.calls == ["nav_goal:TABLE:table_B", f"nav_cancel:{rig.nav.goals[0].operation_id}"]


def test_arrival_without_stop_confirmation_and_no_cancel_confirmation_blocks_motion():
    rig = Rig(outbound="stop_unconfirmed", cancel="unconfirmed")
    report = rig.run()
    assert not report.success and report.motion_blocked


def test_cancel_request_and_cancel_confirmation_are_separate_events():
    confirmed = Rig(outbound="execution_timeout", cancel="confirmed")
    confirmed.run()
    assert len(confirmed.events("nav_cancel_requested")) == 1
    assert len(confirmed.events("nav_cancel_confirmed")) == 1

    unconfirmed = Rig(outbound="execution_timeout", cancel="unconfirmed")
    unconfirmed.run()
    assert len(unconfirmed.events("nav_cancel_requested")) == 1
    assert not unconfirmed.events("nav_cancel_confirmed")


def test_return_navigation_failure_is_reported_as_the_failed_stage():
    rig = Rig(return_="failure")
    report = rig.run()
    assert not report.success and report.failed_stage == "RETURN_TO_START"
    assert rig.stage_names(report)[-1] == "PREPARE_FOR_TRAVEL"  # everything before the return succeeded
    assert "navigation failed" in report.reason


def test_return_without_stop_confirmation_is_not_reported_as_complete():
    report = Rig(return_="stop_unconfirmed").run()
    assert not report.success and report.failed_stage == "RETURN_TO_START"


# ------------------------------------------------------------------ response routing


def test_stale_and_foreign_responses_are_ignored():
    rig = Rig(inject_stale=True)
    report = rig.run()
    assert report.success, report.summary()
    ignored = rig.events("nav_response_ignored")
    reasons = {e["why"].split(":")[0] for e in ignored}
    assert reasons == {"belongs to another operation", "stale"}
    # Two per leg: one from another operation, one too old.
    assert len(ignored) == 4


def test_result_of_a_previous_operation_cannot_complete_the_current_one():
    rig = Rig(outbound="execution_timeout")
    # A "reached and stopped" result is waiting, but it belongs to another operation of the same task.
    real_send = rig.nav.send_goal

    def send_and_inject(request):
        real_send(request)
        rig.nav.inject(FinalResult(task_id=request.task_id, operation_id="nav_000", timestamp=utc_now(),
                                   execution_mode="simulation", status=TerminalStatus.SUCCEEDED,
                                   goal_reached=True, base_stopped=True, control_released=True))

    rig.nav.send_goal = send_and_inject
    report = rig.run()
    assert not report.success and report.failed_stage == "NAVIGATE_TO_TABLE"
    assert "adjust:table_B" not in rig.calls


def test_feedback_is_recorded_against_its_operation():
    rig = Rig()
    rig.run()
    responses = [e["response"] for e in rig.events("nav_response")]
    outbound = [r for r in responses if r["operation_id"] == rig.nav.goals[0].operation_id]
    back = [r for r in responses if r["operation_id"] == rig.nav.goals[1].operation_id]
    assert [r["kind"] for r in outbound] == ["ack", "feedback", "feedback", "feedback", "final"]
    assert [r.get("phase") for r in outbound if r["kind"] == "feedback"] == ["PLANNING", "MOVING", "STOPPING"]
    assert len(back) == 5 and all("timestamp" in r for r in responses)


# ------------------------------------------------------------------ adjustment and VLA handover


def test_adjustment_fault_blocks_the_vla():
    rig = Rig(adjustment="fault")
    report = rig.run()
    assert not report.success and report.failed_stage == "ADJUST_POSE"
    assert "vla_run" not in rig.calls
    assert len(rig.nav.goals) == 1  # and no automatic return
    assert "no automatic return" in report.recovery


def test_adjustment_stop_unconfirmed_blocks_the_vla_and_all_motion():
    rig = Rig(adjustment="stop_unconfirmed")
    report = rig.run()
    assert not report.success and report.failed_stage == "ADJUST_POSE"
    assert "vla_run" not in rig.calls
    assert report.motion_blocked and "adjustment" in report.motion_blocked


def test_vla_fault_blocks_verification_and_return():
    rig = Rig(vla="fault")
    report = rig.run()
    assert not report.success and report.failed_stage == "VLA_PICK"
    assert "ask_cleared" not in rig.calls and len(rig.nav.goals) == 1


def test_vla_stop_unconfirmed_blocks_motion():
    report = Rig(vla="stop_unconfirmed").run()
    assert report.failed_stage == "VLA_PICK" and report.motion_blocked


# ------------------------------------------------------------------ clearing and travel readiness


def test_rollout_completion_is_not_cup_clearing():
    rig = Rig(cleared=False)
    report = rig.run()
    assert not report.success and report.failed_stage == "VERIFY_CLEARED"
    assert "VLA_PICK" in rig.stage_names(report)  # the rollout itself completed
    assert "cups remain" in report.reason
    assert len(rig.nav.goals) == 1


def test_unknown_cup_clearing_is_not_success():
    rig = Rig(cleared=None)
    report = rig.run()
    assert not report.success and report.failed_stage == "VERIFY_CLEARED"
    assert "unknown" in report.reason


def test_travel_readiness_is_required_before_return():
    for answer in (False, None):
        rig = Rig(travel_ready=answer)
        report = rig.run()
        assert not report.success and report.failed_stage == "PREPARE_FOR_TRAVEL"
        assert len(rig.nav.goals) == 1  # the return goal was never sent
    ready = Rig(travel_ready=True)
    assert ready.run().success
    assert ready.calls.index("ask_travel_ready") < ready.calls.index(f"nav_goal:SAVED_START:{ready.nav.goals[1].target_id}")


def test_configured_recovery_returns_only_with_travel_readiness():
    config = make_config(recovery={"return_after_manipulation_failure": True})
    rig = Rig(cleared=False, config=config)
    report = rig.run()
    assert not report.success and report.failed_stage == "VERIFY_CLEARED"  # still a failed task
    assert len(rig.nav.goals) == 2 and rig.nav.goals[1].target_type is TargetType.SAVED_START
    assert "returned to the start" in report.recovery

    not_ready = Rig(cleared=False, travel_ready=None, config=config)
    report = not_ready.run()
    assert len(not_ready.nav.goals) == 1
    assert "return not completed" in report.recovery

    blocked = Rig(vla="stop_unconfirmed", config=config)
    report = blocked.run()
    assert len(blocked.nav.goals) == 1 and "motion is blocked" in report.recovery


# ------------------------------------------------------------------ navigation-only and concurrency


def test_navigation_only_command_only_navigates():
    rig = Rig()
    report = rig.run(GO)
    assert report.success
    assert rig.calls == ["nav_goal:TABLE:table_B"]
    assert rig.nav.goals[0].capture_start_reference is None
    assert rig.stage_names(report) == ["START_TASK", "CHECK_NAVIGATION", "NAVIGATE_TO_TABLE"]
    assert report.start_reference is None


def test_navigation_only_failure_is_reported():
    report = Rig(outbound="failure").run(GO)
    assert not report.success and report.failed_stage == "NAVIGATE_TO_TABLE"


def test_a_second_task_is_refused_while_one_is_running():
    rig = Rig()
    started, release = threading.Event(), threading.Event()
    real_run = rig.adjust.run

    def slow_adjust(task_id, table_id, table_args):
        started.set()
        release.wait(5)
        return real_run(task_id, table_id, table_args)

    rig.adjust.run = slow_adjust
    reports = {}
    worker = threading.Thread(target=lambda: reports.setdefault("first", rig.run()))
    worker.start()
    assert started.wait(5)
    goals_before = len(rig.nav.goals)
    second = rig.run(GO)
    assert not second.success and second.failed_stage == "START_TASK" and "another task" in second.reason
    assert len(rig.nav.goals) == goals_before  # the refused task sent nothing
    release.set()
    worker.join(5)
    assert reports["first"].success
    assert rig.run(GO).success  # free again afterwards


def test_two_processes_cannot_both_hold_the_robot(tmp_path):
    from robot_app.interlock import TaskSlot

    first, second = TaskSlot(tmp_path), TaskSlot(tmp_path)
    assert first.acquire("task_a")
    assert not second.acquire("task_b")
    first.release()
    assert second.acquire("task_b")
    second.release()


def test_motion_block_survives_a_restart(tmp_path):
    from robot_app.interlock import MotionBlock

    MotionBlock(tmp_path).set("task_x", "stop not confirmed")
    assert MotionBlock(tmp_path).get()["task_id"] == "task_x"
    assert MotionBlock(tmp_path).clear()
    assert MotionBlock(tmp_path).get() is None
