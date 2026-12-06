"""What a signature may say about an `exclude`: only what the journal records as written.

End to end over a run with dynamic tasks, whose logs are the ones a mark can fail to reach: a worker that dies leaves a dynamic task's log unfinished for good, and a file that will not read can leave a dynamic task's log unplaced. In each case the run must not be signed with an exclusion nobody wrote, and the report must count the samples the decision still covers.
"""

from pathlib import Path
from typing import Any

import pytest
from inspect_steward._evalset.instances import ClassedCache
from inspect_steward._evalset.observe import observe_logs, observe_tasks
from inspect_steward._schedule.reconcile import InFlight, RunningWorker
from inspect_steward._signoff import OPEN_WINDOW, UNDECIDED, UNWRITTEN
from inspect_steward._tend import collect_markdown
from inspect_steward._tend.detect import detect
from inspect_steward._tend.items import ANOMALY
from inspect_steward._tend.turn import TendResult
from inspect_steward._worker.live import LiveFleet, LiveSamples, LiveTask
from inspect_steward._workspace import (
    INSTANCE,
    OPENED,
    RULING,
    Workspace,
    append_event,
    create_workspace,
)

from .._logs import SynthSample, SynthTask, synth_manifest, write_log
from ..schedule.test_tend import prepared, turn
from .test_signoff import kinds, run, sign

TRACEBACK = (
    "Traceback (most recent call last):\n"
    '  File "/app/evals/rollouts.py", line 10, in solve\n'
    '    raise ValueError("boom")\n'
    "ValueError: boom\n"
)
EARLY, LATER = "2026-08-23T19:00:00+00:00", "2026-08-23T21:00:00+00:00"
CREATOR = SynthTask("search", samples=2)
FED = SynthTask("rollouts", samples=8, fed=True)
ERROR_CLASS = "error:ValueError@evals/rollouts.py:solve:dynamic"


def failed(n: int, *, limit: bool = False) -> SynthSample:
    """A sample that needs a decision: errored, or ended by an operator."""
    if limit:
        return SynthSample(n, limit="operator", limit_reason="killed", score=0.0)
    return SynthSample(n, error="ValueError('boom')", traceback=TRACEBACK)


def excluded_while_alive(
    workspace: Workspace, tasks: list[SynthTask], writing: SynthTask, errored: int
) -> str:
    """Journal what the tends recorded while a worker was alive and reporting errors in `writing`'s log, and the operator's `exclude` of them.

    Returns:
        The class the dynamic tasks' failed samples were ruled under.
    """
    (creator, *_) = tasks
    observed = observe_logs(workspace.logs)
    alive = detect(
        observe_tasks(synth_manifest(tasks), observed),
        observed,
        InFlight(
            running=[
                RunningWorker(
                    worker="w1", identifiers=(creator.identifier,), pid=4242, host="h"
                )
            ]
        ),
        LiveFleet(
            tasks={
                creator.identifier: LiveTask(pid=4242, identifier=creator.identifier),
                writing.identifier: LiveTask(
                    pid=4242,
                    identifier=writing.identifier,
                    samples=LiveSamples(errored=errored),
                ),
            }
        ),
        workers_dir=workspace.workers,
        cache=ClassedCache(),
    )
    (batch,) = [batch for batch in alive.batches if batch.dynamic]
    count = len(batch.instances)
    recorded: list[tuple[str, dict[str, Any]]] = [
        (OPENED, {"kind": batch.kind, "substrate": False, "dynamic": True}),
        (
            INSTANCE,
            {
                "count": count,
                "refs": [instance.ref for instance in batch.instances],
                "tasks": sorted({instance.task for instance in batch.instances}),
            },
        ),
        (
            RULING,
            {
                "disposition": "exclude",
                "reason": "rollouts that hit the bug",
                "by": "kaia",
                "effect": f"{count} samples excluded from scoring",
            },
        ),
    ]
    for event, fields in recorded:
        payload: dict[str, Any] = {"class": batch.class_key, **fields}
        append_event(workspace.journal, event, **payload)
    return batch.class_key


