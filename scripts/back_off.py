#!/usr/bin/env python3
"""Reverse the XLeRobot base straight back (-x) a short distance, then stop and verify the stop.

Run with the XLeRobot environment's Python (it needs lerobot and xlerobot_table_alignment). The robot
application runs it between the work at the table and the return leg, while room-map has freed the wheel
port, so the tray clears the table before navigation turns the robot.

Open loop: one velocity pulse of distance / speed seconds, built on the same BaseController the alignment
uses. The stop runs even on Ctrl-C or SIGTERM.

Exit codes (as align_to_table.py):
  0  backed off; final stop confirmed            prints "BACKED_OFF ..."
  1  refused or interrupted; nothing moved, or the stop after moving was confirmed
  2  the final stop was NOT confirmed: cut base power
"""

from __future__ import annotations

import argparse
import logging
import signal
import sys

MAX_DISTANCE_M = 0.30
MAX_SPEED_MPS = 0.08

logger = logging.getLogger("back_off")


def _raise_interrupt(signum, _frame):
    raise KeyboardInterrupt(f"signal {signum}")


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--port", required=True, help="Wheel serial port")
    p.add_argument("--distance", type=float, required=True, help=f"metres to reverse, (0, {MAX_DISTANCE_M}]")
    p.add_argument("--speed", type=float, default=0.05, help=f"m/s, (0, {MAX_SPEED_MPS}]")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not 0 < args.distance <= MAX_DISTANCE_M or not 0 < args.speed <= MAX_SPEED_MPS:
        print(f"REFUSED: distance must be in (0, {MAX_DISTANCE_M}] m and speed in (0, {MAX_SPEED_MPS}] m/s")
        return 1
    signal.signal(signal.SIGTERM, _raise_interrupt)
    signal.signal(signal.SIGHUP, _raise_interrupt)

    from xlerobot_table_alignment.base import (
        BASE_RADIUS_M,
        WHEEL_RADIUS_M,
        BaseController,
        BaseLimits,
        BaseStopError,
        open_wheel_bus,
    )

    duration = args.distance / args.speed
    try:
        bus = open_wheel_bus(args.port)
    except KeyboardInterrupt:
        print("INTERRUPTED before the wheels were opened")
        return 1
    except Exception as e:
        print(f"REFUSED: could not open the wheel bus on {args.port}: {e}")
        return 1
    base = BaseController(
        bus, wheel_radius=WHEEL_RADIUS_M, base_radius=BASE_RADIUS_M,
        limits=BaseLimits(max_vx_mps=args.speed, max_vy_mps=0.0, max_omega_degps=0.0, max_pulse_s=duration),
    )
    exit_code = 1
    try:
        print(f"Reversing {args.distance:.3f} m at {args.speed:.3f} m/s ({duration:.1f} s)")
        result = base.move_base_for(-args.speed, 0.0, 0.0, duration)
        moved = args.speed * (result.elapsed_s or 0.0)
        print(f"BACKED_OFF commanded {moved:.3f} m in {result.elapsed_s:.2f} s; stop confirmed")
        exit_code = 0
    except KeyboardInterrupt:
        logger.info("Interrupted")
    except BaseStopError:
        exit_code = 2
    except Exception as e:  # the stop below still runs; no traceback, so the caller can trust exit 1
        print(f"FAILED: {e!r}")
    finally:
        stop = base.stop_base()
        if not stop.confirmed:
            logger.critical("Final stop not confirmed - CUT BASE POWER")
            exit_code = 2
        try:
            bus.disconnect(disable_torque=True)
        except Exception:
            logger.exception("Disconnect / torque disable failed")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
