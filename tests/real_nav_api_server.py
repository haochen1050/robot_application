"""Serves room-map's real ``web/nav_api.py`` on 127.0.0.1 with a stand-in simulator, for test_real_nav_api.py.

Run with room-map's Python and PYTHONPATH=<room-map>, PYTHONDONTWRITEBYTECODE=1. room-map is imported, never
written to. Prints "PORT <n>" for an ephemeral port, then serves until terminated. Nothing moves: the
simulator object only records what nav_api.py asked of it (GET /test/sim).

  python real_nav_api_server.py [execution_mode]      # default: auto, as deployed
"""

from __future__ import annotations

import socket
import sys
from types import SimpleNamespace

import uvicorn
from fastapi import FastAPI
from web import nav_api


class Region:
    def __init__(self, stable_id: str, label: str, front_point: tuple[float, float], front_angle: float) -> None:
        self.stable_id = stable_id
        self.label = label
        self.source = "manual"
        self.front_point = front_point
        self.front_angle = front_angle


class Regions:
    def __init__(self, regions: list[Region]) -> None:
        self._regions = regions

    def get_all(self) -> list[Region]:
        return list(self._regions)

    def get_by_id(self, region_id: str):
        return next((r for r in self._regions if r.stable_id == region_id), None)


class StandInSimulator:
    """The attributes nav_api.py uses. A goal arrives after a few status reads."""

    PHASES = ("PLANNING", "MOVING", "MOVING", "TURNING")

    def __init__(self) -> None:
        self.real_robot_armed = False  # DISARMED: with execution_mode auto the effective mode is simulation
        self.tracking_enabled = False
        self.tracking_source = None
        self.region_manager = Regions([
            Region("home", "home", (0.0, 0.0), 0.0),
            Region("coffee_table", "Coffee Table", (2.0, 1.0), 90.0),
            Region("computer_table", "Computer Table", (3.0, -1.0), 180.0),
        ])
        self.robot = SimpleNamespace(x=0.5, y=0.25, heading=45.0)
        self.navigate_calls: list[dict] = []
        self.stop_calls = 0
        self._goal = None
        self._step = 0
        # As SimulatorCore since the robot-app integration branch: why the last goal ended, and a goal counter.
        self.nav_end_reason = None
        self.nav_generation = 0

    def api_navigate(self, x, y, face_heading=None, closed_loop=False) -> bool:
        self.navigate_calls.append({"x": x, "y": y, "face_heading": face_heading, "closed_loop": closed_loop})
        self._goal, self._step = (x, y, face_heading), 0
        self.nav_generation += 1
        self.nav_end_reason = None
        return True

    def api_nav_status(self) -> dict:
        if self._goal is not None and self._step >= len(self.PHASES):
            x, y, heading = self._goal
            self.robot.x, self.robot.y = x, y
            self.robot.heading = heading if heading is not None else self.robot.heading
            self._goal = None
            self.nav_end_reason = "arrived"
        if self._goal is None:
            return dict(goal_active=False, phase="IDLE", moving=False, stopped=True, has_path=False)
        phase = self.PHASES[self._step]
        self._step += 1
        moving = phase != "PLANNING"
        return dict(goal_active=True, phase=phase, moving=moving, stopped=not moving, has_path=moving)

    def api_stop(self) -> None:
        self.stop_calls += 1
        self._goal = None
        self.nav_end_reason = "cancelled"


class StandInBridge:
    """room-map's BridgeLink as nav_api.py uses it: a connected bridge that obeys port requests at once."""

    def __init__(self) -> None:
        self.port_open = True
        self.sent: list[dict] = []

    def state(self) -> dict:
        return {"connected": True, "port_open": self.port_open, "dry_run": False}

    def send(self, msg: dict) -> None:
        self.sent.append(msg)
        if msg.get("type") == "port":
            self.port_open = bool(msg["open"])


def main() -> None:
    mode = sys.argv[1] if len(sys.argv) > 1 else "auto"
    sim = StandInSimulator()
    bridge = StandInBridge()
    app = FastAPI()
    nav_api.register(app, lambda: sim, {"execution_mode": mode}, bridge=bridge)

    @app.get("/test/sim")
    def sim_state():
        return {"navigate_calls": sim.navigate_calls, "stop_calls": sim.stop_calls, "bridge_sent": bridge.sent}

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    print(f"PORT {listener.getsockname()[1]}", flush=True)
    uvicorn.Server(uvicorn.Config(app, log_level="warning")).run(sockets=[listener])


if __name__ == "__main__":
    main()
