"""What a launch would change, decided against directories nothing ran.

The delta is pure, so every row is reachable from two manifests and two log
directories — and both are cheap: `_logs.py` writes a synthetic log in under a
kilobyte, and it derives the manifest row and the log from one `EvalSpec`, so
the identifiers match by construction rather than by a literal repeated twice.

**Read through `observe_logs` rather than assembled by hand.** Building
`ObservedLogs` directly would be marginally cheaper and would couple these
cases to `LogAttempt`'s shape; going through the real reader costs a few file
writes and means a row that claims to move a log names a log something actually
found.

**No launches.** The one claim here that a real capture would add — that a
*captured* identifier matches the one a worker's log carries — is
`tests/evalset/test_selection.py`'s, and `test_tend_live.py` re-establishes it
through `launch` itself.
"""

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

import pytest
from inspect_ai._eval.eval_set_overrides import EvalSetOverrides
from inspect_steward._evalset.archive import restore_log
from inspect_steward._evalset.manifest import Manifest
from inspect_steward._evalset.observe import (
    IncompleteReason,
    ObservedLogs,
    TaskState,
    answers_shape,
    observe_logs,
    observe_tasks,
)
from inspect_steward._launch import Change, Delta, compute_delta
from inspect_steward._schedule import (
    ArchiveLog,
    InFlight,
    Pool,
    RunningWorker,
    reconcile,
)

from .._logs import SynthTask, synth_manifest, write_log, write_unreadable

ADDITION = SynthTask("addition", samples=10)
ECHO = SynthTask("echo", samples=5)
ECHO_3 = SynthTask("echo", samples=5, epochs=3)
"""`echo` with the epochs raised. A *different task row* and the **same identifier**, because `task_identifier` hashes a task's execution limits and not its epochs — which is the whole reason `extend` is a row rather than a remove-and-add."""

ADDITION_SCALED = SynthTask("addition", args={"scale": 2}, samples=10)
"""`addition` with an argument. Same file, name, and model; new identifier — an edit rather than a deletion, which is exactly the pair the gate cannot tell apart on identity alone."""

OTHER_MODEL = SynthTask("addition", model="mockllm/other", samples=10)

EARLIEST = "2026-08-23T17:00:00+00:00"
EARLIER = "2026-08-23T18:00:00+00:00"
LATER = "2026-08-23T20:00:00+00:00"


def empty() -> ObservedLogs:
    return ObservedLogs(log_dir="nowhere")


def running(task: SynthTask, worker: str) -> RunningWorker:
    """A worker alive on this task. The pid is never signalled from here — the delta is pure — so it only has to be a number."""
    return RunningWorker(
        worker=worker, identifiers=(task.identifier,), pid=1, host="here"
    )


@pytest.mark.parametrize(
    "case,old,new,in_logs,in_archive,expected,additive",
    [
        (
            "a task the committed manifest does not name is an addition",
            [ADDITION],
            [ADDITION, ECHO],
            [ADDITION],
            [],
            {Change.ADD: 1},
            True,
        ),
        (
            "raised epochs keep the identifier and extend the task",
            [ADDITION, ECHO],
            [ADDITION, ECHO_3],
            [ADDITION, ECHO],
            [],
            {Change.EXTEND: 1},
            True,
        ),
        (
            "lowered epochs are already satisfied and are not a change",
            [ADDITION, ECHO_3],
            [ADDITION, ECHO],
            [ADDITION],
            [],
            {},
            True,
        ),
        (
            "a task gone from the definition with nothing of its name left is removed",
            [ADDITION, ECHO],
            [ADDITION],
            [ADDITION, ECHO],
            [],
            {Change.REMOVED: 1},
            False,
        ),
        (
            "an edited argument supersedes the old identifier and adds the new one",
            [ADDITION],
            [ADDITION_SCALED],
            [ADDITION],
            [],
            {Change.ADD: 1, Change.SUPERSEDED: 1},
            False,
        ),
        (
            "dropping one of two models removes rather than supersedes",
            [ADDITION, OTHER_MODEL],
            [ADDITION],
            [ADDITION, OTHER_MODEL],
            [],
            {Change.REMOVED: 1},
            False,
        ),
        (
            "a wanted task whose only log is in the archive is restored",
            [ADDITION],
            [ADDITION, ECHO],
            [ADDITION],
            [ECHO],
            {Change.ADD: 1, Change.RESTORE: 1},
            True,
        ),
        (
            "a wanted task already holding a log is not restored over",
            [ADDITION],
            [ADDITION],
            [ADDITION],
            [ADDITION],
            {},
            True,
        ),
        (
            "an unedited definition changes nothing",
            [ADDITION, ECHO],
            [ADDITION, ECHO],
            [ADDITION, ECHO],
            [],
            {},
            True,
        ),
    ],
)
def test_the_delta_rows(
    tmp_path: Path,
    case: str,
    old: list[SynthTask],
    new: list[SynthTask],
    in_logs: list[SynthTask],
    in_archive: list[SynthTask],
    expected: dict[Change, int],
    additive: bool,
) -> None:
    logs = tmp_path / "logs"
    archive = tmp_path / "logs-archive"
    for task in in_logs:
        write_log(logs, task)
    for task in in_archive:
        write_log(archive, task)

    delta = compute_delta(
        synth_manifest(new),
        synth_manifest(old),
        logs=observe_logs(str(logs)),
        archived=observe_logs(str(archive)),
        running=[],
    )

    counted = {change: len(delta.of(change)) for change in Change if delta.of(change)}
    assert counted == expected, case
    assert delta.additive is additive, case
    assert delta.empty is (not expected), case


