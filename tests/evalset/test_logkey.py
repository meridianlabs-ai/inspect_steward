"""When a location a worker reports and a location Steward observed are the same log.

The two sides here are the real ones. The observed side is `observe_logs` over a directory on disk, which holds a local log as a `file://` URI. The reported side is composed the way Inspect composes it: the eval resolves the log directory it was handed (`absolute_file_path`), the recorder appends the file name, and the control channel applies `local_path` to the result before it reports it.
"""

from pathlib import Path

import pytest
from inspect_ai._util.file import absolute_file_path, local_path
from inspect_steward._evalset.logkey import TasksByLog, log_key
from inspect_steward._evalset.observe import observe_logs

from .._logs import SynthTask, write_log, write_running_eval

RUNNING = SynthTask("running")
RESUMED = SynthTask("resumed")


def reported(log_dir: str, name: str) -> str:
    """The location a worker handed `log_dir` reports for the log `name` in it."""
    return local_path(f"{absolute_file_path(log_dir).rstrip('/')}/{name}")


def test_a_local_log_is_found_by_the_bare_path_its_worker_reports(
    tmp_path: Path,
) -> None:
    """The observation holds a `file://` URI and the worker reports a path, and they are one log."""
    written = write_running_eval(tmp_path / "logs", RUNNING)
    logs = observe_logs(tmp_path / "logs")
    (attempt,) = logs.attempts[RUNNING.identifier]
    worker_says = reported(str(tmp_path / "logs"), written.name)

    assert attempt.location.startswith("file://")
    assert not worker_says.startswith("file://")
    assert TasksByLog.observed(logs).task(worker_says) == RUNNING.identifier


def test_every_attempt_names_its_task_and_not_only_the_current_one(
    tmp_path: Path,
) -> None:
    """A worker resuming a task writes the newest attempt, which is not the one a finished earlier attempt leaves current."""
    write_log(tmp_path, RESUMED, created="2026-08-23T19:00:00+00:00")
    resuming = write_running_eval(
        tmp_path, RESUMED, created="2026-08-23T20:00:00+00:00"
    )
    logs = observe_logs(tmp_path)

    current = logs.current(RESUMED.identifier)
    assert current is not None and log_key(current.location) != resuming.name
    tasks = TasksByLog.observed(logs)
    assert tasks.task(reported(str(tmp_path), resuming.name)) == RESUMED.identifier


def test_a_log_the_observation_does_not_hold_names_no_task(tmp_path: Path) -> None:
    write_running_eval(tmp_path, RUNNING)
    tasks = TasksByLog.observed(observe_logs(tmp_path))

    assert tasks.task(str(tmp_path / "2026-08-23T19-00-00+00-00_other_id.eval")) is None


@pytest.mark.parametrize(
    "spelling",
    [
        pytest.param("{root}/logs", id="as_resolved"),
        pytest.param("{root}/link", id="a_symlink_to_the_directory"),
        pytest.param("{root}/logs/", id="a_trailing_separator"),
        pytest.param("{root}//logs", id="a_doubled_separator"),
        pytest.param("{root}/x/../logs", id="a_parent_component"),
        pytest.param("file://{root}/logs", id="a_uri"),
    ],
)
def test_the_directory_s_spelling_does_not_decide_the_match(
    tmp_path: Path, spelling: str
) -> None:
    """A worker handed another spelling of the directory Steward observed is still writing the same logs."""
    written = write_running_eval(tmp_path / "logs", RUNNING)
    (tmp_path / "link").symlink_to(tmp_path / "logs")
    (tmp_path / "x").mkdir()
    tasks = TasksByLog.observed(observe_logs(tmp_path / "logs"))
    worker_says = reported(spelling.format(root=tmp_path), written.name)

    assert tasks.task(worker_says) == RUNNING.identifier
