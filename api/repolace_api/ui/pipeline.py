"""The pipeline list: `task_stages` rows and test runs folded into the five steps the task page draws.

Stored stage status is `running|ok|failed`. The list adds two states that are
derived and never stored: `pending` (no row yet, or never reached) and
`skipped` (a step that did not run, or ended without its result). The word
`passed` is NOT a stage state: it belongs to the task outcome, and "Verify
passed" beside an outcome of `failed` would read as a contradiction.

Two steps have no stage rows of their own. **Verify** is derived from the scored
test runs (attempt 1 and up): they run inside the `agent` stage. **Review** is
never run: the stored `review` stage only rewinds the branch and computes the
diff, so it is folded into Agent and the Review step says who reviews.

Rows are best-effort writes (see .claude/rules/task-bookkeeping.md, "Stage rows are best-effort"), so a
missing row or a `running` row under a terminal task is a lost write, not
evidence of what the stage did. The task row stays the source of truth for the
result; this module only says what the rows show, and a sentence here claims
only what a row records.
"""

from dataclasses import dataclass
from datetime import UTC, datetime

from repolace_shared.db.models import AGENT_STOP_REASONS, TaskOutcome, TaskStatus

from repolace_api.schemas import StageOut, TaskDetail, TestRunSummary
from repolace_api.ui.format import clock, first_line

#: UI step -> the `task_stages.stage` names folded into it. Every name the pipeline writes is in exactly one
#: step, so a failure always shows somewhere (a test reads the names out of `pipeline/.../run.py`).
NODE_STAGES: dict[str, tuple[str, ...]] = {
    "prepare": (
        "instance", "preflight", "embedder", "clone", "index", "retrieve",
        "verify_baseline", "record_baseline", "baseline_files", "branch",
    ),  # fmt: skip
    "agent": ("agent", "review"),
    "verify": (),
    "review": (),
    "pr": ("merge_target", "squash", "push", "pr", "finalize"),
}
NODE_LABELS = {"prepare": "Prepare", "agent": "Agent", "verify": "Verify", "review": "Review", "pr": "Pull request"}
ORDER = tuple(NODE_STAGES)
STAGE_TO_NODE = {stage: node for node, stages in NODE_STAGES.items() for stage in stages}
STATES = ("pending", "running", "ok", "failed", "skipped")

#: What the running step is doing, per stage.
STAGE_DOING = {
    "instance": "Loading the benchmark instance",
    "preflight": "Checking access to the repository",
    "embedder": "Loading the embedding model",
    "clone": "Cloning the repository",
    "index": "Indexing the code",
    "retrieve": "Finding the relevant code",
    "verify_baseline": "Running the tests before any change",
    "record_baseline": "Recording the test results",
    "baseline_files": "Listing the files before any change",
    "branch": "Creating the branch",
    "agent": "Working on a fix",
    "review": "Collecting the change",
    "merge_target": "Checking whether the target branch moved",
    "squash": "Preparing the commit",
    "push": "Pushing the branch",
    "pr": "Opening the pull request",
    "finalize": "Recording the result",
}

#: The Agent step's sentence for each way the agent can stop.
STOP_SHORT = {
    "submitted": "Submitted",
    "step_cap": "Used all its steps",
    "budget_usd": "Reached the cost limit",
    "budget_calls": "Reached the model-call limit",
    "budget_wall": "Reached the time limit",
    "llm_error": "A model call failed",
    "no_change": "Made no change",
    "max_attempts": "Used every attempt",
}
assert set(STOP_SHORT) == set(AGENT_STOP_REASONS)

#: A `running` task whose heartbeat is older than this has probably lost its runner.
HEARTBEAT_STALE_SECONDS = 90


@dataclass
class Node:
    key: str
    label: str
    state: str  # one of STATES
    word: str  # the state as the page says it: "Done", "Not reached", ...
    detail: str  # the line under the name
    error: str | None = None
    elapsed: str | None = None  # `m:ss` of a running step; ticks, so it is hidden from screen readers