def test_a_first_launch_adds_everything_and_needs_no_acceptance(
    tmp_path: Path,
) -> None:
    """No committed manifest is not the same as an empty one, and only one of the two is safe to treat as *everything is new*."""
    delta = compute_delta(
        synth_manifest([ADDITION, ECHO]),
        None,
        logs=empty(),
        archived=empty(),
        running=[],
    )

    assert delta.first is True
    assert len(delta.of(Change.ADD)) == 2
    assert delta.additive is True


def test_a_first_launch_still_restores_what_the_archive_holds(
    tmp_path: Path,
) -> None:
    """The case a deleted `.steward/` produces: desired state is gone, the results are not.

    Without this the archive's whole value as a cache is conditional on the one
    directory the design tells people they may delete.
    """
    archive = tmp_path / "logs-archive"
    write_log(archive, ADDITION)

    delta = compute_delta(
        synth_manifest([ADDITION, ECHO]),
        None,
        logs=empty(),
        archived=observe_logs(str(archive)),
        running=[],
    )

    assert [row.identifier for row in delta.of(Change.RESTORE)] == [ADDITION.identifier]
    assert len(delta.of(Change.ADD)) == 2


def test_an_archiving_row_names_the_logs_and_the_worker_it_would_stop(
    tmp_path: Path,
) -> None:
    """The two things the gate's consent is actually about.

    A count of tasks is not enough to decide with: what a reader is agreeing to
    is that these files move and that this worker stops mid-run.
    """
    logs = tmp_path / "logs"
    write_log(logs, ECHO, created="2026-08-23T18:00:00+00:00")
    write_log(logs, ECHO, created="2026-08-23T19:00:00+00:00")

    delta = compute_delta(
        synth_manifest([ADDITION]),
        synth_manifest([ADDITION, ECHO]),
        logs=observe_logs(str(logs)),
        archived=empty(),
        running=[running(ECHO, "echo_abc_1")],
    )

    (row,) = delta.of(Change.REMOVED)
    # every attempt, not only the current one: the identifier has left the
    # definition, so there is no attempt history left to reason about
    assert len(row.logs) == 2
    assert row.worker == "echo_abc_1"
    assert delta.stopping == ["echo_abc_1"]


FED = SynthTask("rollouts", fed=True)
"""A fed task, the kind of dynamic task Steward recognises. It is in no manifest, and its log has the `run_id` of the `eval()` call its creator ran in."""


def moved(delta: Delta, change: Change) -> dict[str, list[str]]:
    """The name of the task each log on a row belongs to, by the row's identifier."""
    return {
        row.identifier: sorted(
            Path(location).name.split("_")[1] for location in row.logs
        )
        for row in delta.of(change)
    }


@pytest.mark.parametrize(
    ("in_logs", "unreadable", "expected"),
    [
        pytest.param(
            [(ADDITION, "run-2"), (ECHO, "run-1"), (FED, "run-1")],
            False,
            {ECHO.identifier: ["echo", "rollouts"]},
            id="with_its_creator",
        ),
        pytest.param(
            [(ADDITION, "run-1"), (ECHO, "run-1"), (FED, "run-1")],
            False,
            {ECHO.identifier: ["echo"]},
            id="stays_while_a_task_of_its_eval_call_is_kept",
        ),
        pytest.param(
            [(ADDITION, "run-2"), (ECHO, "run-1"), (FED, "run-1")],
            True,
            {ECHO.identifier: ["echo", "rollouts"]},
            id="with_its_creator_while_another_log_is_unreadable",
        ),
        pytest.param(
            [
                (ADDITION, "run-2"),
                (ECHO, "run-1"),
                (OTHER_MODEL, "run-1"),
                (FED, "run-1"),
            ],
            False,
            {
                OTHER_MODEL.identifier: ["addition", "rollouts"],
                ECHO.identifier: ["echo"],
            },
            id="once_where_two_tasks_of_its_eval_call_leave",
        ),
    ],
)
def test_an_archiving_row_names_the_dynamic_task_logs_that_leave_with_it(
    tmp_path: Path,
    in_logs: list[tuple[SynthTask, str]],
    unreadable: bool,
    expected: dict[str, list[str]],
) -> None:
    """The rows list what the next tend archives, which includes a fed log whose creator is leaving the manifest.

    A fed task is in no manifest, so it has no row of its own. Its log is on the row of the task it was written with, and only where the next tend would archive it.
    """
    logs = tmp_path / "logs"
    for task, run_id in in_logs:
        write_log(logs, task, run_id=run_id)
    if unreadable:
        write_unreadable(logs)

    delta = compute_delta(
        synth_manifest([ADDITION]),
        synth_manifest([ADDITION, ECHO, OTHER_MODEL]),
        logs=observe_logs(str(logs)),
        archived=empty(),
        running=[],
    )

    assert {
        key: names for key, names in moved(delta, Change.REMOVED).items() if names
    } == expected


