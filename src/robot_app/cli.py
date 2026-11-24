"""Command line for the robot pipeline.

  robot-app run "Pick up all cups at table B"
  robot-app run --json '{"intent": "navigate", "table_id": "table_B"}'
  robot-app parse "Go to table A"            # parse and validate only, nothing runs
  robot-app shell                            # one command per line
  robot-app doctor                           # check configuration, Ollama, navigation and the adapters
  robot-app status | clear-motion-block
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from pydantic import ValidationError

from .app import RealMotionNotConfirmedError, RobotApplication, build_navigation
from .commands import COMMAND_ADAPTER
from .config import AppConfig, find_default_config, load_config
from .interlock import MotionBlock
from .ollama_client import OllamaClient, OllamaError
from .parser import ParseError, TaskParser
from .validation import validate


def _load(args) -> AppConfig:
    path = Path(args.config) if args.config else find_default_config()
    if path is None or not path.exists():
        raise SystemExit(f"Configuration not found: {args.config or 'config/default.yaml'}")
    try:
        return load_config(path)
    except (ValidationError, ValueError) as e:
        raise SystemExit(f"Invalid configuration {path}:\n{e}")


def _build(args, config: AppConfig) -> RobotApplication:
    try:
        return RobotApplication(config, confirm_real_motion=args.confirm_real_motion)
    except RealMotionNotConfirmedError as e:
        raise SystemExit(f"Cannot start: {e}")


def _show(report, as_json: bool) -> int:
    print(json.dumps(report.to_dict(), indent=2) if as_json else report.summary())
    return 0 if report.success else 1


def cmd_run(args) -> int:
    config = _load(args)
    app = _build(args, config)
    print(app.banner(), file=sys.stderr)
    try:
        if args.json:
            try:
                command = COMMAND_ADAPTER.validate_json(args.json)
            except ValidationError as e:
                raise SystemExit(f"Not a valid typed command:\n{e}")
            report = app.run_command(command)
        else:
            if not args.text:
                raise SystemExit("Give a command in words, or --json for a typed command")
            report = app.run_text(" ".join(args.text))
        return _show(report, args.report_json)
    finally:
        app.close()


def cmd_shell(args) -> int:
    config = _load(args)
    app = _build(args, config)
    print(app.banner())
    print("Type a command (for example: Pick up all cups at table B). Empty line or Ctrl-D quits.")
    try:
        while True:
            try:
                text = input("robot> ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if not text or text in ("quit", "exit"):
                break
            _show(app.run_text(text), args.report_json)
    finally:
        app.close()
    return 0


def cmd_parse(args) -> int:
    config = _load(args)
    parser = TaskParser(OllamaClient(config.ollama.base_url, config.ollama.model, config.ollama.timeout_s))
    text = " ".join(args.text)
    try:
        intent = parser.parse(text)
    except ParseError as e:
        print(f"PARSE FAILED: {e}")
        return 1
    print(f"parsed   : {intent.model_dump_json()}")
    checked = validate(intent, text, config)
    if checked.ok:
        print(f"command  : {checked.command.model_dump_json()}")
        return 0
    print(f"REJECTED : {'; '.join(checked.errors)}")
    return 1


def cmd_doctor(args) -> int:
    config = _load(args)
    problems = 0

    def line(ok: bool, text: str) -> None:
        nonlocal problems
        problems += 0 if ok else 1
        print(f"  [{'ok' if ok else '!!'}] {text}")

    print("Configuration")
    line(True, f"tables: {', '.join(config.tables)}; objects: {', '.join(config.objects)}")
    line(True, f"simulated in this configuration: {', '.join(config.mock_components()) or 'nothing'}")
    print("Ollama")
    try:
        OllamaClient(config.ollama.base_url, config.ollama.model).check()
        line(True, f"{config.ollama.model} available at {config.ollama.base_url}")
    except OllamaError as e:
        line(False, str(e))
    print("Navigation")
    _doctor_navigation(config, line)

    # The real adapters are always checked, so this also shows what is missing before switching to them.
    from .adapters import AlignToTableAdapter, LerobotRolloutAdapter

    for title, selected, adapter in (
        ("Adjustment (align_to_table.py)", config.adjustment.adapter == "align_to_table",
         AlignToTableAdapter(config.adjustment.align_to_table, Path(config.log_dir))),
        ("VLA (lerobot-rollout + pi0.5)", config.vla.adapter == "lerobot_rollout",
         LerobotRolloutAdapter(config.vla.lerobot_rollout, Path(config.log_dir))),
    ):
        print(f"{title} - {'SELECTED' if selected else 'not selected (mock in use)'}")
        if isinstance(adapter, AlignToTableAdapter):
            found = adapter.preflight(port_released_first=config.navigation.base_handover)
            if selected and config.navigation.base_handover and not config.adjustment.align_to_table.dry_run:
                print("  [--] wheel port: navigation frees it at RELEASE_BASE; checked again just before the alignment")
        else:
            found = adapter.preflight()
        if not found:
            line(True, "ready to be selected")
        for problem in found:
            if selected:
                line(False, problem)
            else:
                print(f"  [--] {problem}")
    print("Back-off before the return leg")
    if config.back_off.adapter == "off":
        print("  [--] off: the return leg starts where the robot stands at the table")
    elif config.back_off.adapter == "mock":
        line(True, f"MOCK: {config.back_off.distance_m:.2f} m straight back (simulated, no robot motion)")
    else:
        from .adapters import WheelBackOffAdapter

        handover = config.navigation.base_handover
        line(True, f"REAL: {config.back_off.distance_m:.2f} m straight back (-x) at "
                   f"{config.back_off.wheels.speed_mps:.2f} m/s on {config.back_off.wheels.port}")
        if handover:
            print("  [--] wheel port: navigation frees it at RELEASE_BASE; checked again just before the back-off")
        for problem in WheelBackOffAdapter(config.back_off, Path(config.log_dir)).preflight(port_released_first=handover):
            line(False, problem)
    blocked = MotionBlock(config.runtime_dir).get()
    print("Motion block")
    line(blocked is None, "not set" if blocked is None else f"SET by {blocked.get('task_id')}: {blocked.get('reason')}")
    return 1 if problems else 0


def _doctor_navigation(config: AppConfig, line) -> None:
    """Read-only: the HTTP adapter's readiness query is GET /health and GET /regions, nothing else."""
    nav = config.navigation
    expected = nav.expected_execution_mode.value
    if nav.adapter == "mock":
        line(True, "MOCK adapter selected (simulated; no navigation service is contacted)")
    else:
        motion = " [REAL MOTION]" if config.navigation_moves_robot else ""
        line(True, f"HTTP adapter: {nav.http.base_url}; expected execution mode {expected}{motion}; "
                   f"goals request execution_mode '{nav.request_execution_mode}'")
    adapter = build_navigation(config)
    try:
        readiness = adapter.readiness()
    finally:
        adapter.close()
    reason = f" ({readiness.reason})" if readiness.reason else ""
    ready = "unknown" if readiness.ready is None else str(readiness.ready).lower()
    line(readiness.ready is True, f"ready: {ready}{reason}")
    line(readiness.execution_mode == expected,
         f"effective execution mode: {readiness.execution_mode or 'unknown'} (expected {expected})")
    if readiness.regions is None:
        line(False, "regions: unknown")
    else:
        line(True, f"regions: {', '.join(readiness.regions) or 'none'}")
    for name in ("tracking_live", "bridge_connected", "base_port_held"):
        value = getattr(readiness, name)
        shown = "not reported" if value is None else str(value).lower()
        # Required only for physical navigation; informational otherwise.
        line(value is True or expected != "physical", f"{name}: {shown}")
    if nav.base_handover:
        line(readiness.base_port_held is True,
             "base handover on: the wheel port is released at the table and acquired before returning"
             + ("" if readiness.base_port_held is True else
                " - NOT POSSIBLE: the bridge must hold the port (needs room-map feature/robot-app-integration "
                "and start_bridge.sh)"))
    for table_id in config.tables:
        region = config.navigation_region(table_id)
        found = readiness.regions is not None and region in readiness.regions
        line(found, f"{table_id} -> region '{region}': {'found' if found else 'NOT FOUND'}")