def _seconds(stage: StageOut, now: datetime) -> float:
    end = stage.ended_at or now
    return max(0.0, (end - stage.started_at).total_seconds())


def _counts(run: TestRunSummary) -> str:
    text = f"{run.passed} passed, {run.failed} failed"
    if run.collect_failures:
        text += f", {run.collect_failures} module{'' if run.collect_failures == 1 else 's'} did not load"
    return text


def build_pipeline(
    detail: TaskDetail, model: str | None = None, files_changed: int | None = None, now: datetime | None = None
) -> list[Node]:
    """The five steps in display order."""
    now = now or datetime.now(UTC)
    terminal = detail.status not in (TaskStatus.QUEUED, TaskStatus.RUNNING)
    by_node: dict[str, list[StageOut]] = {key: [] for key in NODE_STAGES}
    for stage in detail.stages:
        node = STAGE_TO_NODE.get(stage.stage)
        if node is not None:
            by_node[node].append(stage)
    ok_stages = {s.stage for s in detail.stages if s.status == "ok"}
    scored = [r for r in detail.test_runs if r.attempt >= 1]

    states: dict[str, str] = {}
    errors: dict[str, str | None] = {}
    for key, rows in by_node.items():
        errors[key] = next((r.error for r in rows if r.status == "failed"), None)
        if not rows:
            states[key] = "pending"
        elif any(r.status == "failed" for r in rows):
            states[key] = "failed"
        elif any(r.status == "running" for r in rows):
            # Under a failed task a stale `running` row is where it stopped; under
            # any other terminal task it is a lost write and proves nothing.
            if terminal:
                states[key] = "failed" if detail.status is TaskStatus.FAILED else "pending"
            else:
                states[key] = "running"
        else:
            states[key] = "ok"

    if not terminal:
        # Between two stages of one step there is no `running` row, and the step is still running.
        if states["prepare"] == "ok" and "branch" not in ok_stages and not (by_node["agent"] or by_node["pr"]):
            states["prepare"] = "running"
        if states["pr"] == "ok" and detail.pr_url is None:
            states["pr"] = "running"
        if detail.status is TaskStatus.RUNNING and not detail.stages:
            states["prepare"] = "running"

    # Scored suites run inside the `agent` stage, so a sandbox failure there fails
    # `agent`. When the last scored run is the thing that errored, say Verify failed.
    verify_error = bool(scored) and scored[-1].error
    if states["agent"] == "failed" and verify_error:
        states["agent"] = "ok"
        errors["verify"] = errors["agent"]
        errors["agent"] = None
        states["verify"] = "failed"
    agent_finished = terminal or states["agent"] == "ok" or bool(by_node["pr"])
    if states["verify"] != "failed" and scored and agent_finished:
        states["verify"] = "failed" if verify_error else "ok"

    failed_at = next((i for i, k in enumerate(ORDER) if states[k] == "failed"), None)

    def node(key: str, state: str, word: str, text: str, elapsed: str | None = None) -> Node:
        return Node(key, NODE_LABELS[key], state, word, text, errors.get(key), elapsed)

    def failed(key: str) -> Node:
        text = first_line(errors.get(key))
        if not text:
            text = "The error text is withheld for a benchmark task" if detail.is_benchmark else "Stopped here"
        return node(key, "failed", "Failed", text)

    def running(key: str) -> Node:
        row = next((r for r in reversed(by_node[key]) if r.status == "running"), None)
        if row is None:
            return node(key, "running", "Running", "Starting" if not by_node[key] else "Moving to the next stage")
        text = STAGE_DOING.get(row.stage, "Working")
        if key == "agent" and model:
            text += f", {model}"
        return node(key, "running", "Running", text, clock(_seconds(row, now)))

    def waiting(key: str, not_run: str) -> Node:
        """A step with nothing to show: still to come, cut off by a failure, or never run."""
        if failed_at is not None and ORDER.index(key) > failed_at:
            return node(key, "pending", "Not reached", "")
        if terminal:
            return node(key, "skipped", "Not run", not_run)
        return node(key, "pending", "Pending", "")

    def prepare() -> Node:
        if states["prepare"] == "failed":
            return failed("prepare")
        if states["prepare"] == "running":
            return running("prepare")
        if states["prepare"] == "ok":
            parts = []
            if "clone" in ok_stages:
                parts.append("cloned")
            if "index" in ok_stages:
                parts.append("indexed")
            baseline = next((r for r in detail.test_runs if r.attempt == 0), None)
            if baseline is not None and baseline.error:
                parts.append("tests could not be run before any change")
            elif baseline is not None or "verify_baseline" in ok_stages:
                parts.append("tests run before any change")
            text = ", ".join(parts)
            return node("prepare", "ok", "Done", text[:1].upper() + text[1:])
        if detail.status is TaskStatus.QUEUED:
            return node("prepare", "pending", "Pending", "Waiting for a worker to claim this task")
        return waiting("prepare", "No stage was recorded")

    def agent() -> Node:
        if states["agent"] == "failed":
            return failed("agent")
        if states["agent"] == "running":
            return running("agent")
        reason = detail.agent_stop_reason
        if states["agent"] == "ok" or reason:
            if reason == "submitted":
                # `retry_count`, not the number of scored runs: merging a moved target adds a run of its own.
                text = f"Submitted on attempt {detail.retry_count + 1}" if scored else "Submitted"
            elif reason:
                text = STOP_SHORT.get(reason, reason)
            else:
                text = "Finished"
            if model:
                text += f", {model}"
            if reason in (None, "submitted"):
                return node("agent", "ok", "Done", text)
            return node("agent", "skipped", "Stopped", text)
        return waiting("agent", "The agent did not run")

    def verify() -> Node:
        if states["verify"] == "failed":
            return node("verify", "failed", "Failed", "The test run did not finish")
        if states["verify"] == "ok":
            text = _counts(scored[-1])
            # Only the scorer's verdict says there were none; counts alone cannot.
            if detail.outcome is TaskOutcome.PASSED:
                text += ", no regressions"
            return node("verify", "ok", "Done", text)
        if scored and not terminal:
            text = "The test run did not finish" if scored[-1].error else f"So far: {_counts(scored[-1])}"
            return node("verify", "pending", "Pending", text)
        return waiting("verify", "No test run after a change was recorded")

    def review() -> Node:
        text = "You review the pull request" if (detail.pr_url or not terminal) else "No pull request to review"
        if files_changed:
            text += f" \N{MIDDLE DOT} {files_changed} file{'' if files_changed == 1 else 's'} changed"
        return node("review", "skipped", "Not run", text)

    def pull_request() -> Node:
        if states["pr"] == "failed":
            return failed("pr")
        if detail.pr_url:
            number = f"#{detail.pr_number} " if detail.pr_number is not None else ""
            return node("pr", "ok", "Done", f"Opened {number}against {detail.target_branch}")
        if states["pr"] == "running":
            return running("pr")
        if detail.status is TaskStatus.CONFLICTING:
            return node("pr", "skipped", "Not opened", f"The change could not be merged onto {detail.target_branch}")
        if terminal and (failed_at is None or ORDER.index("pr") < failed_at):
            return node("pr", "skipped", "Not opened", "No pull request was opened")
        return waiting("pr", "No pull request was opened")

    return [prepare(), agent(), verify(), review(), pull_request()]


def failed_node(nodes: list[Node]) -> Node | None:
    return next((n for n in nodes if n.state == "failed"), None)


def current_label(nodes: list[Node]) -> str | None:
    running = next((n for n in nodes if n.state == "running"), None)
    return running.label if running else None


def failure_title(node: Node | None, fallback: str | None) -> str:
    """`Failed in Prepare: <first line>`, from whatever text exists; no invented fields."""
    where = f"Failed in {node.label}" if node else "Failed"
    message = first_line((node.error if node else None) or fallback)
    return f"{where}: {message}" if message else where
