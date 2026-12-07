"""What a report shows for a dynamic task's log in each state it can be in.

Four places speak about a dynamic task's samples: its row in the table, the dynamic clause of the totals line, the scoring note's sentence about dynamic tasks, and the failure table. They have to be about the same samples. The cases here are the states where they could differ: a log its worker abandoned, a log that is not known to belong to the run, and a log held in the directory after its creator left the definition.

Real tends over synthetic logs, because the failure table comes from detection and the note from the marks a ruling wrote.
"""

from pathlib import Path
from typing import Any

import pytest
from inspect_steward._evalset.observe import RunMatch, TaskState
from inspect_steward._tend import Progress, TendResult, status
from inspect_steward._tend.progress import TaskProgress, fleet_totals
from inspect_steward._tend.render import marks_note
from inspect_steward._tend.table import progress_table
from inspect_steward._workspace import RULING, Workspace, append_event, create_workspace

from .._logs import SynthSample, SynthTask, write_log, write_unreadable
from ..anomaly.test_items import errored
from ..marks._runner import apply_marks
from .test_live_rows import dropped_creator
from .test_tend import prepared, turn

CREATOR = SynthTask("search", samples=2)

EARLY, LATER = "2026-08-23T19:00:00+00:00", "2026-08-23T21:00:00+00:00"

BOOM = (
    "Traceback (most recent call last):\n"
    '  File "/app/evals/rollouts.py", line 10, in solve\n'
    '    raise ValueError("boom")\n'
    "ValueError: boom\n"
)
"""The traceback of a failure inside a dynamic task's own solver, which is a class apart from `errored`'s provider timeout."""


def finished_rollouts(workspace: Workspace, *, run_id: str, created: str) -> SynthTask:
    """A dynamic task's finished log of three samples, one of them errored on a provider timeout."""
    task = SynthTask("rollouts", args={"call": run_id}, samples=3, fed=True)
    write_log(
        workspace.logs,
        task,
        run_id=run_id,
        created=created,
        total=3,
        completed=2,
        samples=[
            errored("r0"),
            SynthSample("r1", score=1.0),
            SynthSample("r2", score=1.0),
        ],
    )
    return task


def excluding_timeouts(workspace: Workspace) -> TendResult:
    """Rule the provider timeouts in dynamic tasks excluded, have the mark written, and tend again."""
    opened = turn(workspace)
    (timeouts,) = [
        anomaly.class_key
        for anomaly in opened.anomalies.open
        if "APITimeoutError" in anomaly.class_key
    ]
    ruling: dict[str, Any] = {
        "class": timeouts,
        "disposition": "exclude",
        "reason": "the provider was down",
        "by": "kaia",
    }
    append_event(workspace.journal, RULING, **ruling)
    turn(workspace)
    apply_marks(workspace)
    return turn(workspace)


def row(result: TendResult, task: SynthTask) -> TaskProgress:
    (found,) = [
        row for row in result.progress.rows if row.identifier == task.identifier
    ]
    return found


def test_an_abandoned_log_reads_the_same_in_every_place_that_reports_it(
    tmp_path: Path,
) -> None:
    """A worker died with a dynamic task's log holding eight samples, five of them errored.

    The log never finishes, so its header has no counts, and nothing is running it. Its counts are the samples that were read to class its errors, so the row, the dynamic clause, the scoring note's denominator and the failure table all describe those eight.
    """
    create_workspace(tmp_path, git=False)
    workspace, _ = prepared(tmp_path, [CREATOR])
    write_log(workspace.logs, CREATOR, status="started", run_id="run-1", created=EARLY)
    abandoned = SynthTask("rollouts", args={"call": "run-1"}, samples=8, fed=True)
    write_log(
        workspace.logs,
        abandoned,
        status="started",
        run_id="run-1",
        created=EARLY,
        samples=[
            *(
                SynthSample(n, error="ValueError('boom')", traceback=BOOM)
                for n in "abcde"
            ),
            *(SynthSample(n, score=1.0) for n in "fgh"),
        ],
    )
    # the resumed creator finished in a later call, with a dynamic task of its own
    write_log(workspace.logs, CREATOR, run_id="run-2", created=LATER)
    finished = finished_rollouts(workspace, run_id="run-2", created=LATER)

    result = excluding_timeouts(workspace)

    held = row(result, abandoned)
    assert (held.completed, held.total, held.errored) == (3, 8, 5)
    # the failure table's count for the task is the row's
    assert result.dispositions.outcomes[abandoned.identifier] == {"errored": 5}
    assert result.dispositions.outcomes[finished.identifier] == {"excluded": 1}
    assert fleet_totals(result.progress) == (
        "2/2 samples · 100% · plus 5/11 in 2 dynamic tasks, 6 errored"
    )
    assert marks_note(result) == (
        "Scores of dynamic tasks are over 10 of 11 samples (1 excluded)."
    )
    assert any(
        "rollouts" in line and "3/8" in line for line in progress_table(result.progress)
    )


