"""Which of the rows its workers report a turn's tuning loop reads.

The fleet read is substituted, as it is for the parked and stuck items (`test_items.py`): a row lives on a running worker's socket and no directory holds one. Everything else is the real turn, and the read itself is covered against a real socket in `tests/worker/test_live.py`.
"""

import os
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from inspect_steward._schedule import InFlight, RunningWorker
from inspect_steward._worker import ConfigView, LiveFleet, LiveSamples, LiveTask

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


def working(
    monkeypatch: pytest.MonkeyPatch,
    *workers: tuple[SynthTask, ...],
    started: str = "",
) -> None:
    """Have the turn find these workers alive, each given the tasks listed for it and spawned at `started`.

    The worker record is substituted for the reason the fleet read is: a live worker is a process, and what is under test is what a turn does once it knows one is there.
    """
    inflight = InFlight(
        running=[
            RunningWorker(
                worker=f"w{n}",
                identifiers=tuple(task.identifier for task in tasks),
                pid=os.getpid(),
                host="here",
                started=started,
            )
            for n, tasks in enumerate(workers)
        ]
    )

    def resolved(*args: object, **kwargs: object) -> InFlight:
        return inflight

    monkeypatch.setattr("inspect_steward._tend.turn.resolve_inflight", resolved)


def retunes(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int | None]]:
    """The retunes the turn sends over the control channel, as (task id, `max_samples`)."""
    sent: list[tuple[str, int | None]] = []

    def task_config(task_id: str, **change: Any) -> ConfigView:
        sent.append((task_id, change.get("max_samples")))
        return ConfigView(applied=True)

    monkeypatch.setattr("inspect_steward._tend.turn.task_config", task_config)
    return sent


KEPT = SynthTask("kept", samples=400)
ADDED = [fed(n) for n in range(5)]
OWN_DATASET = SynthTask("addon", samples=400)


@pytest.mark.parametrize(
    ("definition", "given", "added", "level", "cut_to"),
    [
        # each dynamic task arrives at its worker's own `max_samples`. Charged,
        # five of them put the setpoints at six times the budget and cut the
        # creator, for sandboxes the worker's own limiter already bounds
        pytest.param([CREATOR], [CREATOR], ADDED, BUDGET, None, id="dynamic_tasks"),
        # nothing in the log of a task added with a dataset of its own says it
        # was added, and its row is named like any other. Charged, it puts two
        # definition tasks at half the budget each over it
        pytest.param(
            [CREATOR, KEPT],
            [CREATOR, KEPT],
            [OWN_DATASET],
            BUDGET // 2,
            None,
            id="a_task_added_with_a_dataset_of_its_own",
        ),
        # a creator that a relaunch dropped is still tuned while its worker
        # runs, because its setpoint is one Steward chose: over the budget it
        # is cut with the kept task, and its dynamic tasks are sent nothing
        pytest.param([KEPT], [KEPT, CREATOR], ADDED, 20, 14, id="a_dropped_creator"),
    ],
)
def test_only_the_tasks_a_worker_was_given_are_tuned(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    definition: list[SynthTask],
    given: list[SynthTask],
    added: list[SynthTask],
    level: int,
    cut_to: int | None,
) -> None:
    """The loop tunes the tasks a running worker was given. A task that one of them added to the eval has a row like any other, and is neither tuned nor charged to the sandbox budget, whichever kind it is and whether or not its creator is still in the definition."""
    workspace, _ = prepared(tmp_path, definition)
    for task in (*given, *added):
        write_running_eval(
            workspace.logs, task, run_id="run-0" if task is KEPT else "run-1"
        )
    working(monkeypatch, *((task,) for task in given))
    reporting(
        monkeypatch,
        LiveFleet(
            tasks={task.identifier: row(task, level) for task in (*given, *added)}
        ),
    )
    sent = retunes(monkeypatch)

    result = turn(workspace)

    assert result.tuning.record["levels"] == {task.identifier: level for task in given}
    assert sorted(sent) == sorted(
        (f"T-{task.task_id}", cut_to) for task in given if cut_to is not None
    )


def test_a_task_its_worker_has_finished_leaves_the_sandbox_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A finished task of a worker still running another holds no sandbox, so its setpoint is not charged.

    The worker goes on listing it, and its limiter stays registered at the level it ran at. Charged, two tasks at the budget total twice the budget, and the one still running is cut to half of it for the sake of a task with nothing left to run.
    """
    running, finished = SynthTask("running", samples=400), SynthTask("finished")
    workspace, _ = prepared(tmp_path, [running, finished])
    write_running_eval(workspace.logs, running)
    write_log(workspace.logs, finished)
    working(monkeypatch, (running, finished))
    reporting(
        monkeypatch,
        LiveFleet(
            tasks={
                running.identifier: row(running),
                finished.identifier: replace(row(finished), finished=True),
            }
        ),
    )
    sent = retunes(monkeypatch)

    result = turn(workspace)

    assert sent == []
    assert result.tuning.record["levels"] == {running.identifier: BUDGET}


def test_the_sandbox_budget_is_read_from_a_finished_task_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The limit a worker reports is the host's, and the next turn divides it among the workers it spawns.

    A worker lists its task as finished from the last sample's end until it exits. A turn in that window that recorded no budget would let the next turn's spawns start at the ramp's floor each, past what the host supports.
    """
    finished, waiting = SynthTask("finished"), SynthTask("waiting", samples=400)
    workspace, _ = prepared(tmp_path, [finished, waiting])
    write_log(workspace.logs, finished)
    working(monkeypatch, (finished,))
    reporting(
        monkeypatch,
        LiveFleet(tasks={finished.identifier: replace(row(finished), finished=True)}),
    )

    result = turn(workspace)

    assert result.tuning.record["levels"] == {}
    assert result.tuning.record["budget"] == BUDGET
