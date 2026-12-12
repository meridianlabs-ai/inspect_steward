"""What a report shows for a dynamic task's log in each state it can be in.

Three places speak about a dynamic task's samples: its row in the table, the dynamic clause of the totals line, and the failure table. They have to be about the same samples, and the scoring note has to be about none of them: it is over the run's own tasks. The cases here are the states where they could differ: a log its worker abandoned, a log that is not known to belong to the run, and a log held in the directory after its creator left the definition.

Real tends over synthetic logs, because the failure table comes from detection and the note from the marks a ruling wrote.
"""

from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from inspect_steward._cli.main import steward
from inspect_steward._evalset.observe import RunMatch, TaskState
from inspect_steward._tend import Progress, TendResult, status
from inspect_steward._tend.items import KEPT_DYNAMIC, UNREADABLE
from inspect_steward._tend.progress import TaskProgress, display_keys, fleet_totals
from inspect_steward._tend.render import collect_markdown, marks_note, status_markdown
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


def ruling_timeouts(workspace: Workspace) -> TendResult:
    """Rule the provider timeouts, have the mark written, and tend again: excluded in the run's own tasks, and scored as recorded in dynamic tasks, where an `exclude` is refused."""
    opened = turn(workspace)
    for anomaly in opened.anomalies.open:
        if "APITimeoutError" in anomaly.class_key:
            ruling: dict[str, Any] = {
                "class": anomaly.class_key,
                "disposition": "score" if anomaly.dynamic else "exclude",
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

    The log never finishes, so its header has no counts, and nothing is running it. Its counts are the samples that were read to class its errors, so the row, the dynamic clause and the failure table all describe those eight. The scoring note counts the samples of the run's own task and none of a dynamic task.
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
    # the resumed creator ended in a later call with one sample errored, and
    # with a dynamic task of its own
    write_log(
        workspace.logs,
        CREATOR,
        run_id="run-2",
        created=LATER,
        completed=1,
        samples=[errored("c0"), SynthSample("c1", score=1.0)],
    )
    finished = finished_rollouts(workspace, run_id="run-2", created=LATER)

    result = ruling_timeouts(workspace)

    held = row(result, abandoned)
    assert (held.completed, held.total, held.errored) == (3, 8, 5)
    # the failure table's count for the task is the row's
    assert result.dispositions.outcomes[abandoned.identifier] == {"errored": 5}
    assert result.dispositions.outcomes[finished.identifier] == {"errored": 1}
    assert result.dispositions.outcomes[CREATOR.identifier] == {"excluded": 1}
    assert fleet_totals(result.progress) == (
        "1/2 samples · 50% · 1 errored · plus 5/11 in 2 dynamic tasks, 6 errored"
    )
    assert marks_note(result) == "Scores are over 1 of 2 samples (1 excluded)."
    assert any(
        "rollouts" in line and "3/8" in line for line in progress_table(result.progress)
    )


def test_a_log_not_known_to_be_the_run_s_is_shown_and_summed_nowhere(
    tmp_path: Path,
) -> None:
    """While a log in the directory is unreadable, a dynamic task's log with no creator in sight is kept in case the unreadable log is its creator's.

    Its errored samples are not classed, so it is in no figure a class feeds: not the dynamic clause, not the failure table. It still has a row, and the totals line says there is one such row and what ends it.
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

    result = turn(workspace)

    assert fleet_totals(result.progress) == (
        "2/2 samples · 100% · plus 2/3 in 1 dynamic task, 1 errored · "
        "1 dynamic task not counted until every log reads"
    )
    assert stray.identifier not in result.dispositions.outcomes
    assert row(result, matched).run_match is RunMatch.MATCHED
    kept = row(result, stray)
    assert kept.run_match is RunMatch.UNDETERMINED
    assert (kept.completed, kept.total) == (4, 5)


def test_a_dropped_creator_s_held_logs_are_shown_as_leaving_and_summed_nowhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dynamic task's log held after its creator left the definition is an orphan's: it has a row, with its worker's counts, and it is not the run's dynamic work.

    The totals line is the kept task's figures alone, with no dynamic clause.
    """
    workspace, _, _, added = dropped_creator(tmp_path, monkeypatch, level=9, dynamic=2)

    result = turn(workspace)

    held = [row(result, task) for task in added]
    assert [(one.state, one.running, one.total) for one in held] == [
        (TaskState.ORPHANED, 3, 3)
    ] * 2
    assert result.progress.dynamic == []
    assert fleet_totals(result.progress) == "0/400 samples · 0% · 9 running"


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
    """A tend that cannot read a log archives no dynamic task's log on what the other logs say, and an item says what is waiting on the unreadable file.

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

    (waiting,) = [item for item in failed.items if item.kind == KEPT_DYNAMIC]
    assert row(failed, fed).run_match is RunMatch.UNDETERMINED
    # the dropped task's own log is an orphan whatever else reads
    assert failed.summary.archiving == 1
    assert waiting.summary.startswith(
        "the log of 1 dynamic task stays in the log directory and is counted "
        f"nowhere while {creator.name} cannot be read, because that file may be "
        "the log of a task it ran with"
    )
    assert [Path(location).name for location in read.archived] == [left.name]
    assert row(read, fed).run_match is RunMatch.MATCHED
    assert fleet_totals(read.progress) == (
        "2/2 samples · 100% · plus 2/3 in 1 dynamic task, 1 errored"
    )


@pytest.mark.parametrize(
    ("dynamic", "acknowledged", "said"),
    [
        pytest.param(0, None, [UNREADABLE], id="no_log_is_kept"),
        pytest.param(2, None, [KEPT_DYNAMIC, UNREADABLE], id="file_not_acknowledged"),
        pytest.param(2, "before", [KEPT_DYNAMIC], id="file_acknowledged_before"),
        pytest.param(2, "while", [KEPT_DYNAMIC], id="file_acknowledged_while_kept"),
    ],
)
def test_the_logs_kept_for_an_unreadable_file_are_said_whatever_was_acknowledged_of_the_file(
    dynamic: int,
    acknowledged: str | None,
    said: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """That a file does not read and that dynamic task logs are kept for it are two items, so an acknowledgment of the file neither hides the kept logs nor records them.

    A stray file in the directory never reads. A relaunch then drops the creator, whose log is archived as an orphan's, and its dynamic tasks' logs are kept for the stray file. The file's item says only that the file did not read, in every case, and the kept logs' item is open until it is acknowledged itself.
    """
    create_workspace(tmp_path, git=False)
    plain = SynthTask("addition", samples=2)
    workspace, _ = prepared(tmp_path, [plain, CREATOR])
    monkeypatch.chdir(workspace.root)
    write_log(workspace.logs, plain)
    write_log(workspace.logs, CREATOR, run_id="run-1")
    for call in range(dynamic):
        write_log(
            workspace.logs,
            SynthTask("rollouts", args={"call": call}, samples=3, fed=True),
            run_id="run-1",
        )
    stray = write_unreadable(workspace.logs, name="stray", created=EARLY)
    plainly = f"{stray.name} could not be read as a log (ValueError: "

    def acknowledge(kind: str) -> str:
        done = CliRunner().invoke(
            steward,
            ["ack", f"{kind}:{stray.name}", "--by", "operator", "--reason", "r"],
        )
        assert done.exit_code == 0, done.output
        return done.output

    def about_the_file(result: TendResult) -> list[str]:
        return [
            item.kind
            for item in result.items
            if item.kind in (KEPT_DYNAMIC, UNREADABLE)
        ]

    before = turn(workspace)
    recorded = acknowledge(UNREADABLE) if acknowledged == "before" else ""
    prepared(tmp_path, [plain])
    kept = turn(workspace)
    if acknowledged == "while":
        recorded = acknowledge(UNREADABLE)
    after = turn(workspace)

    assert about_the_file(before) == [UNREADABLE]
    assert [
        item.summary.startswith(plainly) and "dynamic" not in item.summary
        for result in (before, kept, after)
        for item in result.items
        if item.kind == UNREADABLE
    ] == [True] * (3 if acknowledged is None else 1 if acknowledged == "before" else 2)
    assert "dynamic" not in recorded
    assert about_the_file(after) == said
    if dynamic:
        (waiting,) = [item for item in after.items if item.kind == KEPT_DYNAMIC]
        assert waiting.id in kept.appeared
        assert waiting.summary == (
            "the logs of 2 dynamic tasks stay in the log directory and are counted "
            f"nowhere while {stray.name} cannot be read, because that file may be "
            "the log of a task they ran with; once every log reads or the "
            "unreadable ones are moved out, a tend counts them with the run or "
            "archives them as a dropped task's, and a signoff that goes ahead "
            "without the unreadable ones archives them"
        )
        acknowledge(KEPT_DYNAMIC)
        assert about_the_file(turn(workspace)) == [
            kind for kind in said if kind != KEPT_DYNAMIC
        ]


@pytest.mark.parametrize(
    ("added", "named"),
    [
        pytest.param(None, True, id="no_dynamic_task"),
        pytest.param("mockllm/model", True, id="under_its_creator_s_model"),
        pytest.param("mockllm/other", False, id="under_a_model_of_its_own"),
    ],
)
def test_the_model_every_row_ran_under_is_named_with_a_dynamic_task_in_the_table(
    added: str | None, named: bool, tmp_path: Path
) -> None:
    """A dynamic task's row has the model its log records, so a run whose every row ran under one model names it under the table, in the agent's page and in the signed report.

    A dynamic task that ran under a model of its own is a row that does not share the run's, and then no page says that every task ran under one model.
    """
    create_workspace(tmp_path, git=False)
    workspace, _ = prepared(tmp_path, [CREATOR])
    write_log(
        workspace.logs,
        CREATOR,
        run_id="run-1",
        completed=1,
        samples=[errored("s0"), SynthSample("s1", score=1.0)],
    )
    if added is not None:
        write_log(
            workspace.logs,
            SynthTask("rollouts", model=added, samples=3, fed=True),
            run_id="run-1",
        )

    result = turn(workspace)

    said = [
        "mockllm/model ·" in progress_table(result.progress)[-1]
        or progress_table(result.progress)[-1].strip() == "mockllm/model",
        "All tasks ran against `mockllm/model`." in collect_markdown(result),
        "Every task runs `mockllm/model`." in workspace.anomalies.read_text(),
    ]
    assert said == [named] * 3
    if added is not None:
        (dynamic,) = [row for row in result.progress.rows if not row.counted]
        assert (dynamic.name, dynamic.model) == ("rollouts", added)


def test_two_dynamic_tasks_with_one_name_are_told_apart_wherever_they_are_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A creator added two tasks called `rollouts`. Each is named with the start of its task id in the tables, in the report's scope, sample list and by-task rows, in `analysis.md`'s headings, and in the names the verbs take.

    The name is the same at every tend, and a dynamic task that is the only one of its name is called by the name alone in a table.
    """
    create_workspace(tmp_path, git=False)
    workspace, _ = prepared(tmp_path, [CREATOR])
    write_log(workspace.logs, CREATOR, run_id="run-1", created=EARLY)
    alone = turn(workspace)
    first = finished_rollouts(workspace, run_id="run-1", created=EARLY)
    one = turn(workspace)
    second = SynthTask("rollouts", args={"call": "again"}, samples=3, fed=True)
    write_log(
        workspace.logs,
        second,
        run_id="run-1",
        created=EARLY,
        total=3,
        completed=2,
        samples=[
            errored("r0"),
            SynthSample("r1", score=1.0),
            SynthSample("r2", score=1.0),
        ],
    )
    opened = turn(workspace)
    (timeouts,) = [anomaly.class_key for anomaly in opened.anomalies.open]
    ruling: dict[str, Any] = {
        "class": timeouts,
        "disposition": "score",
        "reason": "the provider was down",
        "by": "kaia",
    }
    append_event(workspace.journal, RULING, **ruling)

    result = turn(workspace)

    names = {
        task.identifier: f"rollouts (task {task.task_id[:12]})"
        for task in (first, second)
    }
    a, b = names[first.identifier], names[second.identifier]
    assert a != b
    assert alone.progress.rows[0].key == "search[default]@mockllm/model"
    # the only dynamic task of its name is called by the name in a table, and
    # by its full key in a statement that names it alone
    assert display_keys(one.progress)[first.identifier] == "rollouts"
    assert row(one, first).key == a
    assert {
        identifier: key
        for identifier, key in display_keys(result.progress).items()
        if identifier in names
    } == names
    assert row(result, first).key == a

    table = progress_table(result.progress)
    assert {line.split("  ")[0] for line in table[1:3]} == {f"↳ {a}", f"↳ {b}"}
    report = workspace.anomalies.read_text()
    by_task = report[report.index("## By task") : report.index("## `")]
    assert f"{a}  " in by_task and f"{b}  " in by_task
    assert f"2 samples in `{a}`, `{b}`" in report or (
        f"2 samples in `{b}`, `{a}`" in report
    )
    assert f"`{a}/r0:1`" in report and f"`{b}/r0:1`" in report
    headings = [
        line
        for line in workspace.analysis.read_text().splitlines()
        if line.startswith("## ")
    ]
    assert f"## {a}" in headings and f"## {b}" in headings
    assert len(headings) == len(set(headings)) == 3

    # a verb takes the name the table shows: the whole name is one task, and
    # the name they share is refused as two
    monkeypatch.chdir(workspace.root)
    said = [
        CliRunner().invoke(steward, ["rule", token, "--reason", "r", "--by", "kaia"])
        for token in (a, "rollouts")
    ]
    assert f"nothing is proposed for {a}" in said[0].output
    assert "'rollouts' names 2 tasks" in said[1].output
    assert a in said[1].output and b in said[1].output


def test_a_dynamic_task_s_row_is_marked_on_every_page_that_shows_the_task_table(
    tmp_path: Path,
) -> None:
    """The terminal table, `status.md`, the `steward status` page and `steward collect` each mark a dynamic task's row `↳`, and each carries the totals line that says its samples are not the run's.

    One dynamic task belongs to the run and one is kept only while a file cannot be read, so the line has both of its dynamic clauses. On the agent's page the mark is outside the backticks, where the key inside them is what a verb takes.
    """
    create_workspace(tmp_path, git=False)
    workspace, _ = prepared(tmp_path, [CREATOR])
    write_log(workspace.logs, CREATOR, run_id="run-1", created=EARLY)
    finished_rollouts(workspace, run_id="run-1", created=EARLY)
    write_log(workspace.logs, SynthTask("strays", samples=5, fed=True), run_id="run-9")
    write_unreadable(workspace.logs, name="stray", created="2026-08-01T00:00:00+00:00")

    result = turn(workspace)

    totals = (
        "2/2 samples · 100% · plus 2/3 in 1 dynamic task, 1 errored · "
        "1 dynamic task not counted until every log reads"
    )
    terminal = progress_table(result.progress)
    assert [line.split()[0] for line in terminal[:3]] == ["✓", "↳", "↳"]
    assert terminal[-1] == f"  mockllm/model · {totals}"
    for page in (workspace.status.read_text(), status_markdown(result, header=False)):
        assert "| `search` " in page
        assert "| `↳ rollouts` " in page and "| `↳ strays` " in page
        assert totals in page
    collect = collect_markdown(result)
    assert "| `search` " in collect
    assert "| ↳ `rollouts` " in collect and "| ↳ `strays` " in collect
    assert collect.count(totals) == 1
    assert "| dynamic    |     2 |" in collect


def test_a_run_with_no_dynamic_task_says_nothing_of_dynamic_tasks_in_collect(
    tmp_path: Path,
) -> None:
    """The agent's page of a run with no dynamic task reads as it always has: no row is marked, the totals line stays on the operator's page, and the state table has no row for a state none of its tasks can be in."""
    create_workspace(tmp_path, git=False)
    other = SynthTask("probe", samples=2)
    workspace, _ = prepared(tmp_path, [CREATOR, other])
    write_log(workspace.logs, CREATOR)
    write_log(workspace.logs, other)

    result = turn(workspace)

    assert "4/4 samples · 100%" in workspace.status.read_text()
    collect = collect_markdown(result)
    assert "↳" not in collect
    assert "samples ·" not in collect
    states = collect[collect.index("| state") : collect.index("2 tasks ·")]
    assert [line.split()[1] for line in states.splitlines()[2:] if line] == [
        "complete",
        "incomplete",
        "missing",
        "orphaned",
    ]