@pytest.mark.parametrize(
    ("in_logs", "in_archive", "expected"),
    [
        pytest.param(
            [],
            [(ECHO, "run-1"), (FED, "run-1")],
            {ECHO.identifier: ["echo", "rollouts"]},
            id="with_its_creator",
        ),
        pytest.param(
            [],
            [(ECHO, "run-1"), (FED, "run-2")],
            {ECHO.identifier: ["echo"]},
            id="not_with_a_log_of_another_eval_call",
        ),
        pytest.param(
            [(ECHO, "run-3")],
            [(ECHO, "run-1"), (FED, "run-1")],
            {},
            id="not_where_its_creator_s_log_is_not_restored",
        ),
        pytest.param(
            [],
            [(ECHO, "run-1"), (OTHER_MODEL, "run-1"), (FED, "run-1")],
            {
                OTHER_MODEL.identifier: ["addition", "rollouts"],
                ECHO.identifier: ["echo"],
            },
            id="once_where_two_tasks_of_its_eval_call_are_restored",
        ),
    ],
)
def test_a_restore_row_names_the_dynamic_task_logs_written_with_its_logs(
    tmp_path: Path,
    in_logs: list[tuple[SynthTask, str]],
    in_archive: list[tuple[SynthTask, str]],
    expected: dict[str, list[str]],
) -> None:
    """A restored log counts as its task's result, and the samples that task sent to a fed task are only in the fed log, so the fed log comes back with it.

    A fed task is in no manifest, so nothing asks for its log by identifier. It is restored because the log it was written with is.
    """
    logs = tmp_path / "logs"
    archive = tmp_path / "logs-archive"
    for task, run_id in in_logs:
        write_log(logs, task, run_id=run_id)
    for task, run_id in in_archive:
        write_log(archive, task, run_id=run_id)

    delta = compute_delta(
        synth_manifest([ADDITION, ECHO, OTHER_MODEL]),
        synth_manifest([ADDITION]),
        logs=observe_logs(str(logs)),
        archived=observe_logs(str(archive)),
        running=[],
    )

    assert moved(delta, Change.RESTORE) == expected


def test_a_restore_brings_back_every_attempt_a_dynamic_task_s_log_was_written_with(
    tmp_path: Path,
) -> None:
    """A task resumed under a raised limit has an earlier attempt whose samples the later one reused, and the rollouts behind those samples are in the earlier attempt's fed log.

    Only the later attempt answers the limit the run asks for now. The earlier attempt comes back with it all the same, because its fed log stays in the directory only while it is there. An attempt that no fed log was written with has nothing depending on it and stays in the archive.
    """
    archive = tmp_path / "logs-archive"
    first = SynthTask("rollouts", args={"n": 1}, fed=True)
    second = SynthTask("rollouts", args={"n": 2}, fed=True)
    write_log(archive, ECHO, run_id="run-0", created=EARLIEST, selection={"limit": 2})
    write_log(archive, ECHO, run_id="run-1", created=EARLIER, selection={"limit": 3})
    write_log(archive, first, run_id="run-1", created=EARLIER)
    write_log(archive, ECHO, run_id="run-2", created=LATER, selection={"limit": 5})
    write_log(archive, second, run_id="run-2", created=LATER)

    delta = compute_delta(
        synth_manifest([ADDITION, ECHO], limit=5),
        synth_manifest([ADDITION], limit=5),
        logs=empty(),
        archived=observe_logs(str(archive)),
        running=[],
    )

    (row,) = delta.of(Change.RESTORE)
    assert sorted(Path(location).name[:13] for location in row.logs) == sorted(
        [EARLIER[:13], EARLIER[:13], LATER[:13], LATER[:13]]
    )
    assert moved(delta, Change.RESTORE) == {
        ECHO.identifier: ["echo", "echo", "rollouts", "rollouts"]
    }


def an_attempt_under_another_limit_and_a_fed_log_of_each(
    logs: Path, archive: Path
) -> dict[Path, list[Path]]:
    other = write_log(
        archive, ECHO, run_id="run-1", created=EARLIER, selection={"limit": 3}
    )
    first = write_log(
        archive,
        SynthTask("rollouts", args={"n": 1}, fed=True),
        run_id="run-1",
        created=EARLIER,
    )
    answering = write_log(
        archive, ECHO, run_id="run-2", created=LATER, selection={"limit": 5}
    )
    second = write_log(
        archive,
        SynthTask("rollouts", args={"n": 2}, fed=True),
        run_id="run-2",
        created=LATER,
    )
    return {other: [answering], first: [other], second: [answering]}


def two_tasks_of_one_eval_call_and_their_fed_log(
    logs: Path, archive: Path
) -> dict[Path, list[Path]]:
    echo = write_log(
        archive, ECHO, run_id="run-1", created=EARLIER, selection={"limit": 5}
    )
    other_model = write_log(
        archive, OTHER_MODEL, run_id="run-1", created=LATER, selection={"limit": 5}
    )
    fed = write_log(archive, FED, run_id="run-1", created=LATER)
    return {fed: [echo, other_model]}


def a_fed_log_with_a_task_of_its_eval_call_already_in_logs(
    logs: Path, archive: Path
) -> dict[Path, list[Path]]:
    write_log(logs, ADDITION, run_id="run-1", selection={"limit": 5})
    write_log(archive, ECHO, run_id="run-1", selection={"limit": 5})
    write_log(archive, FED, run_id="run-1")
    return {}


def attempts_under_the_run_s_settings_only(
    logs: Path, archive: Path
) -> dict[Path, list[Path]]:
    write_log(archive, ECHO, created=EARLIER, selection={"limit": 5}, status="error")
    write_log(archive, ECHO, created=LATER, selection={"limit": 5})
    return {}