@pytest.mark.parametrize("ruled", [True, False])
def test_a_file_that_will_not_read_does_not_hide_what_a_dead_worker_left(
    ruled: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An acknowledged unreadable file is an answer about that file. It must not let the run be signed with an `exclude` that was never written into the dead worker's log, nor with that log's errored samples never raised.

    The worker running the creator was killed, which leaves the dynamic task's log unfinished for good. Ruled, the `exclude` was recorded while the worker was alive; unruled, the worker died before any tend read its errors.
    """
    create_workspace(tmp_path, git=False)
    workspace, _ = prepared(tmp_path, [CREATOR])
    write_log(workspace.logs, CREATOR, status="started", run_id="run-1", created=EARLY)
    write_log(
        workspace.logs,
        FED,
        status="started",
        run_id="run-1",
        created=EARLY,
        samples=[failed(n) for n in range(1, 6)]
        + [SynthSample(n, score=1.0) for n in range(6, 9)],
    )
    if ruled:
        excluded_while_alive(workspace, [CREATOR], FED, errored=5)
    # the creator was resumed in a second `eval()` call and finished
    write_log(workspace.logs, CREATOR, run_id="run-2", created=LATER)
    (workspace.logs / "broken.eval").write_bytes(b"not a log")
    monkeypatch.chdir(workspace.root)
    turn(workspace)
    acknowledged = run(
        "ack", "unreadable:broken.eval", "--by", "operator", "--reason", "a stray file"
    )
    assert acknowledged.exit_code == 0, acknowledged.output
    turn(workspace)

    refused = sign(workspace)

    assert refused.signature is None
    assert kinds(refused) == [OPEN_WINDOW, UNDECIDED]
    assert [
        (window.class_key, window.evidence.count)
        for window in refused.turn.anomalies.open
    ] == [(ERROR_CLASS, 5)]
    assert [caveat.decision for caveat in refused.turn.caveats] == ["acknowledged"]
    assert refused.turn.dispositions.by_task[FED.identifier] == {"undecided": 5}


def test_a_ruled_sample_the_turn_cannot_place_is_owed_and_not_signed_as_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ruled sample that left the census is not thereby written.

    The dynamic task finished, and the creator's first attempt was killed and replaced. The log of that first attempt then stops reading. It is what tied the dynamic task's log to the run, so the dynamic log is no longer read for samples, and the `exclude` recorded for five of them has not been written. The signature must wait, and say why. Once the file is out of the directory the dynamic log is known to be no part of the run, and the exclusion is no longer a caveat on its results.
    """
    create_workspace(tmp_path, git=False)
    workspace, _ = prepared(tmp_path, [CREATOR])
    first = write_log(
        workspace.logs, CREATOR, status="started", run_id="run-1", created=EARLY
    )
    write_log(
        workspace.logs,
        FED,
        run_id="run-1",
        created=EARLY,
        samples=[failed(n) for n in range(1, 6)]
        + [SynthSample(n, score=1.0) for n in range(6, 9)],
    )
    write_log(workspace.logs, CREATOR, run_id="run-2", created=LATER)
    monkeypatch.chdir(workspace.root)
    ruling = run(
        "rule",
        ERROR_CLASS,
        "--disposition",
        "exclude",
        "--by",
        "kaia",
        "--reason",
        "rollouts that hit the bug",
    )
    assert ruling.exit_code == 0, ruling.output
    first.write_bytes(b"not a log")
    turn(workspace)
    acknowledged = run(
        "ack",
        f"unreadable:{first.name}",
        "--by",
        "operator",
        "--reason",
        "the upload was cut short",
    )
    assert acknowledged.exit_code == 0, acknowledged.output

    refused = sign(workspace)

    assert kinds(refused) == [UNWRITTEN]
    (blocker,) = refused.blockers
    assert blocker.summary.startswith(
        "5 ruled samples are not yet written into the logs: 5 in a log that is "
        "not known to belong to the run"
    )
    assert "move it out of the log directory" in blocker.remedy
    assert [(caveat.decision, caveat.written) for caveat in refused.turn.caveats] == [
        ("exclude", False),
        ("acknowledged", None),
    ]
    assert "not yet written into the log" in workspace.anomalies.read_text()
    assert not list(workspace.marks_runs.glob("*"))

    first.unlink()
    signed = sign(workspace)

    assert signed.blockers == []
    assert signed.signature is not None
    # the acknowledgment stays a caveat; the exclusion is about no sample in
    # the results any more
    assert [caveat.decision for caveat in signed.turn.caveats] == ["acknowledged"]


def partly_handed_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, limit: bool
) -> tuple[Workspace, str, TendResult]:
    """An `exclude` that could be written for one sample and not for two others, after the tend that found that out.

    Two creators each added a dynamic task, and the same failure was excluded in both. One creator's worker was then killed, so its dynamic task's log never finished and the two samples in it went back for a fresh decision.

    Returns:
        The workspace, the class the samples were ruled under, and the tend's result.
    """
    done = SynthTask("survey", samples=2)
    kept = SynthTask("rollouts", args={"of": "survey"}, samples=2, fed=True)
    lost = SynthTask("rollouts", args={"of": "search"}, samples=3, fed=True)
    create_workspace(tmp_path, git=False)
    workspace, _ = prepared(tmp_path, [CREATOR, done])
    write_log(workspace.logs, CREATOR, status="started", run_id="run-1", created=EARLY)
    write_log(
        workspace.logs,
        lost,
        status="started",
        run_id="run-1",
        created=EARLY,
        samples=[
            failed(1, limit=limit),
            failed(2, limit=limit),
            SynthSample(3, score=1.0),
        ],
    )
    write_log(workspace.logs, done, run_id="run-9", created=EARLY)
    write_log(
        workspace.logs,
        kept,
        run_id="run-9",
        created=EARLY,
        samples=[failed(1, limit=limit), SynthSample(2, score=1.0)],
    )
    key = excluded_while_alive(workspace, [CREATOR, done], lost, errored=2)
    # the worker was killed; the creator was resumed in a second `eval()` call
    # and finished
    write_log(workspace.logs, CREATOR, run_id="run-2", created=LATER)
    monkeypatch.chdir(workspace.root)
    return workspace, key, turn(workspace)


