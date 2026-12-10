"""What a signature may say about an `exclude`: only what the journal records as written.

End to end over a run with dynamic tasks, whose logs are the ones a mark can fail to reach: a worker that dies leaves a dynamic task's log unfinished for good, and a file that will not read can leave a dynamic task's log unplaced. In each case the run must not be signed with an exclusion nobody wrote, and the report must count the samples the decision still covers.
"""

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from inspect_ai.log import read_eval_log
from inspect_steward._evalset.instances import ClassedCache
from inspect_steward._evalset.manifest import read_manifest, write_manifest
from inspect_steward._evalset.observe import observe_logs, observe_tasks
from inspect_steward._scan import sync_scan
from inspect_steward._schedule.reconcile import InFlight, RunningWorker
from inspect_steward._signoff import OPEN_WINDOW, UNDECIDED, UNWRITTEN
from inspect_steward._tend import collect_markdown, status
from inspect_steward._tend.detect import detect
from inspect_steward._tend.items import ANOMALY, Item, Owner
from inspect_steward._tend.turn import TendResult
from inspect_steward._worker.live import LiveFleet, LiveSamples, LiveTask
from inspect_steward._workspace import (
    INSTANCE,
    OPENED,
    RULING,
    Workspace,
    append_event,
    create_workspace,
    read_journal,
    read_signoff,
)

from .._logs import SynthSample, SynthTask, synth_manifest, write_log
from ..anomaly.test_scan_items import SCAN_ID, record
from ..anomaly.test_scan_items import rule as rule_scan
from ..marks._runner import apply_marks
from ..schedule.test_tend import prepared, turn
from .test_signoff import kinds, run, scanning, sign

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
        The class the failed samples were ruled under.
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
    (batch,) = [batch for batch in alive.batches if batch.kind in ("error", "limit")]
    count = len(batch.instances)
    recorded: list[tuple[str, dict[str, Any]]] = [
        (OPENED, {"kind": batch.kind, "substrate": False, "dynamic": batch.dynamic}),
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
    """Somebody already decided about these samples and the decision was not carried out, so the window asks again, for an operator limit as for an error. An operator limit nobody has ruled on waits for the signoff conversation and raises nothing. The hand-back is part of the item's id, so the item is raised anew when the samples join a window that was already open."""
    _, key, result = partly_handed_back(tmp_path, monkeypatch, limit=limit)

    (window,) = [window for window in result.anomalies.open if window.class_key == key]
    assert window.evidence.count == 2
    (item,) = [
        item for item in result.items if item.kind == ANOMALY and item.subject == key
    ]
    assert "the ruling was not carried out for them" in item.summary
    assert item.id.rpartition(":")[2].startswith("back")


# --- a ruled sample is placed by where its log is --------------------------

PROBE = SynthTask("probe", samples=4)
OTHER = SynthTask("other", samples=2)
PROBE_CLASS = "error:ValueError@evals/rollouts.py:solve"


def ruled_in_a_first_attempt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    disposition: str,
    *,
    broken: bool,
    written: bool = False,
) -> tuple[Workspace, Path]:
    """A run with a ruling on the one errored sample of `PROBE`'s first attempt.

    Args:
        tmp_path: Where the workspace goes.
        monkeypatch: Moves the process into the workspace, where the commands find it.
        disposition: What the operator ruled.
        broken: Whether a file that is not a log is in the log directory, acknowledged.
        written: Whether the tends that write an `exclude` into the log have run.

    Returns:
        The workspace and the first attempt's log.
    """
    create_workspace(tmp_path, git=False)
    workspace, _ = prepared(tmp_path, [PROBE, OTHER])
    write_log(workspace.logs, OTHER, created=EARLY)
    first = write_log(
        workspace.logs,
        PROBE,
        run_id="run-1",
        created=EARLY,
        samples=[failed(1)] + [SynthSample(n, score=1.0) for n in range(2, 5)],
        scores={"exact": {"accuracy": 1.0}},
    )
    if broken:
        (workspace.logs / "broken.eval").write_bytes(b"not a log")
    monkeypatch.chdir(workspace.root)
    turn(workspace)
    if broken:
        acknowledged = run(
            "ack", "unreadable:broken.eval", "--by", "operator", "--reason", "stray"
        )
        assert acknowledged.exit_code == 0, acknowledged.output
    ruling = run(
        "rule",
        PROBE_CLASS,
        "--disposition",
        disposition,
        "--by",
        "kaia",
        "--reason",
        "the sample hit the bug",
    )
    assert ruling.exit_code == 0, ruling.output
    if written:
        turn(workspace)
        apply_marks(workspace)
        (counts,) = turn(workspace).dispositions.marks
        assert counts.written == 1
    return workspace, first