@pytest.mark.parametrize(
    "shape",
    [
        an_attempt_under_another_limit_and_a_fed_log_of_each,
        two_tasks_of_one_eval_call_and_their_fed_log,
        a_fed_log_with_a_task_of_its_eval_call_already_in_logs,
        attempts_under_the_run_s_settings_only,
    ],
)
def test_a_restore_row_says_which_logs_come_back_only_beside_another(
    tmp_path: Path, shape: Callable[[Path, Path], dict[Path, list[Path]]]
) -> None:
    """A restore row says which of its logs are safe in the directory only beside another log, and beside which, so a restore can step over a log that will not move without leaving one of those alone.

    An attempt made under the run's settings is never one of them: the tend elects among those attempts, whichever are there. An attempt made under another limit comes back beside one of those. A fed log comes back beside a manifest task's log of its `eval()` call, which with two tasks in one worker is either task's, on its own row or on another. A fed log that already has such a log in the directory waits for nothing.
    """
    logs = tmp_path / "logs"
    archive = tmp_path / "logs-archive"
    logs.mkdir()
    expected = shape(logs, archive)

    delta = compute_delta(
        synth_manifest([ADDITION, ECHO, OTHER_MODEL], limit=5),
        synth_manifest([ADDITION], limit=5),
        logs=observe_logs(str(logs)),
        archived=observe_logs(str(archive)),
        running=[],
    )

    listed = {
        Path(location).name for row in delta.of(Change.RESTORE) for location in row.logs
    }
    needs = {
        Path(location).name: sorted(Path(beside).name for beside in others)
        for row in delta.of(Change.RESTORE)
        for location, others in row.needs.items()
    }
    assert needs == {
        log.name: sorted(other.name for other in others)
        for log, others in expected.items()
    }
    assert {name for others in needs.values() for name in others} <= listed
    assert not [
        row for row in delta.changes if row.change is not Change.RESTORE and row.needs
    ]


def test_an_archiving_row_leaves_out_a_dynamic_log_the_same_launch_keeps(
    tmp_path: Path,
) -> None:
    """A fed log is kept through any task of its `eval()` call, and the launch that drops one of them can restore another.

    The rows are about the directory as the launch leaves it. After the restore the next tend finds the fed log written with a manifest task's log and keeps it, so listing it on the archiving row would ask `--accept-archive` about a file that does not move.
    """
    logs = tmp_path / "logs"
    archive = tmp_path / "logs-archive"
    write_log(logs, ADDITION, run_id="run-0")
    write_log(logs, ECHO, run_id="run-1")
    write_log(logs, FED, run_id="run-1")
    write_log(archive, OTHER_MODEL, run_id="run-1")

    delta = compute_delta(
        synth_manifest([ADDITION, OTHER_MODEL]),
        synth_manifest([ADDITION, ECHO]),
        logs=observe_logs(str(logs)),
        archived=observe_logs(str(archive)),
        running=[],
    )

    assert moved(delta, Change.REMOVED) == {ECHO.identifier: ["echo"]}
    assert moved(delta, Change.RESTORE) == {OTHER_MODEL.identifier: ["addition"]}
    assert delta.rejoining == ()


@pytest.mark.parametrize(
    ("in_logs", "unreadable", "rejoins"),
    [
        pytest.param([(ECHO, "run-1")], False, True, id="its_creator_s_log_is_there"),
        pytest.param([(ECHO, "run-1")], True, True, id="and_another_log_is_unreadable"),
        pytest.param([(ECHO, "run-2")], False, False, id="no_log_of_its_eval_call"),
        pytest.param(
            [(ECHO, "run-2")], True, False, id="its_creator_may_be_the_unreadable_log"
        ),
        pytest.param(
            [(OTHER_MODEL, "run-1")], False, False, id="its_creator_is_an_orphan"
        ),
        pytest.param(
            [(ECHO, "run-1"), (FED, "run-1")],
            False,
            False,
            id="a_copy_of_it_is_already_there",
        ),
    ],
)
def test_an_archived_dynamic_log_rejoins_a_manifest_task_s_log_it_was_written_with(
    tmp_path: Path,
    in_logs: list[tuple[SynthTask, str]],
    unreadable: bool,
    rejoins: bool,
) -> None:
    """A fed log belongs in the directory while a manifest task's log of its `eval()` call is there, so one that is in the archive without it comes back.

    No task is restored here, so the log is on no row. It is listed apart, and a launch that only does this is not one with nothing to change.
    """
    logs = tmp_path / "logs"
    archive = tmp_path / "logs-archive"
    for task, run_id in in_logs:
        write_log(logs, task, run_id=run_id)
    if unreadable:
        write_unreadable(logs)
    fed = write_log(archive, FED, run_id="run-1")
    manifest = synth_manifest([ECHO])

    delta = compute_delta(
        manifest,
        manifest,
        logs=observe_logs(str(logs)),
        archived=observe_logs(str(archive)),
        running=[],
    )

    assert [Path(location).name for location in delta.rejoining] == (
        [fed.name] if rejoins else []
    )
    assert delta.of(Change.RESTORE) == []
    assert delta.additive is True
    assert delta.empty is not rejoins


def test_an_extend_says_what_the_epochs_became(tmp_path: Path) -> None:
    """`epochs 1 → 3` is what a reader can act on; a sample count only says it grew."""
    delta = compute_delta(
        synth_manifest([ECHO_3]),
        synth_manifest([ECHO]),
        logs=empty(),
        archived=empty(),
        running=[],
    )

    (row,) = delta.of(Change.EXTEND)
    assert row.epochs == (1, 3)
    assert row.samples == ECHO_3.samples * 3


def test_the_rows_are_ordered_additive_first(tmp_path: Path) -> None:
    """What the reader meets first is what they asked for; what it costs comes after."""
    delta = compute_delta(
        synth_manifest([ADDITION_SCALED, ECHO_3]),
        synth_manifest([ADDITION, ECHO]),
        logs=empty(),
        archived=empty(),
        running=[],
    )

    assert [row.change for row in delta.changes] == [
        Change.ADD,
        Change.EXTEND,
        Change.SUPERSEDED,
    ]


