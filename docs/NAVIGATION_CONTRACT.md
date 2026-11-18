# Navigation contract

**Status: proposed.** The navigation repository is not available. Nothing in this document describes an
existing navigation capability. It is the contract the application is written against and the mock implements,
and it must be implemented in, or mapped onto, the navigation repository when that arrives.

The contract does not assume ROS2 or any transport. Messages are plain objects, shown here as JSON. The code is
in `src/robot_app/navigation/contract.py`.

## Requests (application → navigation)

### Navigate to a table

```json
{
  "task_id": "task_001",
  "operation_id": "nav_001",
  "target_type": "TABLE",
  "target_id": "table_B",
  "capture_start_reference": "task_001_start"
}
```

`capture_start_reference` is optional. A navigation-only command leaves it out.

### Return to the task's starting pose

```json
{
  "task_id": "task_001",
  "operation_id": "nav_002",
  "target_type": "SAVED_START",
  "target_id": "task_001_start"
}
```

### Cancel the active operation

```json
{
  "task_id": "task_001",
  "operation_id": "nav_001",
  "reason": "no final result within 300 s"
}
```

There is no separate cancel response. Cancellation is confirmed by a **final result** for the same
`operation_id` with `base_stopped: true` (normally with status `CANCELLED`). Until that arrives the application
treats the robot as possibly moving.

## Responses (navigation → application)

Every response carries `task_id`, `operation_id` and `timestamp` (ISO 8601, UTC). The examples in the project
README omit the timestamp; it is required.

### 1. Goal acknowledgement

```json
{
  "task_id": "task_001",
  "operation_id": "nav_001",
  "timestamp": "2026-11-16T10:00:00.120Z",
  "accepted": true,
  "message": "Goal accepted"
}
```

A rejection (`accepted: false`) must give the reason in `message`. Acceptance does not mean arrival.

### 2. Execution feedback

```json
{
  "task_id": "task_001",
  "operation_id": "nav_001",
  "timestamp": "2026-11-16T10:00:03.500Z",
  "status": "RUNNING",
  "phase": "MOVING",
  "message": "Moving toward table B"
}
```

Suggested phases: `PLANNING`, `MOVING`, `RECOVERING`, `STOPPING`. `phase` is a free string, so navigation can add
others. No pose, distance or velocity is required. Extra fields are kept and logged, not rejected.

### 3. Final result

```json
{
  "task_id": "task_001",
  "operation_id": "nav_001",
  "timestamp": "2026-11-16T10:00:41.900Z",
  "status": "SUCCEEDED",
  "goal_reached": true,
  "base_stopped": true,
  "error_code": null,
  "message": "Target reached and robot stopped"
}
```

Terminal statuses: `SUCCEEDED`, `FAILED`, `CANCELLED`.

## Rules the application enforces

These live in `navigation/client.py` and apply to any adapter.

| Rule | Behaviour |
| --- | --- |
| Arrival | Adjustment starts, or a return counts as complete, only when `status` is `SUCCEEDED` **and** `goal_reached` is true **and** `base_stopped` is true |
| Unknown | A missing `goal_reached` or `base_stopped` is unknown, never true |
| Matching | A response is used only if both `task_id` and `operation_id` match the operation in progress. Others are logged as `nav_response_ignored` |
| Freshness | A response older than `navigation.max_response_age_s` (default 5 s) is ignored. This needs the navigation clock and the application clock to agree to within that margin |
| Acknowledgement | Must arrive within `ack_timeout_s` (default 5 s) |
| Completion | A final result must arrive within `execution_timeout_s` (default 300 s) |
| Timeout | Says nothing about whether the robot stopped. The application sends a cancel and waits for confirmation |
| Malformed | A response without IDs or timestamp, or a rejection without a reason, does not parse (`parse_response` raises `MalformedResponseError`). The adapter must drop and log it, not guess |

## Required handover guarantee

**Navigation must stop issuing motion commands before it reports `SUCCEEDED` with `base_stopped: true`**, and must
not issue any more for that operation afterwards. The adjustment controller writes wheel velocities directly to
the same motors, and the application starts it as soon as the final result arrives. There is no extra feedback
field for this: it is a guarantee the navigation integration has to give.

The same holds for `FAILED` and `CANCELLED` results that report `base_stopped: true`.

## Starting-pose handling

Navigation pose access is not available, so the application never sees a pose. It uses an opaque name, the start
reference, unique per task: `<task_id>_start`.

Proposed behaviour, which navigation must implement:

1. The outbound request carries `capture_start_reference`. Navigation captures the robot's current pose **before
   moving** and stores it under that name.
2. Accepting the request means the pose was captured.
3. If capture fails, navigation rejects the request and does not move.
4. The return request names the same reference as its `SAVED_START` target.
5. A reference belongs to one navigation map or session. If that changes, the reference is invalid.

On the application side:

- The reference is recorded when the outbound goal is accepted, with the adapter's `session_id()`.
- Before the return, the application compares the current `session_id()`. If it changed, the return fails with
  "start reference no longer valid". **The application never substitutes a fixed home location.**
- A return request for a reference navigation does not know must be rejected by navigation.

The mock simulates all of this. A real `session_id()` needs something from navigation that changes when the map
is reloaded or localisation is reset; that is an open point for the integration.

## Replacing the mock

The mock and the real adapter implement the same interface, `NavigationAdapter` in `navigation/base.py`:

| Method | What the real adapter must do |
| --- | --- |
| `describe()` | One line for the startup banner: what it is connected to |
| `session_id()` | A value that changes when the navigation map or session changes, or `None` if navigation cannot say |
| `send_goal(request)` | Send `request.to_wire()` over the transport. Return immediately. Raise `NavigationError` if it could not be sent |
| `send_cancel(request)` | Send the cancel. Return `False` if cancelling is unsupported |
| `receive(timeout_s)` | Return the next response as a typed object, or `None` after the timeout. Use `parse_response(dict)` to convert a decoded message |
| `close()` | Release the transport |

Steps:

1. Read the navigation repository's actual interface first. Decide how each request and response maps onto it. If
   navigation exposes something different (an action server, a REST call, a blocking function), do the mapping
   inside the adapter, including generating timestamps for responses it synthesises.
2. Implement the start-reference behaviour in navigation, or map it: for example the adapter reads the current
   pose from navigation on an outbound goal and stores it itself. Either way, keep rule 3 above: no capture, no
   motion.
3. Confirm the handover guarantee with whoever owns navigation, and how `base_stopped` is measured.
4. Fill in `src/robot_app/navigation/real.py`. Today its constructor raises `NavigationNotConfiguredError`.
   Adapter settings come from `navigation.real` in the configuration.
5. Set `navigation.adapter: real`.
6. Run the pipeline tests against the new adapter with a simulated navigation backend before the robot.
   `tests/conftest.py` builds the orchestrator from adapters, so the same scenarios can be reused.
7. Extend the real-motion gate: `AppConfig.moves_robot` in `config.py` does not yet count navigation, because the
   only navigation is the mock. Add it when the real adapter exists.

Nothing else changes. The orchestrator, timeouts, routing and failure handling do not know which adapter is in
use.
