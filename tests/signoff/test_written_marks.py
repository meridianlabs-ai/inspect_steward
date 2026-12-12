"""What a signature may say about an `exclude`: only what the journal records as written.

End to end over a run with dynamic tasks, whose logs are the ones a mark can fail to reach: a worker that dies leaves a dynamic task's log unfinished for good, and a file that will not read can leave a dynamic task's log unplaced. In each case the run must not be signed with an exclusion nobody wrote, and the report must count the samples the decision still covers.
"""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from inspect_steward._evalset.instances import ClassedCache, InstanceBatch
from inspect_steward._evalset.observe import observe_logs, observe_tasks
from inspect_steward._schedule.reconcile import InFlight, RunningWorker
from inspect_steward._signoff import OPEN_WINDOW, UNDECIDED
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
)

from .._logs import SynthSample, SynthTask, synth_manifest, write_log
from ..anomaly.test_verbs import rulings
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


def raised_while_alive(
    workspace: Workspace, tasks: list[SynthTask], writing: SynthTask, errored: int
) -> InstanceBatch:
    """Journal what the tends recorded while a worker was alive and reporting errors in `writing`'s log: the class of the failed samples, opened and holding them.

    Returns:
        The failed samples, as the tends classed them.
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
    recorded: list[tuple[str, dict[str, Any]]] = [
        (OPENED, {"kind": batch.kind, "substrate": False, "dynamic": batch.dynamic}),
        (
            INSTANCE,
            {
                "count": len(batch.instances),
                "refs": [instance.ref for instance in batch.instances],
                "tasks": sorted({instance.task for instance in batch.instances}),
            },
        ),
    ]
    for event, fields in recorded:
        payload: dict[str, Any] = {"class": batch.class_key, **fields}
        append_event(workspace.journal, event, **payload)
    return batch


def excluded_while_alive(
    workspace: Workspace, tasks: list[SynthTask], writing: SynthTask, errored: int
) -> str:
    """Journal what the tends recorded while a worker was alive and reporting errors in `writing`'s log, and the operator's `exclude` of them.

    Returns:
        The class the failed samples were ruled under.
    """
    batch = raised_while_alive(workspace, tasks, writing, errored)
    ruling: dict[str, Any] = {
        "class": batch.class_key,
        "disposition": "exclude",
        "reason": "rollouts that hit the bug",
        "by": "kaia",
        "effect": f"{len(batch.instances)} samples excluded from scoring",
    }
    append_event(workspace.journal, RULING, **ruling)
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


ACCEPT = (
    "task:vanished",
    "--disposition",
    "accept",
    "--effect",
    "probe is reported over the samples that finished",
)


@dataclass(frozen=True)
class Spanning:
    """A run with one class of failure in a log that will never finish and in one that did."""

    workspace: Workspace
    key: str
    """The class of the failure."""
    stuck: frozenset[str]
    """The refs of its two samples in the unfinished log."""
    finished: Path
    """The finished log, which holds its third sample."""


def spanning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Spanning:
    """A run where one failure hit two samples of `probe`, whose worker then died leaving its log unfinished, and one sample of `other`, which finished. The tends recorded all three while the worker was alive."""
    create_workspace(tmp_path, git=False)
    workspace, _ = prepared(tmp_path, [PROBE, OTHER])
    finished = write_log(
        workspace.logs,
        OTHER,
        created=EARLY,
        completed=1,
        samples=[failed(1), SynthSample(2, score=1.0)],
    )
    write_log(
        workspace.logs,
        PROBE,
        status="started",
        run_id="run-1",
        created=EARLY,
        samples=[failed(1), failed(2)] + [SynthSample(n, score=1.0) for n in (3, 4)],
    )
    batch = raised_while_alive(workspace, [PROBE, OTHER], PROBE, errored=2)
    assert len(batch.instances) == 3
    monkeypatch.chdir(workspace.root)
    return Spanning(
        workspace=workspace,
        key=batch.class_key,
        stuck=frozenset(
            instance.ref
            for instance in batch.instances
            if instance.task == PROBE.identifier
        ),
        finished=finished,
    )


def decide(*finding: str) -> Any:
    return run(*("rule", *finding, "--by", "kaia", "--reason", "decided"))


def settle_as_it_stands() -> None:
    """Accept `probe` as its dead worker left it, so its unfinished log stays its result and nothing is ever written into it."""
    accepted = decide(*ACCEPT)
    assert accepted.exit_code == 0, accepted.output


PROPOSED = f"{ANOMALY}:prop:"
"""How the id of a proposal's item starts."""

NOT_COVERED = (
    "2 samples are in a log that never finished (probe), which nothing can be "
    "written into. The next tend hands them back as an open finding of their "
    "own, where score and dismiss are the answers that fit"
)