def test_a_moved_log_directory_is_not_additive_even_with_no_rows(
    tmp_path: Path,
) -> None:
    """The hole a row-counting gate leaves.

    Every identifier survives a `log_dir` edit, so the table is empty and the
    delta looks like the safest thing there is — while committing it re-runs the
    whole sweep into a new directory and leaves the results in the old one.
    """
    old_logs = tmp_path / "logs"
    for task in (ADDITION, ECHO):
        write_log(old_logs, task)

    delta = compute_delta(
        synth_manifest([ADDITION, ECHO]),
        synth_manifest([ADDITION, ECHO]),
        logs=ObservedLogs(log_dir=str(tmp_path / "logs2")),
        archived=empty(),
        running=[],
        stranded=observe_logs(str(old_logs)),
    )

    assert delta.changes == []
    assert delta.empty is False
    assert delta.additive is False
    assert delta.relocated is not None
    assert (delta.relocated.old, delta.relocated.new) == (
        str(old_logs),
        str(tmp_path / "logs2"),
    )
    assert delta.relocated.stranded == 2


def test_results_already_copied_into_the_new_directory_are_not_stranded(
    tmp_path: Path,
) -> None:
    """Counting the old directory wholesale would refuse a move that costs nothing.

    Copying the logs across before relaunching is the sensible way to move a run,
    and a task whose results are already in the new directory will not run again.
    The move is still reported — it is a real change and the reader should see it
    — but with nothing attributed to it.
    """
    old_logs = tmp_path / "logs"
    new_logs = tmp_path / "logs2"
    for task in (ADDITION, ECHO):
        write_log(old_logs, task)
        write_log(new_logs, task)

    delta = compute_delta(
        synth_manifest([ADDITION, ECHO]),
        synth_manifest([ADDITION, ECHO]),
        logs=observe_logs(str(new_logs)),
        archived=empty(),
        running=[],
        stranded=observe_logs(str(old_logs)),
    )

    assert delta.relocated is not None and delta.relocated.stranded == 0
    # still not additive: the reader is being told the run's directory changed,
    # and a launch that moved it silently is the thing being prevented
    assert delta.additive is False


def test_an_unmoved_log_directory_reports_no_relocation(tmp_path: Path) -> None:
    """The ordinary case, which must not pay for the rare one.

    `stranded` is `None` when the two directories agree, so nothing extra is read
    and nothing extra is reported.
    """
    delta = compute_delta(
        synth_manifest([ADDITION]),
        synth_manifest([ADDITION]),
        logs=empty(),
        archived=empty(),
        running=[],
    )

    assert delta.relocated is None
    assert (delta.additive, delta.empty) == (True, True)


def test_a_relocation_stops_every_live_worker(tmp_path: Path) -> None:
    """A worker's log directory is decided when it spawns, and it cannot be told otherwise.

    Its selection document names the old directory, so after a relocation every
    worker in flight is writing hours of work into a place the run no longer
    reads. Nothing archives it and no later turn finds it: the task simply runs
    again once the worker exits. So the fleet is stopped, and stopping it is
    part of what the operator is accepting.

    **Every worker, not only the ones whose tasks changed.** Any worker alive
    when the manifest is committed was spawned against the manifest being
    replaced, so all of them are writing to the old directory whatever their
    task's row says — including one running a task no manifest names.
    """
    old_logs = tmp_path / "logs"
    write_log(old_logs, ADDITION)

    delta = compute_delta(
        synth_manifest([ADDITION, ECHO]),
        synth_manifest([ADDITION, ECHO]),
        logs=ObservedLogs(log_dir=str(tmp_path / "logs2")),
        archived=empty(),
        running=[
            running(ADDITION, "addition_aaa_1"),
            running(ECHO, "echo_bbb_1"),
        ],
        stranded=observe_logs(str(old_logs)),
    )

    assert delta.relocated is not None
    assert delta.relocated.workers == ("addition_aaa_1", "echo_bbb_1")
    assert delta.stopping == ["addition_aaa_1", "echo_bbb_1"]


def test_a_packed_worker_loses_only_the_task_that_left(tmp_path: Path) -> None:
    """Stopping the process would cost the tasks nobody asked to stop.

    At the default width a task leaving the manifest and its process ending are
    the same act. Packed they come apart, and the delta has to say which of the
    two a caller is being told about — `leaving` is the subset, `wholesale` the
    processes that go regardless.
    """
    logs = tmp_path / "logs"
    write_log(logs, ECHO)
    packed = RunningWorker(
        worker="batch_abc_1",
        identifiers=(ADDITION.identifier, ECHO.identifier),
        pid=1,
        host="here",
    )

    delta = compute_delta(
        synth_manifest([ADDITION]),
        synth_manifest([ADDITION, ECHO]),
        logs=observe_logs(str(logs)),
        archived=empty(),
        running=[packed],
    )

    # the process is named, because something about it has to change
    assert delta.stopping == ["batch_abc_1"]
    # but only the departed task is going, so the survivor keeps running
    assert delta.leaving == {ECHO.identifier}
    assert delta.wholesale == set()


def test_a_relocation_takes_a_packed_worker_whole(tmp_path: Path) -> None:
    # the directory moved out from under everything in the process, so there is
    # no subset to compute and nothing in it is worth keeping where it is
    packed = RunningWorker(
        worker="batch_abc_1",
        identifiers=(ADDITION.identifier, ECHO.identifier),
        pid=1,
        host="here",
    )

    delta = compute_delta(
        synth_manifest([ADDITION, ECHO]),
        synth_manifest([ADDITION, ECHO]),
        logs=ObservedLogs(log_dir=str(tmp_path / "logs2")),
        archived=empty(),
        running=[packed],
        stranded=ObservedLogs(log_dir=str(tmp_path / "logs")),
    )

    assert delta.wholesale == {"batch_abc_1"}
    assert delta.leaving == set()


