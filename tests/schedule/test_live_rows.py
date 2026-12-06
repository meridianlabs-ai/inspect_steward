"""What a turn does with a row a worker reports that names no observed log.

The fleet read is substituted, as it is for the parked and stuck items (`test_items.py`): a row lives on a running worker's socket and no directory holds one. Everything else is the real turn, and the read itself is covered against a real socket in `tests/worker/test_live.py`.
"""

from pathlib import Path

import pytest
from inspect_steward._tend import status
from inspect_steward._worker import LiveFleet
from inspect_steward._worker.live import UnplacedRow
from inspect_steward._workspace import Workspace

from .._logs import SynthTask, write_log
from .test_tend import prepared, turn

CREATOR = SynthTask("search", samples=400)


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
