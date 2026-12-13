"""What a turn reports for a dynamic task's log: its row, the totals line, the failure table, and the pages that show them.

Real tends over synthetic logs, because the failure table comes from detection, the scoring note from the marks a ruling wrote, and the pages from the turn that writes them. What a row and the totals line are computed from is covered without a turn in `test_progress.py`.
"""

import json
from pathlib import Path
from typing import Literal

import pytest
from click.testing import CliRunner
from inspect_ai.log import read_eval_log, write_eval_log
from inspect_steward._cli.main import steward
from inspect_steward._evalset.observe import TaskState
from inspect_steward._tend import TendResult, status
from inspect_steward._tend.progress import TaskProgress, fleet_totals
from inspect_steward._tend.render import collect_markdown, marks_note, status_markdown
from inspect_steward._tend.table import progress_table
from inspect_steward._workspace import Workspace, create_workspace

from .._logs import SynthSample, SynthTask, write_log
from ..anomaly.test_items import CLASS, errored, ruling
from ..marks._runner import apply_marks
from .test_tend import prepared, turn

CREATOR = SynthTask("search", samples=2)
ROLLOUTS = SynthTask("rollouts", samples=3, fed=True)


def finished_rollouts(workspace: Workspace) -> Path:
    """The finished log of a dynamic task the creator added: three samples, one of them errored."""
    return write_log(
        workspace.logs,
        ROLLOUTS,
        run_id="run-1",
        completed=2,
        samples=[
            errored("r0"),
            SynthSample("r1", score=1.0),
            SynthSample("r2", score=1.0),
        ],
    )


def row(result: TendResult, task: SynthTask) -> TaskProgress:
    (found,) = [
        row for row in result.progress.rows if row.identifier == task.identifier
    ]
    return found


@pytest.mark.parametrize(
    "ended",
    [
        # the worker died, so the log never finishes
        pytest.param("started", id="abandoned"),
        # the worker was stopped, so the log ended without its results
        pytest.param("error", id="ended_in_error"),
        pytest.param("cancelled", id="cancelled"),
    ],
)
def test_the_row_of_a_log_with_no_counts_in_its_header_is_counted_from_the_samples_read(
    tmp_path: Path, ended: Literal["started", "error", "cancelled"]
) -> None:
    """A worker left a dynamic task's log holding eight samples, five of them errored, and no counts in its header.

    Nothing is running the log. Its counts are the samples that were read to class its errors, so the row, the dynamic clause and the failure table all describe those eight. The scoring note counts the samples of the run's own task and none of a dynamic task.
    """
    create_workspace(tmp_path, git=False)
    workspace, _ = prepared(tmp_path, [CREATOR])
    write_log(
        workspace.logs,
        CREATOR,
        run_id="run-1",
        completed=1,
        samples=[errored("c0"), SynthSample("c1", score=1.0)],
    )
    abandoned = SynthTask("rollouts", samples=8, fed=True)
    left = write_log(
        workspace.logs,
        abandoned,
        status=ended,
        run_id="run-1",
        samples=[
            *(errored(f"r{n}") for n in range(5)),
            *(SynthSample(f"r{n}", score=1.0) for n in range(5, 8)),
        ],
    )
    if ended != "started":
        # an eval that is stopped writes its samples and no results
        log = read_eval_log(str(left))
        log.results = None
        write_eval_log(log, str(left))
    turn(workspace)
    # the creator's own failure is excluded and the mark written; an `exclude`
    # is refused for the dynamic task's class, which stays open
    ruling(workspace, "exclude")
    turn(workspace)
    apply_marks(workspace)

    result = turn(workspace)

    held = row(result, abandoned)
    assert (held.completed, held.total, held.errored) == (3, 8, 5)
    assert result.dispositions.outcomes[abandoned.identifier] == {"errored": 5}
    assert fleet_totals(result.progress) == (
        "1/2 samples · 50% · 1 errored · plus 3/8 in 1 dynamic task, 5 errored"
    )
    assert marks_note(result) == "Scores are over 1 of 2 samples (1 excluded)."


