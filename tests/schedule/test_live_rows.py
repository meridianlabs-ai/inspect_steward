"""What a turn does with the rows its workers report: which ones the tuning loop reads, and what happens to one that names no observed log.

The fleet read is substituted, as it is for the parked and stuck items (`test_items.py`): a row lives on a running worker's socket and no directory holds one. Everything else is the real turn, and the read itself is covered against a real socket in `tests/worker/test_live.py`.
"""

import os
from pathlib import Path
from typing import Any

import pytest
from inspect_steward._tend import status
from inspect_steward._worker import ConfigView, LiveFleet, LiveSamples, LiveTask
from inspect_steward._worker.live import UnplacedRow
from inspect_steward._workspace import ACTION, Workspace, read_journal

from .._logs import SynthTask, write_log, write_running_eval
from .test_tend import prepared, turn

CREATOR = SynthTask("search", samples=400)

BUDGET = 28
"""The machine's sandbox budget, which is the limit each worker's own sandbox limiter reports."""


def fed(n: int) -> SynthTask:
    """One of the dynamic tasks the creator added, each a task of its own."""
    return SynthTask("rollouts", args={"n": n}, samples=3, fed=True)


def row(task: SynthTask, level: int = BUDGET) -> LiveTask:
    """A task's live row: saturated at `level`, in a process whose sandbox limiter is the budget."""
    return LiveTask(
        pid=os.getpid(),
        identifier=task.identifier,
        task_id=f"T-{task.task_id}",
        eval_id=f"E-{task.task_id}",
        samples=LiveSamples(total=task.samples, in_flight=min(level, task.samples)),
        max_samples=(min(level, task.samples), level),
        sandboxes=(20, BUDGET),
    )


def reporting(monkeypatch: pytest.MonkeyPatch, fleet: LiveFleet) -> None:
    """Have the turn's fleet read return `fleet`."""

    def read(
        inflight: object,
        logs: object,
        *,
        known: object = None,
        stuck_after: float = 0.0,
    ) -> LiveFleet:
        return fleet

    monkeypatch.setattr("inspect_steward._tend.turn._live", read)


def retunes(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int | None]]:
    """The retunes the turn sends over the control channel, as (task id, `max_samples`)."""
    sent: list[tuple[str, int | None]] = []

    def task_config(task_id: str, **change: Any) -> ConfigView:
        sent.append((task_id, change.get("max_samples")))
        return ConfigView(applied=True)

    monkeypatch.setattr("inspect_steward._tend.turn.task_config", task_config)
    return sent


@pytest.mark.parametrize("dynamic", [1, 5, 27])
def test_dynamic_tasks_are_not_tuned_and_do_not_cut_their_creator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dynamic: int
) -> None:
    """A creator at the sandbox budget stays there however many dynamic tasks it has added.

    Each dynamic task arrives at the worker's own `max_samples`. Counted as tasks of the fleet, one of them puts the setpoints at twice the budget and halves the creator, and twenty-seven take every setpoint to 1 — for sandboxes the worker's own limiter already bounds at the budget.
    """
    workspace, _ = prepared(tmp_path, [CREATOR])
    write_log(workspace.logs, CREATOR, run_id="run-1")
    added = [fed(n) for n in range(dynamic)]
    for task in added:
        write_running_eval(workspace.logs, task, run_id="run-1")
    reporting(
        monkeypatch,
        LiveFleet(tasks={task.identifier: row(task) for task in (CREATOR, *added)}),
    )
    sent = retunes(monkeypatch)

    result = turn(workspace)

    assert sent == []
    assert result.tuning.moves == []
    assert result.tuning.record["levels"] == {CREATOR.identifier: BUDGET}
    assert result.tuning.record["budget"] == BUDGET
    plural = "s" if dynamic != 1 else ""
    assert (
        f"{dynamic} dynamic task{plural} running — not tuned, and not counted "
        f"against the sandbox budget"
    ) in result.tuning.lines
    assert not [
        event
        for event in read_journal(workspace.journal).events
        if event.type == ACTION and event.payload.get("action") == "ramp"
    ]


def test_a_task_dropped_from_the_definition_is_still_tuned_while_its_worker_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Being absent from the manifest is not what leaves a task out of the loop: a dropped task's samples hold sandboxes until its worker stops."""
    kept, dropped = SynthTask("kept", samples=400), SynthTask("dropped", samples=400)
    workspace, _ = prepared(tmp_path, [kept])
    for task in (kept, dropped):
        write_running_eval(workspace.logs, task)
    reporting(
        monkeypatch,
        LiveFleet(tasks={task.identifier: row(task) for task in (kept, dropped)}),
    )

    result = status(workspace)

    assert {(move.identifier, move.at, move.to) for move in result.tuning.moves} == {
        (kept.identifier, BUDGET, BUDGET // 2),
        (dropped.identifier, BUDGET, BUDGET // 2),
    }


def unplaced_run(root: Path, monkeypatch: pytest.MonkeyPatch) -> Workspace:
    """A settled run whose worker reports one row naming a log nobody observed, and one row with no log yet."""
    workspace, _ = prepared(root, [CREATOR])
    write_log(workspace.logs, CREATOR)
    reporting(
        monkeypatch,
        LiveFleet(
            unplaced=(
                UnplacedRow(pid=4242, task="search", log_location="/elsewhere/a.eval"),
                UnplacedRow(pid=4242, task="rollouts", log_location=""),
            )
        ),
    )
    return workspace


def test_a_row_naming_a_log_nobody_observed_is_written_to_the_operational_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worker writing a log the observation does not hold is said, with the worker and the log. A row that has not opened a log yet is the ordinary start of a task and is not."""
    workspace = unplaced_run(tmp_path, monkeypatch)

    turn(workspace)

    (line,) = [
        line
        for line in workspace.log.read_text(encoding="utf-8").splitlines()
        if "pid 4242" in line
    ]
    assert "task search" in line
    assert "/elsewhere/a.eval" in line
    assert "left out" in line


def test_a_status_writes_nothing_about_an_unplaced_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = unplaced_run(tmp_path, monkeypatch)

    status(workspace)

    assert not workspace.log.exists()
