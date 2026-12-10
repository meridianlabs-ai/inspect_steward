"""What a turn does with the rows its workers report: which ones the tuning loop reads, what a dropped creator still running raises, and what happens to a row that names no observed log.

The fleet read is substituted, as it is for the parked and stuck items (`test_items.py`): a row lives on a running worker's socket and no directory holds one. Everything else is the real turn, and the read itself is covered against a real socket in `tests/worker/test_live.py`.
"""

import os
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from inspect_steward._schedule import InFlight, RunningWorker
from inspect_steward._signoff import ORPHANS, Signoff, signoff
from inspect_steward._tend import status
from inspect_steward._tend.items import ORPHAN_RUNNING
from inspect_steward._worker import ConfigView, LiveFleet, LiveSamples, LiveTask
from inspect_steward._worker.live import UnplacedRow
from inspect_steward._workspace import (
    ACTION,
    Workspace,
    create_workspace,
    read_journal,
)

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


def working(monkeypatch: pytest.MonkeyPatch, *workers: tuple[SynthTask, ...]) -> None:
    """Have the turn find these workers alive, each given the tasks listed for it.

    The worker record is substituted for the reason the fleet read is: a live worker is a process, and what is under test is what a turn does once it knows one is there.
    """
    inflight = InFlight(
        running=[
            RunningWorker(
                worker=f"w{n}",
                identifiers=tuple(task.identifier for task in tasks),
                pid=os.getpid(),
                host="here",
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
    working(monkeypatch, (CREATOR,))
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


@pytest.mark.parametrize("handle", [True, False], ids=["fed", "own_dataset"])
def test_a_task_a_running_task_added_is_not_tuned_or_charged_whichever_kind_it_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, handle: bool
) -> None:
    """The loop tunes the tasks a worker was given, so a task that one of them added is left out whether it is fed through a handle or has a dataset of its own.

    Nothing in the log of a task added with its own dataset says it was added, and the tend archives that log as the log of a task the definition does not name. While its worker runs it, its row is named like any other. Charged, it puts two definition tasks at 14 each over a budget of 28 (42/28) and steps all three to 9, the added task included, for a task the run is not keeping.
    """
    kept = SynthTask("kept", samples=400)
    added = SynthTask("addon", samples=400, fed=handle)
    workspace, _ = prepared(tmp_path, [CREATOR, kept])
    write_running_eval(workspace.logs, kept, run_id="run-0")
    for task in (CREATOR, added):
        write_running_eval(workspace.logs, task, run_id="run-1")
    working(monkeypatch, (CREATOR,), (kept,))
    reporting(
        monkeypatch,
        LiveFleet(
            tasks={
                task.identifier: row(task, BUDGET // 2)
                for task in (CREATOR, kept, added)
            }
        ),
    )
    sent = retunes(monkeypatch)

    result = turn(workspace)

    assert sent == []
    assert result.tuning.moves == []
    assert result.tuning.record["levels"] == {
        CREATOR.identifier: BUDGET // 2,
        kept.identifier: BUDGET // 2,
    }
    assert (
        "1 dynamic task running — not tuned, and not counted against the sandbox budget"
    ) in result.tuning.lines
    # only a fed task's log is kept with the run
    assert len(result.archived) == (0 if handle else 1)


def test_a_task_dropped_from_the_definition_is_still_tuned_while_its_worker_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Being absent from the manifest is not what leaves a task out of the loop: a dropped task's samples hold sandboxes until its worker stops."""
    kept, dropped = SynthTask("kept", samples=400), SynthTask("dropped", samples=400)
    workspace, _ = prepared(tmp_path, [kept])
    for task in (kept, dropped):
        write_running_eval(workspace.logs, task)
    working(monkeypatch, (kept,), (dropped,))
    reporting(
        monkeypatch,
        LiveFleet(tasks={task.identifier: row(task) for task in (kept, dropped)}),
    )

    result = status(workspace)

    assert {(move.identifier, move.at, move.to) for move in result.tuning.moves} == {
        (kept.identifier, BUDGET, BUDGET // 2),
        (dropped.identifier, BUDGET, BUDGET // 2),
    }


def dropped_creator(
    root: Path, monkeypatch: pytest.MonkeyPatch, *, level: int, dynamic: int
) -> tuple[Workspace, SynthTask, SynthTask, list[SynthTask]]:
    """A run straight after a relaunch dropped a creator: its worker is still alive and still writing its log and its dynamic tasks' logs, beside a task the definition kept, in a worker of its own.

    Every task's row is saturated at `level`. Returns the workspace, the kept task, the dropped creator and its dynamic tasks.
    """
    kept, dropped = SynthTask("kept", samples=400), SynthTask("search", samples=400)
    added = [fed(n) for n in range(dynamic)]
    workspace, _ = prepared(root, [kept])
    write_running_eval(workspace.logs, kept, run_id="run-0")
    for task in (dropped, *added):
        write_running_eval(workspace.logs, task, run_id="run-1")
    working(monkeypatch, (kept,), (dropped,))
    reporting(
        monkeypatch,
        LiveFleet(
            tasks={
                task.identifier: row(task, level) for task in (kept, dropped, *added)
            }
        ),
    )
    return workspace, kept, dropped, added


def test_a_dropped_creator_s_dynamic_tasks_are_not_tuned_while_its_worker_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dropping a creator does not put its dynamic tasks into the tuning loop.

    Their state is then `orphaned`, like the creator's, and their logs stay in the directory until the worker exits. Counted as tasks of the fleet, five of them beside a kept task and the creator, all at 9 against a budget of 28, total 63 and cut every task to 4 — the kept task in its own worker included, which then climbs back only through the gates.
    """
    workspace, kept, dropped, added = dropped_creator(
        tmp_path, monkeypatch, level=9, dynamic=5
    )
    sent = retunes(monkeypatch)

    result = turn(workspace)

    assert sent == []
    assert result.tuning.moves == []
    # the creator is still charged: its setpoint is one Steward chose
    assert result.tuning.record["levels"] == {
        kept.identifier: 9,
        dropped.identifier: 9,
    }
    assert (
        "5 dynamic tasks running — not tuned, and not counted against the sandbox "
        "budget"
    ) in result.tuning.lines
    assert result.archived == []
    assert {task.identifier for task in added} <= {
        row.identifier for row in result.progress.rows
    }


def test_a_dropped_creator_is_still_tuned_beside_its_dynamic_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What leaves a task out of the loop is being a dynamic task, not being absent from the manifest: a dropped creator over the budget is cut with the kept task, and its dynamic tasks are sent nothing."""
    workspace, kept, dropped, added = dropped_creator(
        tmp_path, monkeypatch, level=20, dynamic=5
    )
    sent = retunes(monkeypatch)

    turn(workspace)

    assert sorted(sent) == sorted(
        [(f"T-{kept.task_id}", 14), (f"T-{dropped.task_id}", 14)]
    )
    assert not {f"T-{task.task_id}" for task in added} & {task for task, _ in sent}


def test_a_dynamic_task_its_worker_has_finished_is_not_counted_as_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tuning block counts the dynamic tasks running now.

    A worker lists every task of its `eval()` call until the call ends, so a creator that has finished with three hundred dynamic tasks and is feeding five reports three hundred and five rows.
    """
    workspace, _ = prepared(tmp_path, [CREATOR])
    write_log(workspace.logs, CREATOR, run_id="run-1")
    done, feeding = [fed(n) for n in range(3)], [fed(n) for n in range(3, 5)]
    for task in done:
        write_log(workspace.logs, task, run_id="run-1", total=3)
    for task in feeding:
        write_running_eval(workspace.logs, task, run_id="run-1")
    working(monkeypatch, (CREATOR,))
    reporting(
        monkeypatch,
        LiveFleet(
            tasks={
                CREATOR.identifier: row(CREATOR),
                **{task.identifier: row(task) for task in feeding},
                **{task.identifier: replace(row(task), finished=True) for task in done},
            }
        ),
    )

    result = status(workspace)

    assert [line for line in result.tuning.lines if "dynamic" in line] == [
        "2 dynamic tasks running — not tuned, and not counted against the sandbox "
        "budget"
    ]
    assert result.progress.live is not None
    assert result.progress.live.tasks == 3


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


@pytest.mark.parametrize("dynamic", [1, 27])
def test_a_dropped_creator_still_running_is_one_item_however_many_logs_are_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dynamic: int
) -> None:
    """One event, one item: the creator a worker is still running. Its dynamic tasks' logs are held in the directory with it and are counted in its sentence."""
    create_workspace(tmp_path, git=False)
    workspace, _, dropped, _ = dropped_creator(
        tmp_path, monkeypatch, level=9, dynamic=dynamic
    )

    result = turn(workspace)

    (item,) = [item for item in result.items if item.kind == ORPHAN_RUNNING]
    assert item.subject == dropped.identifier
    assert "search is still running work the definition no longer asks for" in (
        item.summary
    )
    held = (
        "the log of 1 dynamic task its worker ran stays in the log directory"
        if dynamic == 1
        else f"the logs of {dynamic} dynamic tasks its worker ran stay in the log "
        "directory"
    )
    assert f"{held} until that worker exits" in item.summary
    assert result.summary.orphans_running == [dropped.identifier]

    signed = signoff(workspace, by="kaia")
    assert isinstance(signed, Signoff)
    (blocker,) = [blocker for blocker in signed.blockers if blocker.kind == ORPHANS]
    assert blocker.summary.startswith(
        "1 task the definition no longer names is still running"
    )
    assert blocker.remedy == "wait for its worker to exit, or stop it"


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


def test_a_dropped_task_s_item_says_when_its_worker_s_dynamic_logs_stay_with_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dynamic task's log is kept through every task its worker ran, so dropping the task that added it does not remove it while another task of that worker is in the definition.

    A log does not record which task added a dynamic task, only the `eval()` call that wrote it. The item for the dropped task says the dynamic task's log stays, because nothing else explains why it is still in the results.
    """
    create_workspace(tmp_path, git=False)
    kept, dropped = SynthTask("kept", samples=400), SynthTask("search", samples=400)
    added = fed(0)
    workspace, _ = prepared(tmp_path, [kept])
    for task in (kept, dropped, added):
        write_running_eval(workspace.logs, task, run_id="run-1")
    working(monkeypatch, (kept, dropped))
    reporting(
        monkeypatch,
        LiveFleet(tasks={task.identifier: row(task, 9) for task in (kept, dropped)}),
    )

    result = turn(workspace)

    (item,) = [item for item in result.items if item.kind == ORPHAN_RUNNING]
    assert item.subject == dropped.identifier
    assert (
        "the log of 1 dynamic task its worker ran stays with the run after that, "
        "because the worker also ran a task the definition still names"
    ) in item.summary
    assert "until that worker exits" not in item.summary
    assert result.summary.held_dynamic == {dropped.identifier: []}
