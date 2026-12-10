"""A launch that drops one task of a packed worker, on a local log directory.

`tests/worker/test_stop.py` covers what a partial stop does with the rows it is given. This covers what a launch gives it: the log directory is observed for real, so the locations are the `file://` URIs an observation of a local directory holds, and the control channel's rows carry the bare paths Inspect reports (`local_path`). The one fake is `inspect ctl`.
"""

from pathlib import Path
from typing import Any

import pytest
from inspect_ai._util.file import local_path
from inspect_steward._evalset.observe import observe_logs
from inspect_steward._launch.delta import Change, Delta, TaskChange
from inspect_steward._launch.launch import _stop
from inspect_steward._schedule import RunningWorker
from inspect_steward._worker import Stopped
from inspect_steward._worker.ctl import TaskRow
from inspect_steward._workspace import Workspace

from .._logs import SynthTask, write_running_eval

LEAVING = SynthTask("leaving")
STAYING = SynthTask("staying")

WORKER = RunningWorker(
    worker="pair_abc12345_1",
    identifiers=(LEAVING.identifier, STAYING.identifier),
    pid=4242,
    host="host",
)


def test_a_task_dropped_from_a_packed_worker_is_cancelled_on_a_local_log_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dropped task is cancelled and its sibling is not, with each side spelling the logs its own way.

    Compared as written the two spellings never match, the launch cancels nothing, and the dropped task goes on writing into `logs/` against a definition that no longer names it.
    """
    workspace = Workspace.at(tmp_path)
    for task in (LEAVING, STAYING):
        write_running_eval(workspace.logs, task, run_id="run-1")
    logs = observe_logs(workspace.logs)
    listing = [
        TaskRow(
            pid=WORKER.pid,
            task_id=f"id-{task.name}",
            task=task.name,
            status="running",
            log_location=local_path(logs.attempts[task.identifier][0].location),
        )
        for task in (LEAVING, STAYING)
    ]
    assert all(
        attempt.location.startswith("file://")
        for attempts in logs.attempts.values()
        for attempt in attempts
    )
    assert all(str(row.log_location).startswith("/") for row in listing)

    def list_tasks(pids: list[int]) -> list[TaskRow]:
        return listing

    cancelled: list[str] = []

    def cancel(task_id: str) -> dict[str, Any]:
        cancelled.append(task_id)
        return {}

    monkeypatch.setattr("inspect_steward._worker.stop.list_tasks", list_tasks)
    monkeypatch.setattr("inspect_steward._worker.stop.cancel_task", cancel)
    delta = Delta(
        changes=[
            TaskChange(
                change=Change.REMOVED,
                identifier=LEAVING.identifier,
                key="leaving",
                samples=LEAVING.samples,
                worker=WORKER.worker,
            )
        ]
    )
    failures: list[str] = []

    (stop,) = _stop(workspace, delta, [WORKER], logs, failures)

    assert cancelled == ["id-leaving"]
    assert stop.outcome is Stopped.CANCELLED
    assert stop.identifiers == (LEAVING.identifier,)
    assert failures == []