def test_a_worker_named_by_both_a_relocation_and_an_archive_row_is_stopped_once(
    tmp_path: Path,
) -> None:
    """The two reasons overlap, and stopping a worker twice would signal a pid that is already gone."""
    delta = compute_delta(
        synth_manifest([ADDITION]),
        synth_manifest([ADDITION, ECHO]),
        logs=ObservedLogs(log_dir=str(tmp_path / "logs2")),
        archived=empty(),
        running=[running(ECHO, "echo_bbb_1")],
        stranded=ObservedLogs(log_dir=str(tmp_path / "logs")),
    )

    assert [row.worker for row in delta.of(Change.REMOVED)] == ["echo_bbb_1"]
    assert delta.relocated is not None
    assert delta.stopping == ["echo_bbb_1"]


def test_a_changed_slice_is_reported_even_though_no_row_moves(tmp_path: Path) -> None:
    """The launch that used to say *nothing to change* while re-running the set.

    `limit` is identity-neutral, so both manifests name the same task with the
    same sample count and every row above is silent. What changed is which
    three samples — which `observe` catches per task from the logs themselves,
    and which this says at the moment somebody types it rather than leaving
    them to notice a full re-run at the next tend.
    """
    logs = tmp_path / "logs"
    write_log(logs, ADDITION)

    delta = compute_delta(
        synth_manifest([ADDITION], limit=(5, 10)),
        synth_manifest([ADDITION], limit=(0, 5)),
        logs=observe_logs(str(logs)),
        archived=empty(),
        running=[],
    )

    assert not delta.changes
    assert not delta.empty
    assert delta.reshaped is not None
    assert delta.reshaped.fields == ("limit",)
    assert delta.reshaped.affected == 1
    # nothing leaves logs/, so this is not the gate's business
    assert delta.additive


def test_a_changed_slice_stops_the_fleet_running_the_old_one(tmp_path: Path) -> None:
    """A worker's slice is fixed when it spawns, so it cannot be told the new one.

    Left running it spends hours producing a log the next tend reads as
    `reshaped` and re-runs from nothing — the same waste a relocation produces,
    for the same reason, and it stops the same way. Every worker, not a subset:
    a slice is eval-set level, so there is no arm of the fleet still running
    the right one.
    """
    logs = tmp_path / "logs"
    write_log(logs, ADDITION)

    delta = compute_delta(
        synth_manifest([ADDITION], limit=(5, 10)),
        synth_manifest([ADDITION], limit=(0, 5)),
        logs=observe_logs(str(logs)),
        archived=empty(),
        running=[running(ADDITION, "add_abc_1")],
    )

    assert delta.reshaped is not None
    assert delta.reshaped.workers == ("add_abc_1",)
    assert delta.stopping == ["add_abc_1"]
    assert delta.wholesale == {"add_abc_1"}


def test_a_changed_gateway_is_reported_and_stops_the_fleet(tmp_path: Path) -> None:
    """A redirect re-runs harder than a reshape, so a launch cannot be silent about it.

    `observe` will not merely mark these tasks incomplete — it refuses to
    resume them, so every landed result is thrown away. Reporting only the
    slice left `--model-base-url` producing an empty delta and stopping no
    workers, which is the same silence the slice comparison was added to end.
    """
    logs = tmp_path / "logs"
    write_log(logs, ADDITION)
    elsewhere = synth_manifest([ADDITION]).model_copy(
        update={"overrides": EvalSetOverrides(model_base_url="https://new.example/v1")}
    )

    delta = compute_delta(
        elsewhere,
        synth_manifest([ADDITION]),
        logs=observe_logs(str(logs)),
        archived=empty(),
        running=[running(ADDITION, "add_abc_1")],
    )

    assert not delta.empty
    assert delta.reshaped is not None
    assert delta.reshaped.fields == ("model_base_url",)
    assert delta.reshaped.affected == 1
    assert delta.stopping == ["add_abc_1"]


RESTORABLE: list[
    tuple[str, dict[str, Any], dict[str, Any], EvalSetOverrides | None, bool]
] = [
    (
        "the slice it was produced under",
        {"selection": {"limit": (5, 10)}},
        {"limit": (5, 10)},
        None,
        True,
    ),
    (
        "a slice nobody is asking for any more",
        {"selection": {"limit": (0, 5)}},
        {"limit": (5, 10)},
        None,
        False,
    ),
    (
        "a gateway the run has left",
        {"model_base_url": "https://old.example/v1"},
        {},
        EvalSetOverrides(model_base_url="https://new.example/v1"),
        False,
    ),
]


@pytest.mark.parametrize(
    ("ran", "wanted", "overrides", "restored"),
    [
        (ran, wanted, overrides, restored)
        for _, ran, wanted, overrides, restored in RESTORABLE
    ],
    ids=[case for case, _, _, _, _ in RESTORABLE],
)
def test_an_archived_log_is_restored_only_where_it_answers_the_question(
    tmp_path: Path,
    ran: dict[str, Any],
    wanted: dict[str, Any],
    overrides: EvalSetOverrides | None,
    restored: bool,
) -> None:
    """A restore says *that work does not run again*, which is a claim about the log.

    The identifier is what finds it and is not what makes the sentence true: a
    reshape compares the last two manifests, where an archived attempt can be
    from any era before them. Restoring one produced under a slice or a gateway
    the run has since left moves a log into `logs/` and re-runs the task at the
    next tend anyway — from nothing, where it was redirected.
    """
    archive = tmp_path / "logs-archive"
    write_log(archive, ADDITION, **ran)
    manifest = synth_manifest([ADDITION], **wanted)
    if overrides is not None:
        manifest = manifest.model_copy(update={"overrides": overrides})

    delta = compute_delta(
        manifest,
        manifest,
        logs=empty(),
        archived=observe_logs(str(archive)),
        running=[],
    )

    assert bool(delta.of(Change.RESTORE)) is restored


