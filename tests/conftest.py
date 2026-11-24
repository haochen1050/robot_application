"""Test helpers. No test touches a robot, a camera, a serial port or the deployed navigation service."""

from __future__ import annotations

from typing import Optional

import pytest

from robot_app.adapters import MockAdjustmentAdapter, MockBackOffAdapter, MockVlaAdapter
from robot_app.commands import NavigateCommand, PickUpAllCommand
from robot_app.config import AppConfig, MockAdjustmentConfig, MockVlaConfig
from robot_app.interlock import MotionBlock, TaskSlot
from robot_app.navigation import MockNavigationAdapter
from robot_app.operator import FixedOperator
from robot_app.orchestrator import Orchestrator

PICK = PickUpAllCommand(table_id="table_B", object="cup")
GO = NavigateCommand(table_id="table_B")


def make_config(**overrides) -> AppConfig:
    data = {
        "tables": {"table_A": {"aliases": ["table a"]}, "table_B": {"aliases": ["table b"]}},
        "objects": {"cup": {"aliases": ["cup", "cups", "mug", "mugs"], "vla_task": "pick up all the cups on the table"}},
        # Short timeouts so the timeout scenarios finish quickly.
        "navigation": {"ack_timeout_s": 0.3, "execution_timeout_s": 0.5, "cancel_timeout_s": 0.3, "max_response_age_s": 5},
    }
    data.update(overrides)
    return AppConfig.model_validate(data)


def http_config(base_url: str, navigation: Optional[dict] = None, http: Optional[dict] = None, **overrides) -> AppConfig:
    """The HTTP adapter against a local fake service, with timeouts short enough for tests."""
    nav = {
        "adapter": "http", "ack_timeout_s": 1, "execution_timeout_s": 3, "cancel_timeout_s": 0.5, "max_response_age_s": 5,
        "http": {"base_url": base_url, "poll_interval_s": 0.02, "request_timeout_s": 0.5, "submit_retries": 2,
                 "connection_loss_timeout_s": 0.4, **(http or {})},
        **(navigation or {}),
    }
    tables = {"table_A": {"aliases": ["table a"], "navigation_region": "coffee_table"},
              "table_B": {"aliases": ["table b"], "navigation_region": "computer_table"}}
    return make_config(navigation=nav, tables=overrides.pop("tables", tables), **overrides)


class Rig:
    """An orchestrator wired to mocks, with one shared list recording the order things were called in."""

    def __init__(self, outbound="success", return_="success", cancel="confirmed", adjustment="ready", vla="completed",
                 cleared: Optional[bool] = True, travel_ready: Optional[bool] = True, config: Optional[AppConfig] = None,
                 capture_fails=False, inject_stale=False, nav_ready=True, navigation=None):
        self.calls: list[str] = []
        rig = self

        class Nav(MockNavigationAdapter):
            def send_goal(self, request):
                rig.calls.append(f"nav_goal:{request.target_type.value}:{request.target_id}")
                super().send_goal(request)

            def send_cancel(self, request):
                rig.calls.append(f"nav_cancel:{request.operation_id}")
                return super().send_cancel(request)

        class Adjust(MockAdjustmentAdapter):
            def run(self, task_id, table_id, table_args):
                rig.calls.append(f"adjust:{table_id}")
                return super().run(task_id, table_id, table_args)

        class Vla(MockVlaAdapter):
            def run(self, task_id, instruction):
                rig.calls.append("vla_run")
                return super().run(task_id, instruction)

            def prepare_for_travel(self):
                rig.calls.append("prepare_for_travel")
                return super().prepare_for_travel()

        class BackOff(MockBackOffAdapter):
            def run(self, task_id):
                rig.calls.append("back_off")
                return super().run(task_id)

        class Asked(FixedOperator):
            def __init__(self, name, answer):
                super().__init__(answer)
                self._name = name

            def confirm(self, question):
                rig.calls.append(self._name)
                return super().confirm(question)

        self.config = config or make_config()
        # Any adapter can be plugged in; by default the mock, listing the configured tables as its regions.
        self.nav = navigation or Nav(
            outbound=outbound, return_=return_, cancel=cancel, step_delay_s=0.01, capture_fails=capture_fails,
            inject_stale=inject_stale, ready=nav_ready,
            regions=[self.config.navigation_region(table_id) for table_id in self.config.tables],
        )
        self.adjust = Adjust(MockAdjustmentConfig(outcome=adjustment, duration_s=0))
        self.vla = Vla(MockVlaConfig(outcome=vla, duration_s=0))
        self.back_off = None
        if self.config.back_off.adapter == "mock":
            self.back_off = BackOff(self.config.back_off.model_copy(
                update={"mock": self.config.back_off.mock.model_copy(update={"duration_s": 0})}))
        self.cleared = Asked("ask_cleared", cleared)
        self.travel = Asked("ask_travel_ready", travel_ready)
        self.block = MotionBlock(None)
        self.slot = TaskSlot(None)
        self.orchestrator = Orchestrator(self.config, self.nav, self.adjust, self.vla, self.cleared, self.travel,
                                         slot=self.slot, block=self.block, log_dir=None, back_off=self.back_off)

    def run(self, command=PICK):
        return self.orchestrator.run(command)

    def events(self, kind):
        return self.orchestrator.last_log.of_kind(kind)

    def stage_names(self, report, status="ok"):
        return [s.stage for s in report.stages if s.status == status]


@pytest.fixture
def rig():
    return Rig