@pytest.mark.parametrize(
    ("mark", "effect"),
    [
        ("exclude", "1 sample excluded from scoring"),
        ("zero", "1 sample scored zero"),
    ],
)
@pytest.mark.parametrize("output_json", [False, True], ids=["text", "json"])
def test_a_mark_says_which_of_its_samples_it_cannot_be_written_for(
    output_json: bool,
    mark: str,
    effect: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mark on a class with samples in a log that will never finish and in one that did is recorded, counts the one sample it can be written for, and says that the other two are not covered and what happens to them. The preview that follows shows them as an open finding again."""
    run_ = spanning(tmp_path, monkeypatch)
    settle_as_it_stands()

    ruled = decide(
        run_.key, "--disposition", mark, *(["--json"] if output_json else [])
    )

    assert ruled.exit_code == 0, ruled.output
    if output_json:
        (entry,) = json.loads(ruled.output)["ruled"]
        assert (entry["disposition"], entry["effect"]) == (mark, effect)
        assert entry["not_covered"] == {
            "count": 2,
            "tasks": ["probe"],
            "note": NOT_COVERED,
        }
    else:
        said = " ".join(ruled.output.split())
        assert f"effect: {effect} not covered: {NOT_COVERED}" in said
    previewed = status(run_.workspace)
    (window,) = previewed.anomalies.open
    assert (window.class_key, window.refs) == (run_.key, run_.stuck)
    (item,) = [item for item in previewed.items if item.subject == run_.key]
    assert "the ruling was not carried out for them" in item.summary


def test_a_ruling_that_covers_every_sample_prints_nothing_about_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record of a ruling that can be carried out in full has no `not_covered` field: here the same class before the dead task was accepted as it stands, while its log is still one a new attempt would replace."""
    run_ = spanning(tmp_path, monkeypatch)

    ruled = decide(run_.key, "--disposition", "exclude", "--json")

    assert ruled.exit_code == 0, ruled.output
    (entry,) = json.loads(ruled.output)["ruled"]
    assert sorted(entry) == [
        "by",
        "class",
        "disposition",
        "effect",
        "proposal",
        "reason",
    ]


@pytest.mark.parametrize(
    ("settled", "clause"),
    [
        pytest.param(
            "before the proposal",
            "; 2 of them are in a log that never finished (probe), which nothing "
            "can be written into, so this cannot be done for them and they need "
            "another answer",
            id="settled before the proposal",
        ),
        pytest.param("never", "", id="the log may still be replaced"),
    ],
)
def test_a_proposed_exclude_says_which_samples_it_cannot_be_done_for(
    settled: str, clause: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A proposal is a question put to the operator, so the sentence it carries says when a yes would drop only some of the samples. The agent's echo, the operator's item and the tend's page say it in the same words, and the answer as proposed is recorded for the sample it can be written for."""
    run_ = spanning(tmp_path, monkeypatch)
    if settled == "before the proposal":
        settle_as_it_stands()

    proposed = run("propose", run_.key, "--action", "exclude", "--reason", "one bug")

    assert proposed.exit_code == 0, proposed.output
    sentence = (
        "3 samples in other, probe (ValueError): the agent proposes to drop them "
        f"from scoring — one bug{clause}"
    )
    assert f"for the operator: {sentence}" in " ".join(proposed.output.split())
    previewed = status(run_.workspace)
    (item,) = [item for item in previewed.items if item.id.startswith(PROPOSED)]
    assert sentence in item.summary
    assert sentence in collect_markdown(previewed)
    answered = decide(run_.key)
    assert answered.exit_code == 0, answered.output
    assert ("not covered: 2 samples" in answered.output) == bool(clause)


def test_a_proposed_exclude_made_before_the_log_was_left_says_so_afterwards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sentence is composed each time it is shown, so a proposal made while the log could still be replaced tells the operator what changed once the task is accepted as it stands."""
    run_ = spanning(tmp_path, monkeypatch)
    proposed = run("propose", run_.key, "--action", "exclude", "--reason", "one bug")
    assert proposed.exit_code == 0, proposed.output
    settle_as_it_stands()

    previewed = status(run_.workspace)

    (item,) = [item for item in previewed.items if item.id.startswith(PROPOSED)]
    assert "; 2 of them are in a log that never finished (probe)" in item.summary


def test_a_standing_exclude_is_granted_once_and_not_for_what_is_handed_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pre-authorized `exclude` is recorded for the class while it can be written for one of its samples. The two it cannot be written for are handed back, and the pattern matches their window too: it is declined there, at every tend, so the hand-back is not ruled and handed back again."""
    run_ = spanning(tmp_path, monkeypatch)
    workspace = run_.workspace
    settle_as_it_stands()
    grant = {"error:*": "exclude"}

    results = [turn(workspace, preauthorized=grant) for _ in range(3)]

    assert [
        (entry["by"], entry["disposition"], entry["effect"])
        for entry in rulings(workspace)
        if entry["class"] == run_.key
    ] == [("policy", "exclude", "1 sample excluded from scoring")]
    for result in results[1:]:
        (window,) = result.anomalies.open
        assert (window.class_key, window.state.value, window.refs) == (
            run_.key,
            "open",
            run_.stuck,
        )
    declined = [
        line
        for line in workspace.log.read_text().splitlines()
        if "grants exclude" in line
    ]
    assert len(declined) == 2
    assert all("probe" in line for line in declined)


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
