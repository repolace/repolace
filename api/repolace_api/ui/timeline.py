"""The words and bar positions of the task page's Timeline, built from `traces.Timeline`."""

from dataclasses import dataclass

from repolace_api.traces import Group, Step, Timeline
from repolace_api.ui.format import duration, model_name, money4
from repolace_api.ui.pipeline import STAGE_DOING

#: The narrowest bar, in percent, so a short step can still be seen.
MIN_BAR = 0.6

#: `sandbox.kind` as the page says it. "probe" is a run of tests the agent asked for.
SANDBOX_WORDS = {"scored": "Test run", "probe": "Tests the agent ran", "script": "Script the agent ran"}
_COUNT_WORDS = (("model", "model call"), ("tool", "tool call"), ("sandbox", "sandbox run"))


@dataclass
class Line:
    label: str
    start: str
    took: str
    cost: str
    x: float
    width: float
    mono: bool = False
    note: str = ""
    #: What went wrong, as the page says it.
    problem: str = ""
    #: It ended the step. A tool that answered with an error did not.
    failed: bool = False


@dataclass
class GroupView:
    title: str
    summary: str
    lines: list[Line]
    hidden: int


@dataclass
class TimelineView:
    lines: list[Line]
    groups: list[GroupView]
    complete: bool


def _bar(offset: float, seconds: float, start: float, span: float) -> tuple[float, float]:
    """`(x, width)` in percent of a window, always inside it."""
    if span <= 0:
        return 0.0, 100.0
    width = min(100.0, max(MIN_BAR, 100 * seconds / span))
    x = min(100.0 - width, max(0.0, 100 * (offset - start) / span))
    return round(x, 2), round(width, 2)


def _took(seconds: float) -> str:
    return "< 0.1 s" if 0 < seconds < 0.05 else duration(seconds)


def _cost(value: float | None) -> str:
    return "" if value is None else money4(value)


def _failed(error: str | None) -> str:
    return "" if error is None else f"failed: {error}"


def _stage_label(name: str) -> str:
    return STAGE_DOING.get(name, name)


def _step_line(step: Step, group: Group) -> Line:
    x, width = _bar(step.offset, step.seconds, group.offset, group.seconds)
    notes = []
    if step.kind == "model":
        label = model_name(step.name) if step.name else "Model call"
        if step.tokens_in is not None and step.tokens_out is not None:
            notes.append(f"{step.tokens_in:,} tokens in, {step.tokens_out:,} out")
        if step.waits:
            notes.append(f"waited {duration(step.waited)} to retry")
    elif step.kind == "tool":
        label = step.name or "Tool call"
    elif step.kind == "sandbox":
        label = SANDBOX_WORDS.get(step.name, "Sandbox run")
    else:
        label = "Building the test environment"
    return Line(
        label=label, mono=step.kind == "tool" and bool(step.name), note=", ".join(notes),
        problem=_failed(step.error) or ("returned an error" if step.tool_error else ""),
        failed=step.error is not None,
        start=duration(step.offset), took=_took(step.seconds), cost=_cost(step.cost), x=x, width=width,
    )


def _group_view(group: Group) -> GroupView:
    title = _stage_label(group.stage)
    if group.attempt:  # 0 is the baseline, which its stage already names
        title += f", attempt {group.attempt}"
    parts = [f"{n} {word}{'' if n == 1 else 's'}" for kind, word in _COUNT_WORDS if (n := group.counts[kind])]
    parts.append(duration(group.seconds))
    if group.cost is not None:
        parts.append(money4(group.cost))
    return GroupView(title, " \N{MIDDLE DOT} ".join(parts), [_step_line(s, group) for s in group.steps], group.hidden)


def build_timeline(timeline: Timeline) -> TimelineView:
    total = timeline.total_seconds
    lines = []
    if timeline.queue_seconds is not None:
        x, width = _bar(0.0, timeline.queue_seconds, 0.0, total)
        lines.append(Line("Waiting in the queue", duration(0.0), duration(timeline.queue_seconds), "", x, width))
    for stage in timeline.stages:
        x, width = _bar(stage.offset, stage.seconds, 0.0, total)
        lines.append(
            Line(
                _stage_label(stage.name), duration(stage.offset), _took(stage.seconds), _cost(stage.cost),
                x, width, problem=_failed(stage.error), failed=stage.error is not None,
            )
        )
    return TimelineView(lines, [_group_view(g) for g in timeline.groups], timeline.complete)