@pytest.mark.parametrize("limit", [False, True])
def test_the_report_counts_the_samples_an_exclusion_still_covers(
    limit: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The effect was recorded as three samples when the ruling was made. Two went back, so the entry a signature refers to says one, in the one task that still holds it, on the scope line and the effect line alike."""
    workspace, _, result = partly_handed_back(tmp_path, monkeypatch, limit=limit)

    (caveat,) = result.caveats
    assert (caveat.decision, caveat.scope, caveat.effect) == (
        "exclude",
        "1 sample in `rollouts`",
        "1 sample excluded from scoring",
    )
    report = workspace.anomalies.read_text()
    assert "1 sample excluded from scoring" in report
    assert "3 samples excluded from scoring" not in report


def test_the_history_says_which_samples_went_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The history's ruled line says three samples were excluded. The line after it has to say two of them were not, on the turn that handed them back."""
    _, key, result = partly_handed_back(tmp_path, monkeypatch, limit=False)

    history = collect_markdown(result).partition("## what happened")[2]
    assert "handed back for a fresh decision on ValueError errors: 2 samples" in history
    assert f"`{key}`" in history


@pytest.mark.parametrize("limit", [False, True])
def test_the_window_the_samples_went_back_into_raises_an_item(
    limit: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Somebody already decided about these samples and the decision was not carried out, so the window asks again, for an operator limit as for an error. An operator limit nobody has ruled on waits for the signoff conversation and raises nothing."""
    _, key, result = partly_handed_back(tmp_path, monkeypatch, limit=limit)

    (window,) = [window for window in result.anomalies.open if window.class_key == key]
    assert window.evidence.count == 2
    (item,) = [
        item for item in result.items if item.kind == ANOMALY and item.subject == key
    ]
    assert "the ruling was not carried out for them" in item.summary
