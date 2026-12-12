"""`status --json`, `tend --json` and `launch --json` print a JSON document for a run whose records are filled in.

The three commands print the turn's result as it stands (`_cli.turn.turn_json`, `_cli.launch._launch_json`), so a field JSON cannot write fails the command only in the runs that fill it. They are run here on a run that has been through a ruling of every kind, a dynamic task and a scan, which is where a field that is empty in a clean run holds something.
"""

import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from inspect_steward._cli.main import steward
from inspect_steward._evalset.manifest import read_manifest, write_manifest
from inspect_steward._scan import initialize_scan, sync_scan
from inspect_steward._workspace import Workspace, create_workspace

from ._logs import SynthSample, SynthTask, write_log
from .anomaly.test_scan_items import MATERIAL, SCAN_ID, record
from .launch._fake import fake_capture
from .marks._runner import apply_marks
from .schedule.test_tend import paused, prepared, turn
from .timer._fake import fake_cron

EARLY, LATER = "2026-08-23T19:00:00+00:00", "2026-08-23T21:00:00+00:00"
CREATOR = SynthTask("search", samples=2)
FED = SynthTask("rollouts", samples=4, fed=True)
PROBE = SynthTask("probe", samples=4)
ECHO = SynthTask("echo", samples=4)
ADDITION = SynthTask("addition", samples=4)
TASKS = [CREATOR, PROBE, ECHO, ADDITION]


def errored(n: int, function: str) -> SynthSample:
    """A sample that raised in `function`, which is what its class is named after."""
    return SynthSample(
        n,
        error="ValueError('boom')",
        traceback=(
            "Traceback (most recent call last):\n"
            f'  File "/app/evals/tasks.py", line 10, in {function}\n'
            '    raise ValueError("boom")\n'
            "ValueError: boom\n"
        ),
    )


def error_class(function: str) -> str:
    return f"error:ValueError@evals/tasks.py:{function}"


def run(*argv: str) -> Any:
    return CliRunner().invoke(steward, list(argv))


def rule(finding: str, disposition: str, *more: str) -> None:
    ruled = run(
        "rule",
        finding,
        "--disposition",
        disposition,
        "--by",
        "kaia",
        "--reason",
        "decided",
        *more,
    )
    assert ruled.exit_code == 0, ruled.output


@pytest.fixture
def eventful(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Workspace:
    """A paused run that scans, with a ruling of every kind in force, two of them written into the logs or owed, a proposal standing, and a dynamic task's log its worker left unfinished.

    Paused, so that the `rerun` stays pending and no tend starts a worker.
    """
    create_workspace(tmp_path, git=False)
    workspace, manifest = prepared(tmp_path, TASKS)
    write_manifest(
        manifest.model_copy(update={"scan": MATERIAL, "eval_set_id": SCAN_ID}),
        workspace.manifest,
    )
    initialize_scan(MATERIAL, log_dir=str(workspace.logs), scan_id=SCAN_ID)
    monkeypatch.chdir(workspace.root)
    fake_cron(monkeypatch)
    fake_capture(monkeypatch, read_manifest(workspace.manifest))
    paused(workspace)

    # the creator's first worker died and left its dynamic task's log
    # unfinished with two errors in it; the creator then finished in a second
    # worker
    write_log(workspace.logs, CREATOR, status="started", run_id="run-1", created=EARLY)
    write_log(
        workspace.logs,
        FED,
        status="started",
        run_id="run-1",
        created=EARLY,
        samples=[errored(1, "rollout"), errored(2, "rollout")]
        + [SynthSample(n, score=1.0) for n in (3, 4)],
    )
    write_log(workspace.logs, CREATOR, run_id="run-2", created=LATER)
    probe = write_log(
        workspace.logs,
        PROBE,
        completed=3,
        samples=[
            errored(1, "zeroed"),
            SynthSample(2, limit="operator", limit_reason="killed", score=0.0),
            SynthSample(3, score=1.0),
            SynthSample(4, score=1.0),
        ],
    )
    record(workspace, str(probe), uuid="flagged", value=True, label="reward_hacking")
    record(workspace, str(probe), uuid="clean", value=False, label=None)
    sync_scan(log_dir=str(workspace.logs), scan_id=SCAN_ID)
    write_log(
        workspace.logs,
        ECHO,
        completed=2,
        samples=[errored(1, "excluded"), errored(2, "rerun")]
        + [SynthSample(n, score=1.0) for n in (3, 4)],
    )
    write_log(workspace.logs, ADDITION, status="started", created=EARLY)
    turn(workspace)

    rule(error_class("excluded"), "exclude")
    rule(error_class("zeroed"), "zero")
    rule(error_class("rerun"), "rerun")
    rule("limit:operator", "score")
    rule("task:vanished", "accept", "--effect", "addition stands unfinished")
    rule("reward_hacking", "dismiss")
    proposed = run(
        "propose",
        f"{error_class('rollout')}:dynamic",
        "--action",
        "score",
        "--reason",
        "they stand",
    )
    assert proposed.exit_code == 0, proposed.output
    turn(workspace)
    apply_marks(workspace)
    return workspace


@pytest.mark.parametrize(
    "command",
    [("status", "--json"), ("tend", "--json"), ("launch", "--no-timer", "--json")],
    ids=["status", "tend", "launch"],
)
def test_the_json_output_of_a_run_that_has_been_through_everything_is_a_document(
    command: tuple[str, ...], eventful: Workspace
) -> None:
    """Each command exits 0 and prints one JSON document, with the records a clean run leaves empty filled in: the marks of the `exclude` and the `zero`, the open class of the dynamic task's errors, the proposal on it, the pending `rerun`, the dynamic task's row, and the scan's coverage."""
    printed = run(*command)

    assert printed.exit_code == 0, printed.output
    document = json.loads(printed.output)
    result = document["turn"] if command[0] == "launch" else document
    assert result["dispositions"]["pending"] == {error_class("zeroed"): 1}
    assert sorted(
        (window["class_key"], window["state"]) for window in result["anomalies"]["open"]
    ) == [
        (error_class("rerun"), "ruled"),
        (f"{error_class('rollout')}:dynamic", "proposed"),
    ]
    assert sorted(
        window["ruling"]["disposition"] for window in result["anomalies"]["settled"]
    ) == ["accept", "dismiss", "exclude", "score", "zero"]
    assert len(result["anomalies"]["proposals"]) == 1
    assert result["summary"]["states"]["dynamic"] == 1
    assert result["scan"] is not None and result["coverage"]["by_task"]
