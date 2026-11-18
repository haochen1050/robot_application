Implement the robot pipeline using the available adjustment and VLA repositories. **The navigation repository is currently unavailable.** Define its integration contract and implement a mock navigation adapter so development can proceed.

Paths:

- Adjustment repository: `/home/hche984/determ/XLeRobot/software/examples/table_alignment`
- VLA repository: `please download a pi 0.5 model`
- Application repository: `The current folder`

## Architecture

Create a separate application repository containing:

- Typed command interface.
- Ollama client and Qwen3:8b task parsing.
- Task validation.
- Pipeline orchestrator.
- Navigation, adjustment, and VLA adapters.
- Configuration and task logging.

Ollama runs as an external service.

Keep adjustment and VLA algorithms in their existing repositories. Inspect their actual interfaces before implementing adapters.

Do not assume ROS2 or a particular transport. The unavailable navigation repository must not block implementation or mock testing.

## Full pipeline

For “Pick up all cups at table B”:

1. Parse and validate the command.
2. Preserve a reference to the robot’s starting pose before motion.
3. Request navigation to table B.
4. Wait for confirmed arrival and stopping.
5. Execute pose adjustment.
6. Confirm adjustment completion and manipulation readiness.
7. Execute VLA cup picking.
8. Verify all target cups are cleared.
9. Prepare the robot for travel.
10. Request navigation back to the saved starting pose.
11. Wait for confirmed arrival and stopping.
12. Report overall success.

Preserve navigation-only commands.

## Navigation contract

For now, the application only needs three categories of responses from navigation.

### 1. Goal acknowledgement

Indicate whether the request was accepted.

Example:

{
  "task_id": "task_001",
  "operation_id": "nav_001",
  "accepted": true,
  "message": "Goal accepted"
}

Rejection must include a reason. Acceptance does not mean arrival.

### 2. Execution feedback

Indicate what is happening during navigation.

Example:

{
  "task_id": "task_001",
  "operation_id": "nav_001",
  "status": "RUNNING",
  "phase": "MOVING",
  "message": "Moving toward table B"
}

Suggested phases are PLANNING, MOVING, RECOVERING, and STOPPING. Keep these extensible.

Do not require current pose, remaining distance, velocity, or other telemetry for this initial integration.

### 3. Final result

Indicate whether the goal was reached and the robot stopped.

Example:

{
  "task_id": "task_001",
  "operation_id": "nav_001",
  "status": "SUCCEEDED",
  "goal_reached": true,
  "base_stopped": true,
  "error_code": null,
  "message": "Target reached and robot stopped"
}

Supported terminal statuses:

- SUCCEEDED
- FAILED
- CANCELLED

Start adjustment, or declare return completion, only when:

- status is SUCCEEDED
- goal_reached is true
- base_stopped is true

Represent missing or unverified conditions as unknown, not true.

Include timestamps on responses for freshness checks. Match every response to its operation ID and ignore stale responses from previous operations.

The future navigation integration must ensure navigation stops issuing motion commands before reporting successful completion. For now, document this as a required handover guarantee rather than adding more required feedback fields.

## Navigation requests and starting-pose handling

Define transport-independent requests for:

- Navigate to a table.
- Return to the task’s starting pose.
- Cancel the active operation.

Because navigation pose access is unavailable, use an opaque start reference rather than requiring pose telemetry.

Define the proposed behavior as:

- The outbound request asks navigation to capture the starting pose before motion and associate it with the task’s start reference.
- The return request asks navigation to navigate to that same reference.
- Acceptance of an outbound request with this option means the starting pose has been captured successfully.
- If capture fails, navigation rejects the request without moving.

For the mock, simulate this behavior.

This is a proposed contract for the future navigation implementation, not an existing capability. Document that it must be implemented or mapped to the navigation repository when available. Do not substitute a fixed home location silently.

Example outbound request:

{
  "task_id": "task_001",
  "operation_id": "nav_001",
  "target_type": "TABLE",
  "target_id": "table_B",
  "capture_start_reference": "task_001_start"
}

Example return request:

{
  "task_id": "task_001",
  "operation_id": "nav_002",
  "target_type": "SAVED_START",
  "target_id": "task_001_start"
}

Keep starting references unique per task and invalidate them if their navigation map or session is no longer valid.

## Mock navigation adapter

Implement configurable scenarios:

- Accepted → progress → reached and stopped.
- Goal rejected.
- Accepted → navigation failure.
- No acknowledgement.
- Execution timeout.
- Goal reached but stopping unconfirmed.
- Cancellation completed.
- Cancellation unconfirmed.
- Return navigation failure.

Keep the mock behind the same interface the real adapter will implement.

Do not fabricate a real navigation connection. Clearly identify mock mode in configuration, logs, and startup output.

Provide an unconfigured real-adapter placeholder that fails clearly if selected.

## Adjustment and VLA

Inspect the available repositories and implement thin adapters around their actual interfaces.

Enforce sequential control handovers. Confirm adjustment has stopped before VLA starts and manipulation is ready for travel before return navigation.

Distinguish policy rollout completion from successful cup clearing. If no reliable all-cups-cleared signal exists, provide an explicit operator-confirmation mode and document the missing capability.

Preserve existing cup placement behavior. Document where cups end up.

## Failure handling

On rejection, failure, timeout, or unknown completion:

- Block subsequent stages.
- Request cancellation where supported.
- Do not assume a timeout means the robot stopped.
- Report the failed stage and reason.

Cancellation requests and confirmed cancellation are different events. Block further motion if stopping is unconfirmed.

Do not automatically return after manipulation failure unless travel readiness is confirmed and recovery is explicitly configured.

Prevent concurrent tasks from issuing conflicting commands.

## Verification and deliverables

Implement the application, adapters, navigation mock, and configuration.

Test:

- Full pipeline order.
- Outbound start-reference capture and reuse for return.
- Navigation rejection.
- Feedback routing by operation ID.
- Failure and timeout blocking downstream work.
- Arrival without stopping confirmation.
- Cancellation.
- Cup-clearing verification.
- Travel readiness before return.
- Return failure.
- Navigation-only commands.

Do not automatically initiate real robot motion. Full-pipeline tests must use mocks or dry-run execution.

Provide startup instructions, test results, changes per repository, and a short guide explaining how to replace the navigation mock when its repository becomes available.

Clearly distinguish actual integration, simulated behavior, and proposed navigation capabilities.