def test_a_dynamic_log_no_readable_log_ties_to_the_run_waits_and_is_counted_nowhere(
    tmp_path: Path,
) -> None:
    """One worker ran the creator, which the definition still names, and a task that was dropped since. On a tend where the creator's log does not read, the only readable log of the dynamic task's `eval()` call is the dropped task's.

    One failed read is an ordinary event, so the dynamic task's log is not archived on that evidence. It waits as an orphan's log: it has a row, its errors are not raised and its samples are in no total. Once the creator's log reads, it is the run's again.
    """
    create_workspace(tmp_path, git=False)
    workspace, _ = prepared(tmp_path, [CREATOR])
    creator = write_log(workspace.logs, CREATOR, run_id="run-1")
    dropped = write_log(workspace.logs, SynthTask("removed", samples=2), run_id="run-1")
    finished_rollouts(workspace)
    whole = creator.read_bytes()

    creator.write_bytes(whole[:20])
    failed = status(workspace)
    creator.write_bytes(whole)
    read = turn(workspace)

    assert row(failed, ROLLOUTS).state is TaskState.ORPHANED
    # the dropped task's own log is an orphan whatever else reads
    assert failed.summary.archiving == 1
    assert failed.anomalies.open == ()
    assert fleet_totals(failed.progress) == "0/2 samples · 0% · 2 queued"
    assert [Path(location).name for location in read.archived] == [dropped.name]
    assert row(read, ROLLOUTS).state is TaskState.DYNAMIC
    assert [anomaly.class_key for anomaly in read.anomalies.open] == [
        f"{CLASS}:dynamic"
    ]
    assert fleet_totals(read.progress) == (
        "2/2 samples · 100% · plus 2/3 in 1 dynamic task, 1 errored"
    )


def test_a_dynamic_task_s_row_is_marked_on_every_page_that_shows_the_task_table(
    tmp_path: Path,
) -> None:
    """The terminal table, `status.md`, the `steward status` page and `steward collect` each mark a dynamic task's row `↳`, and each carries the totals line that says its samples are not the run's.

    On the agent's page the mark is outside the backticks, where the key inside them is what a verb takes.
    """
    create_workspace(tmp_path, git=False)
    workspace, _ = prepared(tmp_path, [CREATOR])
    write_log(workspace.logs, CREATOR, run_id="run-1")
    finished_rollouts(workspace)

    result = turn(workspace)

    totals = "2/2 samples · 100% · plus 2/3 in 1 dynamic task, 1 errored"
    terminal = progress_table(result.progress)
    assert [line.split()[0] for line in terminal[:2]] == ["✓", "↳"]
    assert terminal[-1] == f"  mockllm/model · {totals}"
    for page in (workspace.status.read_text(), status_markdown(result, header=False)):
        assert "| `search` " in page
        assert "| `↳ rollouts` " in page
        assert totals in page
    collect = collect_markdown(result)
    assert "| `search` " in collect
    assert "| ↳ `rollouts` " in collect
    assert collect.count(totals) == 1
    assert "| dynamic    |     1 |" in collect


@pytest.mark.parametrize("command", ["status", "tend"])
def test_a_turn_with_a_dynamic_task_prints_as_json(
    command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--json` prints the turn as it stands, so what a dynamic task fills in has to be something JSON can write: its state, the logs of its `eval()` call, and the class its failures are in."""
    create_workspace(tmp_path, git=False)
    workspace, _ = prepared(tmp_path, [CREATOR])
    creator = write_log(workspace.logs, CREATOR, run_id="run-1")
    finished_rollouts(workspace)
    monkeypatch.chdir(workspace.root)

    printed = CliRunner().invoke(steward, [command, "--json"])

    assert printed.exit_code == 0, printed.output
    document = json.loads(printed.output)
    (dynamic,) = [
        task for task in document["observed"]["tasks"] if task["state"] == "dynamic"
    ]
    assert [Path(log["location"]).name for log in dynamic["call_logs"]] == [
        creator.name
    ]
    assert [
        (window["class_key"], window["dynamic"])
        for window in document["anomalies"]["open"]
    ] == [(f"{CLASS}:dynamic", True)]


def test_a_run_with_no_dynamic_task_says_nothing_of_dynamic_tasks_in_collect(
    tmp_path: Path,
) -> None:
    """The agent's page of a run with no dynamic task has nothing about them: no row is marked, the totals line stays on the operator's page, and the state table has no row for a state none of its tasks can be in."""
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