def test_a_log_not_known_to_be_the_run_s_is_shown_and_summed_nowhere(
    tmp_path: Path,
) -> None:
    """While a log in the directory is unreadable, a dynamic task's log with no creator in sight is kept in case the unreadable log is its creator's.

    Its errored samples are not classed, so it is in no figure a class feeds: not the dynamic clause, not the scoring note, not the failure table. It still has a row, and the totals line says there is one such row and what ends it.
    """
    create_workspace(tmp_path, git=False)
    workspace, _ = prepared(tmp_path, [CREATOR])
    write_log(workspace.logs, CREATOR, run_id="run-1", created=EARLY)
    matched = finished_rollouts(workspace, run_id="run-1", created=EARLY)
    stray = SynthTask("strays", samples=5, fed=True)
    write_log(
        workspace.logs,
        stray,
        run_id="run-9",
        total=5,
        completed=4,
        samples=[errored("x0"), *(SynthSample(f"x{n}", score=1.0) for n in "1234")],
    )
    write_unreadable(workspace.logs, name="stray", created="2026-08-01T00:00:00+00:00")

    result = excluding_timeouts(workspace)

    assert fleet_totals(result.progress) == (
        "2/2 samples · 100% · plus 2/3 in 1 dynamic task, 1 errored · "
        "1 dynamic task not counted until every log reads"
    )
    assert marks_note(result) == (
        "Scores of dynamic tasks are over 2 of 3 samples (1 excluded)."
    )
    assert stray.identifier not in result.dispositions.outcomes
    assert row(result, matched).run_match is RunMatch.MATCHED
    kept = row(result, stray)
    assert kept.run_match is RunMatch.UNDETERMINED
    assert (kept.completed, kept.total) == (4, 5)


def test_a_dropped_creator_s_held_logs_are_shown_as_leaving_and_summed_nowhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dynamic task's log held after its creator left the definition is an orphan's: it has a row, with its worker's counts, and it is not the run's dynamic work."""
    workspace, _, _, added = dropped_creator(tmp_path, monkeypatch, level=9, dynamic=2)

    result = turn(workspace)

    held = [row(result, task) for task in added]
    assert [(one.state, one.running, one.total) for one in held] == [
        (TaskState.ORPHANED, 3, 3)
    ] * 2
    assert result.progress.dynamic == []
    assert fleet_totals(result.progress) is None


@pytest.mark.parametrize(
    ("built", "counted", "dynamic"),
    [
        pytest.param(TaskProgress(key="task"), True, False, id="no_state_given"),
        pytest.param(
            TaskProgress(key="task", state=TaskState.COMPLETE),
            True,
            False,
            id="manifest_task",
        ),
        pytest.param(
            TaskProgress(key="task", state=TaskState.DYNAMIC),
            False,
            False,
            id="dynamic_with_no_match_given",
        ),
        pytest.param(
            TaskProgress(key="task", state=TaskState.ORPHANED),
            False,
            False,
            id="orphan",
        ),
    ],
)
def test_a_row_built_by_hand_is_in_one_population_at_most(
    built: TaskProgress, counted: bool, dynamic: bool
) -> None:
    """The run's results and the run's dynamic work are read off one state, so no row a caller builds is summed into both."""
    progress = Progress(rows=[built])

    assert (built in progress.counted, built in progress.dynamic) == (counted, dynamic)


def test_one_failed_read_of_the_creator_s_log_does_not_archive_its_dynamic_task_s_log(
    tmp_path: Path,
) -> None:
    """A tend that cannot read a log archives no dynamic task's log on what the other logs say, and says on the unreadable file's item what is waiting.

    One worker ran the creator, which the definition still names, and a task that was dropped since. On the tend where the creator's log does not read, the only readable log of the dynamic task's `eval()` call is the dropped task's. Taken as proof, it would send the dynamic task's log to the archive, where only a launch brings it back, and its samples would be missing from every figure until then.
    """
    create_workspace(tmp_path, git=False)
    dropped = SynthTask("removed", samples=2)
    workspace, _ = prepared(tmp_path, [CREATOR])
    creator = write_log(workspace.logs, CREATOR, run_id="run-1", created=EARLY)
    left = write_log(workspace.logs, dropped, run_id="run-1", created=EARLY)
    fed = finished_rollouts(workspace, run_id="run-1", created=EARLY)
    whole = creator.read_bytes()

    creator.write_bytes(whole[:20])
    failed = status(workspace)
    creator.write_bytes(whole)
    read = turn(workspace)

    (unreadable,) = [item for item in failed.items if item.kind == "unreadable"]
    assert row(failed, fed).run_match is RunMatch.UNDETERMINED
    # the dropped task's own log is an orphan whatever else reads
    assert failed.summary.archiving == 1
    assert (
        "while it cannot be read, the log of 1 dynamic task stays in the log "
        "directory and is counted nowhere"
    ) in unreadable.summary
    assert [Path(location).name for location in read.archived] == [left.name]
    assert row(read, fed).run_match is RunMatch.MATCHED
    assert fleet_totals(read.progress) == (
        "2/2 samples · 100% · plus 2/3 in 1 dynamic task, 1 errored"
    )
