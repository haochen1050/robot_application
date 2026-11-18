"""Command line for the robot pipeline.

  robot-app run "Pick up all cups at table B"
  robot-app run --json '{"intent": "navigate", "table_id": "table_B"}'
  robot-app parse "Go to table A"            # parse and validate only, nothing runs
  robot-app shell                            # one command per line
  robot-app doctor                           # check configuration, Ollama and the adapters
  robot-app status | clear-motion-block
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from pydantic import ValidationError

from .app import RealMotionNotConfirmedError, RobotApplication
from .commands import COMMAND_ADAPTER
from .config import AppConfig, find_default_config, load_config
from .interlock import MotionBlock
from .navigation import NavigationNotConfiguredError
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
    except (NavigationNotConfiguredError, RealMotionNotConfirmedError) as e:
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
    if config.navigation.adapter == "mock":
        line(True, "MOCK adapter selected (the navigation repository is not available)")
    else:
        line(False, "adapter 'real' selected, but it is an unimplemented placeholder")

    # The real adapters are always checked, so this also shows what is missing before switching to them.
    from .adapters import AlignToTableAdapter, LerobotRolloutAdapter

    for title, selected, adapter in (
        ("Adjustment (align_to_table.py)", config.adjustment.adapter == "align_to_table",
         AlignToTableAdapter(config.adjustment.align_to_table, Path(config.log_dir))),
        ("VLA (lerobot-rollout + pi0.5)", config.vla.adapter == "lerobot_rollout",
         LerobotRolloutAdapter(config.vla.lerobot_rollout, Path(config.log_dir))),
    ):
        print(f"{title} - {'SELECTED' if selected else 'not selected (mock in use)'}")
        found = adapter.preflight()
        if not found:
            line(True, "ready to be selected")
        for problem in found:
            if selected:
                line(False, problem)
            else:
                print(f"  [--] {problem}")
    blocked = MotionBlock(config.runtime_dir).get()
    print("Motion block")
    line(blocked is None, "not set" if blocked is None else f"SET by {blocked.get('task_id')}: {blocked.get('reason')}")
    return 1 if problems else 0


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
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