def cmd_status(args) -> int:
    config = _load(args)
    blocked = MotionBlock(config.runtime_dir).get()
    print(f"simulated: {', '.join(config.mock_components()) or 'nothing'}")
    print("motion block: " + ("not set" if blocked is None else json.dumps(blocked)))
    return 0


def cmd_clear(args) -> int:
    config = _load(args)
    block = MotionBlock(config.runtime_dir)
    blocked = block.get()
    if blocked is None:
        print("Motion block is not set.")
        return 0
    print(f"Motion block set by {blocked.get('task_id')}: {blocked.get('reason')}")
    if not args.yes:
        answer = input("Have you checked that the robot is stopped and safe? Type 'yes' to clear: ").strip().lower()
        if answer != "yes":
            print("Not cleared.")
            return 1
    block.clear()
    print("Motion block cleared.")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="robot-app", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", help="YAML configuration (default: config/default.yaml, all mock)")
    p.add_argument("--confirm-real-motion", action="store_true",
                   help="Required, with safety.allow_real_motion, before any real adjustment or VLA stage runs")
    p.add_argument("--report-json", action="store_true", help="Print the task report as JSON")
    p.add_argument("-v", "--verbose", action="store_true", help="Log every pipeline event to stderr")
    sub = p.add_subparsers(dest="command", required=True)
    sp = sub.add_parser("run", help="Run one command")
    sp.add_argument("text", nargs="*")
    sp.add_argument("--json", help="A typed command as JSON, skipping the language model")
    sp.set_defaults(func=cmd_run)
    sub.add_parser("shell", help="Read commands interactively").set_defaults(func=cmd_shell)
    sp = sub.add_parser("parse", help="Parse and validate a command without running it")
    sp.add_argument("text", nargs="+")
    sp.set_defaults(func=cmd_parse)
    sub.add_parser("doctor", help="Check configuration, Ollama and adapters").set_defaults(func=cmd_doctor)
    sub.add_parser("status", help="Show the motion block and what is simulated").set_defaults(func=cmd_status)
    sp = sub.add_parser("clear-motion-block", help="Clear the motion block after checking the robot")
    sp.add_argument("--yes", action="store_true")
    sp.set_defaults(func=cmd_clear)
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # httpx logs one line per request; with a poll every 0.5 s that buries the task events.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