def test_a_task_an_older_attempt_answers_is_not_counted_as_running_again(
    tmp_path: Path,
) -> None:
    """The count is what the reader acts on, so it has to be what the tend will do.

    Reverting to a slice this workspace has already run leaves the attempt that
    answers it in `logs/`, where `observe` finds it and calls the task
    complete. Counting it here would promise a re-run that never happens, in
    the same sentence that is otherwise telling somebody the truth about a
    reshape.
    """
    logs = tmp_path / "logs"
    write_log(logs, ADDITION, selection={"limit": (0, 5)}, created=EARLIER)
    write_log(logs, ADDITION, selection={"limit": (5, 10)}, created=LATER)

    delta = compute_delta(
        synth_manifest([ADDITION], limit=(0, 5)),
        synth_manifest([ADDITION], limit=(5, 10)),
        logs=observe_logs(str(logs)),
        archived=empty(),
        running=[],
    )

    assert delta.reshaped is not None
    assert delta.reshaped.fields == ("limit",)
    assert delta.reshaped.affected == 0


def test_an_unchanged_gateway_is_nothing_to_change(tmp_path: Path) -> None:
    # both sides silent on it, which is every run that never overrode one
    delta = compute_delta(
        synth_manifest([ADDITION]),
        synth_manifest([ADDITION]),
        logs=empty(),
        archived=empty(),
        running=[],
    )

    assert delta.reshaped is None
    assert delta.empty


def test_an_unchanged_slice_is_still_nothing_to_change(tmp_path: Path) -> None:
    delta = compute_delta(
        synth_manifest([ADDITION], limit=3),
        synth_manifest([ADDITION], limit=3),
        logs=empty(),
        archived=empty(),
        running=[],
    )

    assert delta.reshaped is None
    assert delta.empty


Status = Literal["started", "success", "cancelled", "error"]

GATEWAY_A = "https://a.example/v1"
GATEWAY_B = "https://b.example/v1"


def copies(directory: Path, *statuses: Status) -> None:
    """Write copies of one fed log, in the order they were taken, each written after the one before.

    What a Steward release that does not recognise dynamic tasks leaves in the archive: it archives a fed log at every tend while its worker is still writing it, Inspect writes the file again at its next flush, and a second file of one name is archived under a suffix.
    """
    taken: list[Path] = []
    for index, status in enumerate(statuses):
        written = write_log(
            directory, FED, status=status, run_id="run-1", created=EARLIER
        )
        copy = written.with_name(f"{written.stem}-{index}{written.suffix}")
        written.rename(copy)
        os.utime(copy, (1_700_000_000 + index, 1_700_000_000 + index))
        taken.append(copy)
    # the first copy archived has the log's own name
    taken[0].rename(taken[0].with_name(taken[0].name.replace("-0.", ".")))


def one_finished_attempt(logs: Path, archive: Path) -> None:
    write_log(archive, ECHO, selection={"limit": 5})


def an_older_definition_s_success_and_an_unfinished_attempt(
    logs: Path, archive: Path
) -> None:
    write_log(archive, ECHO, created=EARLIER, selection={"limit": 3}, total=3)
    write_log(
        archive,
        ECHO,
        created=LATER,
        selection={"limit": 5},
        status="error",
        error="boom",
        completed=4,
    )


def a_creator_and_its_dynamic_log(logs: Path, archive: Path) -> None:
    write_log(archive, ECHO, run_id="run-1", selection={"limit": 5})
    write_log(archive, FED, run_id="run-1")


def copies_finished_last(logs: Path, archive: Path) -> None:
    write_log(archive, ECHO, run_id="run-1", selection={"limit": 5}, created=EARLIER)
    copies(archive, "started", "started", "success")


def copies_finished_first(logs: Path, archive: Path) -> None:
    write_log(archive, ECHO, run_id="run-1", selection={"limit": 5}, created=EARLIER)
    copies(archive, "error", "started")


def copies_none_finished(logs: Path, archive: Path) -> None:
    write_log(archive, ECHO, run_id="run-1", selection={"limit": 5}, created=EARLIER)
    copies(archive, "started", "started")


def an_earlier_creator_attempt_under_another_limit(logs: Path, archive: Path) -> None:
    write_log(
        archive,
        ECHO,
        run_id="run-1",
        created=EARLIER,
        selection={"limit": 3},
        total=3,
    )
    write_log(archive, FED, run_id="run-1", created=EARLIER)
    write_log(
        archive,
        ECHO,
        run_id="run-2",
        created=LATER,
        selection={"limit": 5},
        status="error",
        error="boom",
        completed=4,
    )


def an_earlier_creator_attempt_under_another_gateway(logs: Path, archive: Path) -> None:
    write_log(archive, ECHO, run_id="run-1", created=EARLIER, model_base_url=GATEWAY_A)
    write_log(archive, FED, run_id="run-1", created=EARLIER)
    write_log(
        archive,
        ECHO,
        run_id="run-2",
        created=LATER,
        model_base_url=GATEWAY_B,
        status="error",
        error="boom",
        completed=4,
    )