def retried(workspace: Workspace) -> None:
    """A second attempt of `PROBE` lands, in which every sample finished."""
    write_log(
        workspace.logs,
        PROBE,
        run_id="run-2",
        created=LATER,
        samples=[SynthSample(1, score=1.0, attempt=2)]
        + [SynthSample(n, score=1.0) for n in range(2, 5)],
    )


def dropped(workspace: Workspace) -> None:
    """`PROBE` leaves the definition, and a tend archives its log."""
    manifest = read_manifest(workspace.manifest)
    write_manifest(
        manifest.model_copy(
            update={
                "tasks": [
                    task
                    for task in manifest.tasks
                    if task.identifier != PROBE.identifier
                ]
            }
        ),
        workspace.manifest,
    )
    turn(workspace)


@pytest.mark.parametrize("broken", [False, True])
@pytest.mark.parametrize("leaves", [retried, dropped])
@pytest.mark.parametrize("written", [False, True])
def test_a_sample_whose_log_was_archived_is_out_of_the_results_and_owes_nothing(
    written: bool,
    leaves: Callable[[Workspace], None],
    broken: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An `exclude` covers a sample in a log that then leaves the results: a retry replaces the attempt and signoff archives it, or its task is dropped from the definition and a tend archives it. The sample is out of the results once its log is, wherever the log is kept, so the run signs, stays signed, and reports no exclusion. A file in the log directory that cannot be read, which an operator acknowledged, changes none of that: the archived log is not that file."""
    workspace, first = ruled_in_a_first_attempt(
        tmp_path, monkeypatch, "exclude", broken=broken, written=written
    )
    leaves(workspace)
    acknowledged = ["acknowledged"] * broken

    signed = sign(workspace)

    assert kinds(signed) == []
    assert signed.signature is not None
    assert not (workspace.logs / first.name).exists()
    assert (workspace.logs_archive / first.name).exists()
    assert [caveat.decision for caveat in signed.turn.caveats] == acknowledged

    again = sign(workspace, again=True)

    assert kinds(again) == []
    assert read_signoff(read_journal(workspace.journal).events) is not None
    assert [caveat.decision for caveat in again.turn.caveats] == acknowledged
    assert all(
        counts.owed == 0 and counts.written == 0
        for counts in again.turn.dispositions.marks
    )
    assert "excluded from scoring" not in workspace.anomalies.read_text()


def test_a_ruled_sample_in_a_log_that_stopped_reading_is_still_owed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The log that holds a ruled sample stops reading before the mark is written. The sample is then in no log that could be read, and the file that cannot be read may be its log, so the mark stays owed. Acknowledging the file does not change that."""
    workspace, first = ruled_in_a_first_attempt(
        tmp_path, monkeypatch, "exclude", broken=False
    )
    first.write_bytes(b"not a log")
    turn(workspace)
    acknowledged = run(
        "ack", f"unreadable:{first.name}", "--by", "operator", "--reason", "cut short"
    )
    assert acknowledged.exit_code == 0, acknowledged.output

    refused = sign(workspace)

    assert refused.signature is None
    (blocker,) = [blocker for blocker in refused.blockers if blocker.kind == UNWRITTEN]
    assert blocker.summary == (
        "1 ruled sample is not yet written into the logs: 1 in no log that could "
        f"be read, while {first.name} cannot be read"
    )
    assert "repair that log or move it out of the log directory" in blocker.remedy


def test_a_decision_is_not_reported_again_once_its_samples_are_archived(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decision that writes nothing into a log is reported while a sample it covers is in the results, like one that does. Once a retry replaced the attempt, its entry is dropped, and it stays dropped after signoff moved the replaced attempt to the archive."""
    workspace, _ = ruled_in_a_first_attempt(
        tmp_path, monkeypatch, "score", broken=False
    )
    reported = [caveat.decision for caveat in turn(workspace).caveats]
    retried(workspace)

    signed = sign(workspace)
    again = sign(workspace, again=True)

    assert reported == ["score"]
    assert signed.signature is not None and again.signature is not None
    assert signed.turn.caveats == [] and again.turn.caveats == []
    assert "No caveats" in workspace.anomalies.read_text()


def test_a_written_scan_exclusion_is_reported_after_its_scanned_attempt_is_archived(
    tmp_path: Path,
) -> None:
    """A retry reused the flagged sample, so the sample is in the task's current log under its own uuid while its scan row names the first attempt. The exclusion is written into the current log. Signoff then archives the first attempt, and the row names a log that is no longer in the directory. The excluded sample is still in the results, so the exclusion stays counted and reported."""
    workspace = scanning(tmp_path)
    samples = [SynthSample(f"s{n}", score=1.0) for n in range(1, 5)]
    scores = {"exact": {"accuracy": 1.0}}
    first = write_log(
        workspace.logs, PROBE, created=EARLY, samples=samples, scores=scores
    )
    for sample in samples:
        record(
            workspace,
            str(first),
            uuid=sample.uuid,
            sample_id=str(sample.id),
            value=sample.id == "s1",
            label="reward_hacking" if sample.id == "s1" else None,
        )
    current = write_log(
        workspace.logs, PROBE, created=LATER, samples=samples, scores=scores
    )
    sync_scan(log_dir=str(workspace.logs), scan_id=SCAN_ID)
    turn(workspace)
    rule_scan(workspace, "exclude", effect="1 sample is out of the scores")
    turn(workspace)
    apply_marks(workspace)

    signed = sign(workspace)
    again = sign(workspace, again=True)

    assert signed.signature is not None and again.signature is not None
    assert not first.exists() and (workspace.logs_archive / first.name).exists()
    excluded = {
        str(sample.id)
        for sample in read_eval_log(str(current)).samples or []
        if (sample.scores or {})["exact"].reason == "excluded"
    }
    assert excluded == {"s1"}
    for result in (signed.turn, again.turn):
        (counts,) = result.dispositions.marks
        assert (counts.written, counts.owed, counts.gone) == (1, 0, 0)
        assert result.dispositions.marked("excluded", [PROBE.identifier]) == 1
        assert [
            (caveat.decision, caveat.members, caveat.written)
            for caveat in result.caveats
        ] == [("exclude", ("s1:1",), True)]


# --- a task settled as it stands -------------------------------------------


def test_an_exclude_in_the_log_of_a_task_accepted_as_it_stands_is_handed_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An `exclude` was ruled on two errored samples of a task while its worker ran. The worker then died and the operator accepted the task as it stands, so Steward does not start it again and its unfinished log stays its result. Nothing is ever written into that log, so the two samples go back for a fresh decision, a new `exclude` is refused, and a `score` settles them and lets the run sign."""
    create_workspace(tmp_path, git=False)
    workspace, _ = prepared(tmp_path, [PROBE, OTHER])
    write_log(workspace.logs, OTHER, created=EARLY)
    write_log(
        workspace.logs,
        PROBE,
        status="started",
        run_id="run-1",
        created=EARLY,
        samples=[failed(1), failed(2)] + [SynthSample(n, score=1.0) for n in (3, 4)],
    )
    key = excluded_while_alive(workspace, [PROBE, OTHER], PROBE, errored=2)
    monkeypatch.chdir(workspace.root)
    accepted = run(
        "rule",
        "task:vanished",
        "--disposition",
        "accept",
        "--by",
        "kaia",
        "--reason",
        "the host is gone, the results stand without the rest",
        "--effect",
        "probe is reported over the samples that finished",
    )
    assert accepted.exit_code == 0, accepted.output

    refused = sign(workspace)

    assert refused.signature is None
    assert kinds(refused) == [OPEN_WINDOW]
    assert refused.turn.spawned == []
    (window,) = refused.turn.anomalies.open
    assert (window.class_key, window.evidence.count) == (key, 2)
    (item,) = [
        item
        for item in refused.turn.items
        if item.kind == ANOMALY and item.subject == key
    ]
    assert "the ruling was not carried out for them" in item.summary

    def rule(disposition: str) -> Any:
        return run(
            "rule", key, "--disposition", disposition, "--by", "kaia", "--reason", "x"
        )

    excluded = rule("exclude")
    assert excluded.exit_code != 0
    assert "a log that never finished (probe)" in excluded.output
    scored = rule("score")
    assert scored.exit_code == 0, scored.output

    signed = sign(workspace)

    assert kinds(signed) == []
    assert signed.signature is not None
    assert sorted(caveat.decision for caveat in signed.turn.caveats) == [
        "accept",
        "score",
    ]


@pytest.mark.parametrize("proposed", [False, True])
def test_samples_handed_back_into_an_open_window_raise_its_item_again(
    proposed: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The class already has an open window when the samples of an earlier `exclude` are handed back, so they join it. The item for that window was raised before; it is raised again, under a new id, saying the ruling was not carried out. Where the window is under a proposal, the proposal's item is the one.

    It is raised again once. The id is the same in the `status` that previews the hand-back, on the tend that records it and on every tend after, so the hand-back is news on one tend only.
    """
    create_workspace(tmp_path, git=False)
    workspace, _ = prepared(tmp_path, [PROBE, OTHER])
    write_log(
        workspace.logs,
        PROBE,
        status="started",
        run_id="run-1",
        created=EARLY,
        samples=[failed(1), failed(2)] + [SynthSample(n, score=1.0) for n in (3, 4)],
    )
    key = excluded_while_alive(workspace, [PROBE, OTHER], PROBE, errored=2)
    # the same failure then turned up in a task that finished, which opened
    # the class's next window
    write_log(
        workspace.logs,
        OTHER,
        created=LATER,
        samples=[failed(1), SynthSample(2, score=1.0)],
    )
    monkeypatch.chdir(workspace.root)
    if proposed:
        proposal = run(
            "propose", key, "--action", "score", "--reason", "the score stands"
        )
        assert proposal.exit_code == 0, proposal.output

    def question(result: TendResult) -> Item:
        (item,) = [
            item
            for item in result.items
            if item.kind == ANOMALY and item.subject != "task:vanished"
        ]
        return item

    before = question(status(workspace))
    accepted = run(
        "rule",
        "task:vanished",
        "--disposition",
        "accept",
        "--by",
        "kaia",
        "--reason",
        "the host is gone, the results stand without the rest",
        "--effect",
        "probe is reported over the samples that finished",
    )
    assert accepted.exit_code == 0, accepted.output

    previewed = question(status(workspace))
    result = turn(workspace)
    following = turn(workspace)

    after = question(result)
    (window,) = result.anomalies.open
    assert (window.class_key, window.evidence.count) == (key, 3)
    assert (before.owner, after.owner) == (
        (Owner.OPERATOR, Owner.OPERATOR) if proposed else (Owner.AGENT, Owner.AGENT)
    )
    assert "not carried out" not in before.summary
    assert "the ruling was not carried out for them" in after.summary
    assert after.id != before.id
    assert (previewed.id, question(following).id) == (after.id, after.id)
    assert question(status(workspace)).id == after.id
    assert after.id in result.appeared and after.id not in following.appeared
    assert after.id == f"{before.id}:back1"
