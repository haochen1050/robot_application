# Navigation contract

**Status: implemented** against the VLN navigation HTTP API, `api_version` `1.0`, as written in room-map
`web/nav_api.py` (branch `feature/vln-navigation-api`) and `docs/NAVIGATION_API.md`. The adapter is tested against a
fake service and against the real `nav_api.py` code with a stand-in simulator. Against the deployed service only
`GET /health` and `GET /regions` have been sent. Physical mode is not verified. See
[INTEGRATION_STATUS.md](INTEGRATION_STATUS.md).

## Where each part lives

| File | Role |
| --- | --- |
| `src/robot_app/navigation/contract.py` | The application's navigation types. No HTTP |
| `src/robot_app/navigation/client.py` | `NavigationClient`: every rule in [Rules the application enforces](#rules-the-application-enforces) |
| `src/robot_app/navigation/real.py` | `HttpNavigationAdapter`: URLs, status codes, body shapes, retries, polling |
| `src/robot_app/navigation/mock.py` | `MockNavigationAdapter`: the same interface, simulated, still the default |
| `src/robot_app/navigation/base.py` | `NavigationAdapter`, the interface both adapters implement |

The orchestrator never sees HTTP. It sees `NavReadiness` and `NavOutcome`.

## Routes

`navigation.http.base_url` already ends in `/api/v1`. The adapter appends only the route.

| Route | Used for |
| --- | --- |
| `GET /health` | `CHECK_NAVIGATION` and `doctor`: `ready` and the effective `execution_mode`. Also `tracking_live`, `bridge_connected` and `base_port_held` when reported (room-map branch `feature/robot-app-integration`); a physical check needs `tracking_live` and `base_port_held` true |
| `GET /regions` | `CHECK_NAVIGATION` and `doctor`: region ids |
| `POST /navigation` | Submit a goal |
| `GET /navigation/{operation_id}` | Progress and final result, polled every `poll_interval_s` (default 0.5 s) |
| `POST /navigation/{operation_id}/cancel` | Cancel |
| `POST /base/release` | With `navigation.base_handover`: stage `RELEASE_BASE`, after the outbound leg. Confirmed only by `ok: true` and `base_port_held: false` |
| `POST /base/acquire` | With `navigation.base_handover`: stage `ACQUIRE_BASE`, before the return leg. Confirmed only by `ok: true` and `base_port_held: true`. The return goal is not sent otherwise |

## Requests

### Navigate to a table

The application request `NavigationRequest(target_type=TABLE, target_id="table_B", capture_start_reference=...)`
becomes this body:

```json
{
  "api_version": "1.0",
  "task_id": "task_20261119_101500_1a2b3c4d",
  "operation_id": "nav_001_9f8e7d6c",
  "execution_mode": "simulation",
  "target": {"type": "REGION", "id": "computer_table"},
  "capture_start_reference": "task_20261119_101500_1a2b3c4d_start"
}
```

- `TargetType.TABLE` becomes `"REGION"`. The region id comes from `tables.<id>.navigation_region`.
- `capture_start_reference` is sent on the outbound leg of a pick-up command only. A navigation-only command
  leaves it out.
- `execution_mode` is `navigation.expected_execution_mode`, or `"auto"` when `navigation.http.request_mode` is
  `auto`. See [Execution mode](#execution-mode).

### Return to the start

```json
{
  "api_version": "1.0",
  "task_id": "task_20261119_101500_1a2b3c4d",
  "operation_id": "nav_002_0a1b2c3d",
  "execution_mode": "simulation",
  "target": {"type": "SAVED_START", "id": "task_20261119_101500_1a2b3c4d_start"}
}
```

Same task id, new operation id, no `capture_start_reference`. `NavigationRequest` refuses a `SAVED_START`
request that also captures.

### Cancel

`POST /navigation/{operation_id}/cancel`, no body. The answer is a progress or final snapshot of the operation,
handled like a poll. Sending the cancel is logged as `nav_cancel_requested`. Confirmation is a separate event; see
[Rules the application enforces](#rules-the-application-enforces).

### Task and operation ids

One task id covers the whole pipeline: `task_<date>_<time>_<8 hex>`. Each leg gets a new operation id,
`nav_<leg number>_<8 hex>`. The service keeps every operation id for as long as it runs, across application runs,
so the ids carry a random part. Before this change they were `nav_001`, `nav_002` in every run, which the service
would refuse as `ID_CONFLICT` from the second run on.

## Answers to a goal

| HTTP answer | Becomes |
| --- | --- |
| 202, or 200 for an identical re-POST of the same operation id | Accepted `GoalAck` |
| 4xx with an acknowledgement body (`accepted: false`, `error_code`, `message`) | Rejected `GoalAck`. Nothing moved |
| 4xx without one (invalid JSON, wrong URL) | `NavigationError`, outcome `SEND_FAILED`. Nothing moved |
| Timeout, connection error, or 5xx | Repeated, see [Submission retry](#submission-retry). If every attempt fails: `NavigationSubmitUncertainError`, outcome `SUBMIT_UNCERTAIN` |
| 2xx with a body that does not parse | `NavigationSubmitUncertainError` |

Rejection codes from `nav_api.py`: `INVALID_REQUEST` (400), `MODE_MISMATCH`, `NOT_READY`, `UNKNOWN_TARGET`,
`INVALID_START_REFERENCE`, `START_REFERENCE_EXISTS` (422), `BUSY`, `ID_CONFLICT` (409). Every one is a rejection.
The application does not retry a rejected goal.

## Poll answers

The poll body has the acknowledgement's identity fields plus `sequence`, `status`, `phase`, `goal_reached`,
`base_stopped`, `control_released`, `error_code` and `message`.

| `status` | Becomes |
| --- | --- |
| `RUNNING`, `CANCELLING` | `ExecutionFeedback`. Neither means anything stopped |
| `SUCCEEDED`, `FAILED`, `CANCELLED` | `FinalResult` |

`phase` is kept as a string: `PLANNING`, `MOVING`, `TURNING`, `RECOVERING`, `STOPPING`, `IDLE`, or anything new.

The adapter hands a poll answer on only when something other than the timestamp changed, so the task log gets one
event per change. It hands a final result on once, then stops polling. A 404 for an accepted operation raises
`NavigationConnectionLostError` at once.

### Checks at the boundary

`real.py` checks every acknowledgement and poll body before it becomes a contract type. A body that fails is
dropped and logged as `nav_response_malformed`. It is never repaired or guessed at.

| Field | Rule |
| --- | --- |
| `api_version` | Required, exactly `"1.0"` |
| `task_id`, `operation_id`, `timestamp` | Required strings. Ids are passed through unchanged, so the client's matching ignores foreign ones |
| `accepted` (acknowledgement) | Required boolean. Must be true on 2xx and false on 4xx |
| `status`, `phase`, `sequence` (poll) | Required. `status` must be one of the five values. `sequence` must be an integer, not a boolean |
| `execution_mode`, `message`, `error_code`, `start_reference` | Optional strings |
| `goal_reached`, `base_stopped`, `control_released` | Optional booleans. Missing or null is unknown, never true |

## Rules the application enforces

These live in `client.py` and `orchestrator.py` and apply to the mock and the HTTP adapter alike.

| Rule | Behaviour |
| --- | --- |
| Readiness | Before the first goal of every task, stage `CHECK_NAVIGATION` needs `ready` true, the reported mode equal to the expected mode, and the table's region in the region list. Unknown fails. No goal is sent otherwise |
| Handover | Adjustment starts, or a return counts as complete, only when `status` is `SUCCEEDED` and `goal_reached`, `base_stopped` and `control_released` are all true (`FinalResult.handover_ready`) |
| Stop confirmed | A failed or cancelled leg counts as stopped only with `base_stopped` true and `control_released` true. Otherwise the application cancels |
| Unknown | A missing condition is unknown, never true |
| Execution mode | Every acknowledgement, feedback and final result for the operation must carry the expected `execution_mode`. A missing or different mode ends the leg as `MODE_MISMATCH`, then cancel. A mode that changes mid-operation is the same. Rejections are exempt, because nothing was accepted |
| Start reference | An accepted outbound goal must echo the requested `start_reference`. Otherwise the leg ends as `START_REFERENCE_UNCONFIRMED`, then cancel |
| Matching | A response is used only if both `task_id` and `operation_id` match. Others are logged as `nav_response_ignored` |
| Freshness | A response older than `max_response_age_s` (default 5 s) is ignored. For an acknowledgement the age is measured from the moment the goal was sent, because a replayed acknowledgement carries the original acceptance time. Clocks must agree within that margin |
| Timeouts | Acknowledgement within `ack_timeout_s`, final result within `execution_timeout_s`, cancel confirmation within `cancel_timeout_s` |
| Cancel | Sending a cancel and confirming it are separate events. `CANCELLING`, or the cancel answer itself, is not confirmation. Confirmation is a final result with `base_stopped` and `control_released` true |
| Motion block | If a stop is not confirmed, the motion block is set and no task starts until an operator clears it |

### Outcomes

| `NavOutcomeKind` | Meaning | Cancel sent |
| --- | --- | --- |
| `HANDOVER_READY` | Arrived, stopped, released | No |
| `REJECTED` | Navigation refused the goal | No |
| `SEND_FAILED` | Navigation answered and did not accept it | No |
| `FAILED`, `CANCELLED` | Navigation ended the operation | Only if stop and release are not both confirmed |
| `COMPLETION_UNCONFIRMED` | `SUCCEEDED`, but a handover condition is false or unknown | Only if stop and release are not both confirmed |
| `SUBMIT_UNCERTAIN` | No usable answer to the goal | Yes |
| `NO_ACKNOWLEDGEMENT`, `EXECUTION_TIMEOUT` | Timed out | Yes |
| `MODE_MISMATCH`, `START_REFERENCE_UNCONFIRMED` | Accepted, but not trusted | Yes |
| `CONNECTION_LOST` | Service unreachable for `connection_loss_timeout_s`, or 404 for the accepted operation | Yes |
| `INTERRUPTED` | Ctrl-C during the leg | Yes |

After a cancel, the leg is confirmed stopped only by a final result with both flags true. Anything else sets the
motion block. A timeout, a lost connection or an unanswered submission never counts as stopped.

## Execution mode

`navigation.expected_execution_mode` is `simulation` (default) or `physical`. `physical` needs the `http` adapter
and counts as real robot motion, so it needs `safety.allow_real_motion: true` and `--confirm-real-motion`.

`navigation.http.request_mode` sets what goals send:

- `expected` (default) sends the expected mode. The service then refuses the goal without moving
  (`MODE_MISMATCH` or `NOT_READY`) when its ARM state selects another mode. With `"auto"` it would start the goal
  in whatever mode ARM selects, and the client would cancel it only after the acknowledgement arrives.
- `auto` sends `"auto"`. The client still refuses any response in another mode.

In `simulation` the service drives its virtual robot only. The application then refuses a real adjustment or a
real VLA stage at configuration load. The one exception is the bench override
`safety.allow_real_stages_without_navigation_motion`, which is valid with the mock adapter only.

## Submission retry

After a timeout, a connection error or a 5xx, the adapter repeats the POST at most `submit_retries` times (default
2). Every attempt carries the same operation id and the byte-identical body, so the service answers a repeat of an
accepted goal with the original acknowledgement and starts nothing new. The adapter never mints a new operation id.
A cancel POST is repeated the same way.

If no attempt gets an answer, the outcome is `SUBMIT_UNCERTAIN`. The goal may have been accepted, so the
application cancels. The leg counts as stopped only if the cancel returns a final result with both flags true.
If the service does not know the operation (404), the stop is not confirmed and the motion block is set.

## Lost service and restarts

The service keeps operations and start references in memory only, and `/health` carries no server or map
identity. `session_id()` therefore returns `None`, and the application cannot detect a restart from `/health`.
It detects one in two ways:

- A poll of an accepted operation answers 404. The leg ends as `CONNECTION_LOST` at once.
- A return goal names a start reference the service no longer has. The service rejects it with
  `INVALID_START_REFERENCE`. The task fails at `RETURN_TO_START`. The application never substitutes another
  location.

Polls that fail (connection error, timeout, non-200, malformed body) for `connection_loss_timeout_s` (default
10 s) also end the leg as `CONNECTION_LOST`. After `CONNECTION_LOST` or `SUBMIT_UNCERTAIN` on the return leg, the
task's start reference is marked invalid (`start_reference_invalidated` in the task log).

## Handover guarantee required from navigation

The adjustment controller writes wheel velocities directly. The application starts it as soon as a final result
satisfies `handover_ready`. Navigation must therefore stop commanding the base before it reports
`control_released: true`, and must not command it again for that operation. `nav_api.py` documents
`control_released` but does not define what releases the wheels physically. In v1.1.0 the bridge keeps the
wheel port. With `navigation.base_handover` the application asks navigation to free the port before the
adjustment and to take it back before the return. If a task ends while the port is released, the report says
so (`WHEEL PORT: still released ...`).

`nav_api.py` reports `SUCCEEDED` with `goal_reached: true` whenever the simulator's goal is cleared and the base is
stopped (`_refresh_live`). It does not compare the pose with the target. Anything else that clears the goal, such as
the UI **STOP**, reads as an arrival too. The application cannot tell the difference. This is read from the code,
not observed. On `feature/robot-app-integration` the final status follows the simulator's reason for ending the
goal, and only a real arrival is `SUCCEEDED`.

## The mock

`MockNavigationAdapter` implements the same interface and is still the default. Every response it produces
reports `execution_mode: simulation`. Its accepted acknowledgement echoes the start reference, and its final results
carry `control_released`. Its readiness lists the configured tables as regions. `navigation.mock.ready: false`
makes `CHECK_NAVIGATION` fail.