def a_creator_attempt_that_answers_another_definition_only(
    logs: Path, archive: Path
) -> None:
    write_log(archive, ECHO, run_id="run-1", selection={"limit": 3}, total=3)
    write_log(archive, FED, run_id="run-1")


def a_dynamic_log_archived_apart_from_its_creator_s(logs: Path, archive: Path) -> None:
    write_log(logs, ECHO, run_id="run-1", selection={"limit": 5}, created=EARLIER)
    copies(archive, "started", "success")


def limited(*tasks: SynthTask) -> Manifest:
    return synth_manifest(list(tasks), limit=5)


def redirected(*tasks: SynthTask) -> Manifest:
    return synth_manifest(list(tasks)).model_copy(
        update={"overrides": EvalSetOverrides(model_base_url=GATEWAY_B)}
    )


@pytest.mark.parametrize(
    ("shape", "manifest", "back", "state", "reason"),
    [
        pytest.param(
            one_finished_attempt,
            limited,
            ["19 echo success"],
            TaskState.COMPLETE,
            None,
            id="one_finished_attempt",
        ),
        pytest.param(
            an_older_definition_s_success_and_an_unfinished_attempt,
            limited,
            ["20 echo error"],
            TaskState.INCOMPLETE,
            IncompleteReason.ERROR,
            id="an_older_definition_s_success_and_an_unfinished_attempt",
        ),
        pytest.param(
            a_creator_and_its_dynamic_log,
            limited,
            ["19 echo success", "19 rollouts success"],
            TaskState.COMPLETE,
            None,
            id="a_creator_and_its_dynamic_log",
        ),
        pytest.param(
            copies_finished_last,
            limited,
            ["18 echo success", "18 rollouts success"],
            TaskState.COMPLETE,
            None,
            id="copies_of_a_dynamic_log_the_finished_one_last",
        ),
        pytest.param(
            copies_finished_first,
            limited,
            ["18 echo success", "18 rollouts error"],
            TaskState.COMPLETE,
            None,
            id="copies_of_a_dynamic_log_the_finished_one_first",
        ),
        pytest.param(
            copies_none_finished,
            limited,
            ["18 echo success", "18 rollouts started"],
            TaskState.COMPLETE,
            None,
            id="copies_of_a_dynamic_log_none_finished",
        ),
        pytest.param(
            an_earlier_creator_attempt_under_another_limit,
            limited,
            ["18 echo success", "18 rollouts success", "20 echo error"],
            TaskState.INCOMPLETE,
            IncompleteReason.ERROR,
            id="an_earlier_creator_attempt_under_another_limit",
        ),
        pytest.param(
            an_earlier_creator_attempt_under_another_gateway,
            redirected,
            ["18 echo success", "18 rollouts success", "20 echo error"],
            TaskState.INCOMPLETE,
            IncompleteReason.ERROR,
            id="an_earlier_creator_attempt_under_another_gateway",
        ),
        pytest.param(
            a_creator_attempt_that_answers_another_definition_only,
            limited,
            [],
            TaskState.MISSING,
            None,
            id="a_creator_attempt_that_answers_another_definition_only",
        ),
        pytest.param(
            a_dynamic_log_archived_apart_from_its_creator_s,
            limited,
            ["18 rollouts success"],
            TaskState.COMPLETE,
            None,
            id="a_dynamic_log_archived_apart_from_its_creator_s",
        ),
    ],
)
def test_what_a_launch_restores_is_what_the_next_tend_elects_and_keeps(
    tmp_path: Path,
    shape: Callable[[Path, Path], None],
    manifest: Callable[..., Manifest],
    back: list[str],
    state: TaskState,
    reason: IncompleteReason | None,
) -> None:
    """The logs a launch moves back are the ones the tend after it treats as the run's: it archives none of them, it elects the attempt the restore row put first, and that attempt was made under the settings the run asks for.

    Each case is an archive a workspace can hold when `echo` is put back into the definition. The launch's moves are carried out for real and the directory is read again, as the tend that ends the launch reads it.

    A fed task keeps one log, the most complete copy of it, so a copy taken while the log was still being written never comes back to be read as a second, unfinished log.
    """
    logs = tmp_path / "logs"
    archive = tmp_path / "logs-archive"
    logs.mkdir()
    shape(logs, archive)
    new = manifest(ECHO)
    held = {path.name for path in logs.iterdir()}

    delta = compute_delta(
        new,
        manifest(),
        logs=observe_logs(str(logs)),
        archived=observe_logs(str(archive)),
        running=[],
    )
    rows = delta.of(Change.RESTORE)
    for location in (*(log for row in rows for log in row.logs), *delta.rejoining):
        restore_log(location, str(logs))
    after = observe_logs(str(logs))
    observed = observe_tasks(new, after)
    echo, *dynamic = observed.tasks

    assert (
        sorted(
            f"{attempt.created[11:13]} {attempt.task} {attempt.status}"
            for attempts in after.attempts.values()
            for attempt in attempts
            if Path(attempt.location).name not in held
        )
        == back
    )
    assert (echo.state, echo.reason) == (state, reason)
    for row in rows:
        assert echo.current is not None and echo.task is not None
        assert Path(echo.current.location).name == Path(row.logs[0]).name
        assert answers_shape(new, echo.task, echo.current)
    assert [(task.state, len(task.attempts)) for task in dynamic] == [
        (TaskState.DYNAMIC, 1) for _ in dynamic
    ]
    assert not [
        action
        for action in reconcile(new, InFlight(), observed, pool=Pool()).actions
        if isinstance(action, ArchiveLog)
    ]
