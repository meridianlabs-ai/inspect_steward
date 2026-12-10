"""Applying rerun rulings: warm requeues, landed invalidations, and standing grants.

Two layers, split by what can be manufactured. The landed half runs through real turns against real logs — the invalidation is written, read back, and its provenance checked in the file, because the file is the effect. The warm half cannot be (no eval is reliably mid-run on demand), so it drives `apply_rulings` directly with a recorded `requeue_sample` — which is also where the memory claims live: a partial application journals exactly what landed and retries exactly the remainder, and nothing ever stores "fully applied".
"""

import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest
from inspect_ai.log import read_eval_log
from inspect_steward._anomaly.applied import (
    RULING_APPLIED,
    Application,
    Applied,
    read_applied,
)
from inspect_steward._anomaly.fold import UnwritableLog
from inspect_steward._anomaly.model import (
    Anomalies,
    Anomaly,
    AnomalyState,
    Disposition,
    Evidence,
    Ruling,
)
from inspect_steward._evalset.classify import (
    OPERATOR_LIMIT,
    dynamic_class,
    kind_of,
)
from inspect_steward._evalset.instances import Instance, InstanceBatch
from inspect_steward._evalset.manifest import ManifestTask
from inspect_steward._evalset.observe import (
    LogAttempt,
    ObservedTasks,
    TaskObservation,
    TaskState,
    UnreadableLog,
)
from inspect_steward._marks import MarkRun
from inspect_steward._schedule import InFlight
from inspect_steward._tend import collect_markdown, status
from inspect_steward._tend.placement import Seen, Sight
from inspect_steward._tend.rulings import (
    MarkCounts,
    _diagnostic_output,
    apply_rulings,
    dispositions,
    policy_rulings,
    rerun_ruled,
)
from inspect_steward._worker import LiveFleet, LiveTask, RequeueView, Unavailable
from inspect_steward._workspace import (
    ACTION,
    PAUSED,
    RULING,
    Workspace,
    append_event,
    read_journal,
)

from .._logs import SynthSample, SynthTask, synth_manifest, write_log
from ..schedule.test_reconcile import live
from ..schedule.test_tend import prepared, turn
from .test_items import TIMEOUT_TRACEBACK, erroring, ruling

CLASS = "error:openai.APITimeoutError@openai/_client.py:post"
IDENT = "task-one"
CREATED = "2026-08-30T10:00:00Z"
RULED_AT = "2026-08-31T00:00:00Z"


# --- the unit layer's fixtures --------------------------------------------


def window(
    *,
    state: AnomalyState = AnomalyState.RULED,
    disposition: Disposition = Disposition.RERUN,
    ts: str = RULED_AT,
    tasks: tuple[str, ...] = (IDENT,),
    kind: str = "error",
    substrate: bool = False,
    generation: int = 1,
    failed_resolutions: int = 0,
    refs: frozenset[str] = frozenset(),
    dynamic: bool = False,
) -> Anomaly:
    return Anomaly(
        class_key=CLASS,
        kind=kind,
        state=state,
        evidence=Evidence(count=1, tasks=tasks),
        substrate=substrate,
        dynamic=dynamic,
        generation=generation,
        failed_resolutions=failed_resolutions,
        refs=refs,
        ruling=Ruling(
            class_key=CLASS,
            disposition=disposition,
            reason="transient",
            by="kaia",
            ts=ts,
        )
        if state in (AnomalyState.RULED, AnomalyState.ACCEPTED)
        else None,
    )


def over(*instances: Instance, **kwargs: Any) -> Anomaly:
    """A window that absorbed exactly these instances, as the fold would build it."""
    return window(refs=frozenset(one.ref for one in instances), **kwargs)


def inst(sample_id: str, *, task: str = IDENT, epoch: int = 1) -> Instance:
    return Instance(
        class_key=CLASS,
        ref=f"e1:{sample_id}:{epoch}:u-{sample_id}",
        task=task,
        location="logs/a.eval",
        attempt_created=CREATED,
        eval_id="e1",
        sample_id=sample_id,
        epoch=epoch,
        uuid=f"u-{sample_id}",
    )


def census(*instances: Instance) -> list[InstanceBatch]:
    return [
        InstanceBatch(
            class_key=CLASS, kind="error", substrate=False, instances=instances
        )
    ]


@dataclass
class FakeActed:
    failures: list[str] = field(default_factory=list[str])
    journalled: bool = False


def workspace_at(root: Path) -> Workspace:
    workspace, _ = prepared(root, [])
    workspace.journal.parent.mkdir(parents=True, exist_ok=True)
    return workspace


def apply(
    workspace: Workspace,
    batches: list[InstanceBatch],
    *,
    anomalies: Anomalies | None = None,
    running: tuple[str, ...] = (IDENT,),
    fleet: LiveFleet | None = None,
    spawned: set[str] | None = None,
    observed: ObservedTasks | None = None,
) -> FakeActed:
    acted = FakeActed()
    if anomalies is None:
        # the window absorbed the census, as a real fold would have
        anomalies = Anomalies(
            open=(over(*(one for batch in batches for one in batch.instances)),)
        )
    apply_rulings(
        workspace,
        anomalies,
        batches,
        read_applied(read_journal(workspace.journal).events),
        InFlight(running=[live(identifier) for identifier in running]),
        fleet
        if fleet is not None
        else LiveFleet(tasks={IDENT: LiveTask(pid=1, identifier=IDENT, task_id="T1")}),
        observed if observed is not None else ObservedTasks(tasks=[]),
        spawned or set(),
        acted,
        sight=Sight(),
    )
    return acted


def applications(workspace: Workspace) -> list[dict[str, Any]]:
    return [
        event.payload
        for event in read_journal(workspace.journal).events
        if event.type == ACTION and event.payload.get("action") == RULING_APPLIED
    ]


def accepted() -> RequeueView:
    return RequeueView.model_validate(
        {"applied": True, "detail": {"changed": True, "status": "error"}}
    )


def already_coming() -> RequeueView:
    return RequeueView.model_validate(
        {"applied": False, "detail": {"changed": False, "status": "queued"}}
    )


# --- the warm path ---------------------------------------------------------


def test_a_partial_application_records_what_landed_and_retries_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 409 defers with no record, so a stored "fully applied" can never lie.

    The first turn lands one of two targets; the journal must say exactly that,
    and the second turn must requeue exactly the other one.
    """
    workspace = workspace_at(tmp_path)
    calls: list[tuple[str, str, int]] = []
    outcomes = [accepted(), Unavailable("http_error", "409: finishing")]

    def requeue(task_id: str, sample_id: str, epoch: int) -> RequeueView | Unavailable:
        calls.append((task_id, sample_id, epoch))
        return outcomes[len(calls) - 1]

    monkeypatch.setattr("inspect_steward._tend.rulings.requeue_sample", requeue)
    apply(workspace, census(inst("s1"), inst("s2")))

    (first,) = applications(workspace)
    assert first["requeued"] == [{"task": IDENT, "id": "s1", "epoch": 1}]
    assert [entry["id"] for entry in first["deferred"]] == ["s2"]
    fold = read_applied(read_journal(workspace.journal).events)
    assert fold.warm_targets(CLASS, RULED_AT) == {(IDENT, "s1", 1)}

    outcomes.append(accepted())
    apply(workspace, census(inst("s1"), inst("s2")))

    # exactly the remainder: s1 is applied memory, never re-requeued
    assert calls[2:] == [("T1", "s2", 1)]
    fold = read_applied(read_journal(workspace.journal).events)
    assert fold.warm_targets(CLASS, RULED_AT) == {(IDENT, "s1", 1), (IDENT, "s2", 1)}


def test_a_requeue_already_coming_books_as_applied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # deferring the no-op would requeue the re-run's own later failure -- an
    # unruled re-run -- so `changed: false` is memory, not a deferral
    workspace = workspace_at(tmp_path)

    def requeue(task_id: str, sample_id: str, epoch: int) -> RequeueView | Unavailable:
        return already_coming()

    monkeypatch.setattr("inspect_steward._tend.rulings.requeue_sample", requeue)

    apply(workspace, census(inst("s1")))

    (event,) = applications(workspace)
    assert event["requeued"] == [{"task": IDENT, "id": "s1", "epoch": 1}]
    assert "deferred" not in event


def test_nothing_left_and_no_witness_is_convergence_worth_recording(
    tmp_path: Path,
) -> None:
    """An operator requeued by hand, or upstream retries absorbed the errors.

    Without this record the pass check could never credit the recovery and the
    window would stick RULED forever. And it is written once: the witness it
    creates suppresses a second one.
    """
    workspace = workspace_at(tmp_path)

    apply(workspace, census())
    apply(workspace, census())

    (event,) = applications(workspace)
    assert event["converged"] == [IDENT]
    fold = read_applied(read_journal(workspace.journal).events)
    assert fold.witness(CLASS, RULED_AT, IDENT) is not None


def manifest_row() -> ManifestTask:
    """The manifest's row for the task the fixtures here are about: a finished task is always one the manifest names."""
    (row,) = synth_manifest([SynthTask("one")]).tasks
    return row.model_copy(update={"identifier": IDENT})


def attempt(location: str = "logs/a.eval") -> LogAttempt:
    return LogAttempt(
        location=location,
        identifier=IDENT,
        created=CREATED,
        status="success",
        invalidated=False,
        error=None,
        total_samples=2,
        completed_samples=1,
        epochs=1,
        task="task-one",
        task_id="T1",
        eval_id="e1",
        mtime=None,
    )


def test_an_unreadable_census_never_writes_the_converged_witness(
    tmp_path: Path,
) -> None:
    """An empty remainder is only convergence when the census is authoritative.

    A missing batch can also mean the task's summaries would not read, and a converged record written over that blindness is a false witness: the pass check trusts it, resolves `reran_passed` with nothing re-run, and the absorbed refs never reopen once the log reads again. Blindness defers with no record — and the convergence lands the turn the read recovers.
    """
    workspace = workspace_at(tmp_path)
    observation = TaskObservation(
        identifier=IDENT,
        state=TaskState.COMPLETE,
        task=manifest_row(),
        current=attempt(),
    )
    blinded = ObservedTasks(
        tasks=[observation],
        unreadable=[
            UnreadableLog(location="logs/a.eval", reason="summaries truncated")
        ],
    )
    ruled = Anomalies(open=(over(inst("s1")),))

    apply(workspace, [], anomalies=ruled, running=(), observed=blinded)
    assert applications(workspace) == []

    apply(
        workspace,
        [],
        anomalies=ruled,
        running=(),
        observed=ObservedTasks(tasks=[observation]),
    )
    (event,) = applications(workspace)
    assert event["converged"] == [IDENT]


def test_an_unanswering_worker_defers_with_no_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the `_signals` skip triple: missing, unavailable, or no task id -- the
    # remainder is recomputed next turn, so a deferral must leave no memory
    workspace = workspace_at(tmp_path)

    def requeue(task_id: str, sample_id: str, epoch: int) -> RequeueView | Unavailable:
        pytest.fail("an unanswering worker must not be asked")

    monkeypatch.setattr("inspect_steward._tend.rulings.requeue_sample", requeue)
    silent = LiveFleet(tasks={IDENT: LiveTask(pid=1, identifier=IDENT, task_id="")})

    acted = apply(workspace, census(inst("s1")), fleet=silent)

    assert applications(workspace) == []
    assert acted.failures == []
    # deferred-only turns explain themselves in the operational log instead
    assert "deferred" in workspace.log.read_text(encoding="utf-8")


def test_a_task_a_worker_was_just_spawned_for_is_left_alone(
    tmp_path: Path,
) -> None:
    # the one race the executor could create: rewriting a log the spawn is
    # about to open for resume. Waiting a turn costs nothing
    workspace = workspace_at(tmp_path)

    apply(workspace, census(inst("s1")), running=(), spawned={IDENT})

    assert applications(workspace) == []


# --- the landed path, through real turns -----------------------------------


def invalidating_run(tmp_path: Path) -> Workspace:
    """An errored run, paused (so nothing respawns), with a rerun ruled."""
    workspace = erroring(tmp_path)
    turn(workspace)
    append_event(workspace.journal, PAUSED, by="test", reason="hold the respawn")
    ruling(workspace, "rerun")
    return workspace


def test_a_landed_log_is_reopened_with_the_ruling_s_provenance(
    tmp_path: Path,
) -> None:
    workspace = invalidating_run(tmp_path)

    turn(workspace)

    (event,) = applications(workspace)
    (entry,) = event["invalidated"]
    assert len(entry["uuids"]) == 2
    log = read_eval_log(entry["location"])
    assert log.invalidated is True
    marked = [
        sample for sample in (log.samples or []) if sample.invalidation is not None
    ]
    assert len(marked) == 2
    assert {sample.invalidation.author for sample in marked if sample.invalidation} == {
        "kaia"
    }
    assert {sample.invalidation.reason for sample in marked if sample.invalidation} == {
        "decided"
    }


READ_TIMEOUT_TRACEBACK = """Traceback (most recent call last):
  File "/venv/lib/python3.13/site-packages/httpx/_client.py", line 101, in send
    raise ReadTimeout("read timed out")
httpx.ReadTimeout: read timed out.
"""


def test_one_class_s_invalidation_is_never_another_s(tmp_path: Path) -> None:
    """The log's `invalidated` header says *some* sample was — never *these*.

    Two classes share a landed log; class A's ruling invalidates its samples
    and flips the header. Class B's later ruling must still write B's own
    invalidation — booking it off the header would record an application whose
    samples were never touched.
    """
    task = SynthTask("probe", samples=6)
    workspace, _ = prepared(tmp_path, [task])
    write_log(
        workspace.logs,
        task,
        completed=2,
        samples=[
            SynthSample(
                id="a1", error="APITimeoutError('a1')", traceback=TIMEOUT_TRACEBACK
            ),
            SynthSample(
                id="a2", error="APITimeoutError('a2')", traceback=TIMEOUT_TRACEBACK
            ),
            SynthSample(
                id="b1", error="ReadTimeout('b1')", traceback=READ_TIMEOUT_TRACEBACK
            ),
            SynthSample(
                id="b2", error="ReadTimeout('b2')", traceback=READ_TIMEOUT_TRACEBACK
            ),
        ],
    )
    opened = turn(workspace)
    keys = sorted(anomaly.class_key for anomaly in opened.anomalies.open)
    assert len(keys) == 2 and CLASS in keys, "the premise of this test"
    other = next(key for key in keys if key != CLASS)
    append_event(workspace.journal, PAUSED, by="test", reason="hold the respawn")

    ruling(workspace, "rerun")
    turn(workspace)
    first = applications(workspace)
    assert [event["class"] for event in first] == [CLASS]

    decision: dict[str, Any] = {
        "class": other,
        "disposition": "rerun",
        "reason": "also transient",
        "by": "rowan",
    }
    append_event(workspace.journal, RULING, **decision)
    turn(workspace)

    events = applications(workspace)
    assert [event["class"] for event in events] == [CLASS, other]
    (entry,) = events[1]["invalidated"]
    assert "note" not in entry
    log = read_eval_log(entry["location"])
    marked = {
        str(sample.id): sample.invalidation
        for sample in (log.samples or [])
        if sample.invalidation is not None
    }
    assert set(marked) == {"a1", "a2", "b1", "b2"}
    assert marked["b1"] is not None and marked["b1"].author == "rowan"


def test_a_second_turn_does_not_reapply(tmp_path: Path) -> None:
    # "fully applied" is derived -- the applicable census minus the fold is
    # empty -- so a repeat turn finds nothing to do and records nothing
    workspace = invalidating_run(tmp_path)
    turn(workspace)

    turn(workspace)

    assert len(applications(workspace)) == 1


def test_a_fresh_ruling_owes_and_receives_a_fresh_application(
    tmp_path: Path,
) -> None:
    workspace = invalidating_run(tmp_path)
    turn(workspace)
    first = [
        event.ts
        for event in read_journal(workspace.journal).events
        if event.type == RULING
    ][-1]

    time.sleep(0.01)
    ruling(workspace, "rerun", reason="try again")
    second = [
        event.ts
        for event in read_journal(workspace.journal).events
        if event.type == RULING
    ][-1]
    assert second != first, "the premise of this test"
    turn(workspace)

    # the new instant holds no records, so the ruling is applied afresh -- and
    # witnessed for the evidence task, which is what the pass check will read
    events = applications(workspace)
    assert len(events) == 2
    assert events[1]["for"] == second
    fold = read_applied(read_journal(workspace.journal).events)
    task = events[1].get("converged", [None])[0] or events[1]["invalidated"][0]["task"]
    assert fold.witness(CLASS, second, task) is not None


# --- standing grants -------------------------------------------------------


def absorbing(**kwargs: Any) -> Anomalies:
    fields: dict[str, Any] = {"state": AnomalyState.OPEN, **kwargs}
    return Anomalies(open=(window(**fields),))


def test_a_matching_pattern_becomes_an_ordinary_ruling_by_policy() -> None:
    pending, notes = policy_rulings(
        absorbing(), {"error:*Timeout*": "rerun"}, unwritable={}
    )

    (entry,) = pending
    assert entry.type == RULING
    assert entry.fields["class"] == CLASS
    assert entry.fields["disposition"] == "rerun"
    assert entry.fields["by"] == "policy"
    assert "error:*Timeout*" in entry.fields["reason"]
    assert notes == []


def test_the_first_pattern_wins_in_file_order() -> None:
    pending, _ = policy_rulings(
        absorbing(), {"error:*": "exclude", "error:*Timeout*": "rerun"}, unwritable={}
    )

    (entry,) = pending
    assert entry.fields["disposition"] == "exclude"
    # a marking disposition carries its composed effect, as `steward rule` would
    assert entry.fields["effect"]


def test_a_substrate_class_is_never_rerun_by_a_standing_grant() -> None:
    pending, notes = policy_rulings(
        absorbing(substrate=True), {"error:*": "rerun"}, unwritable={}
    )

    assert pending == []
    (note,) = notes
    assert "machinery" in note


@pytest.mark.parametrize(
    ("action", "dynamic", "granted"),
    [
        # Steward runs a re-run and a zero's scorer through a manifest task, so
        # neither can be carried out for a class of dynamic tasks' samples
        ("rerun", True, False),
        ("zero", True, False),
        ("exclude", True, True),
        # the same failure in manifest tasks is another class, and is re-run
        ("rerun", False, True),
    ],
)
def test_a_standing_grant_is_declined_where_steward_cannot_run_a_dynamic_task(
    action: str, dynamic: bool, granted: bool
) -> None:
    pending, notes = policy_rulings(
        absorbing(tasks=("rollouts",), dynamic=dynamic),
        {"error:*": action},
        unwritable={},
    )

    assert [entry.fields["disposition"] for entry in pending] == [action] * granted
    assert ["rollouts" in note for note in notes] == [True] * (not granted)


@pytest.mark.parametrize(
    ("pattern", "dynamic", "matched"),
    [
        # a pattern names a failure, and covers it in dynamic tasks too: the
        # class of their samples has the same key with one more segment
        (OPERATOR_LIMIT, True, True),
        (OPERATOR_LIMIT, False, True),
        # naming the dynamic tasks' key covers that class alone
        (dynamic_class(OPERATOR_LIMIT), True, True),
        (dynamic_class(OPERATOR_LIMIT), False, False),
        ("limit:*", True, True),
    ],
)
def test_a_pattern_covers_the_same_failure_in_dynamic_tasks(
    pattern: str, dynamic: bool, matched: bool
) -> None:
    key = dynamic_class(OPERATOR_LIMIT) if dynamic else OPERATOR_LIMIT
    one = replace(window(state=AnomalyState.OPEN, kind="limit"), class_key=key)
    anomalies = Anomalies(open=(replace(one, dynamic=dynamic),))

    pending, _ = policy_rulings(anomalies, {pattern: "score"}, unwritable={})

    assert [entry.fields["class"] for entry in pending] == [key] * matched


STUCK = "dead:s1:1:u-s1"
"""A sample in a log its worker left unfinished."""

FINISHED = "done:s2:1:u-s2"
"""A sample of the same class in a log that finished."""


@pytest.mark.parametrize(
    ("action", "refs", "granted", "effect"),
    [
        # every sample the mark would cover is in the unfinished log
        ("exclude", {STUCK}, False, ""),
        ("zero", {STUCK}, False, ""),
        # a ruling that writes nothing into a log is carried out wherever the
        # samples are
        ("score", {STUCK}, True, "1 sample scored as recorded"),
        # the mark is granted for the sample it can be written for, and its
        # effect counts that one
        ("exclude", {STUCK, FINISHED}, True, "1 sample excluded from scoring"),
        ("zero", {STUCK, FINISHED}, True, "1 sample scored zero"),
        # the class's sample in the unfinished log is one an earlier window
        # settled, and a ruling on the open window does not cover it
        ("exclude", {FINISHED}, True, "1 sample excluded from scoring"),
        ("zero", {FINISHED}, True, "1 sample scored zero"),
    ],
)
def test_a_standing_mark_is_granted_for_the_samples_it_can_be_written_for(
    action: str, refs: set[str], granted: bool, effect: str
) -> None:
    """Nothing can be written into a log its worker left unfinished. A mark is granted while it can be written for one sample of the open window, and the others are handed back. It is declined once it can be written for none: recorded, all of it would be handed back into a new window that the pattern matches again. What decides is the samples the open window holds, never the class having had one in such a log."""
    held = replace(
        window(state=AnomalyState.OPEN, refs=frozenset(refs)),
        evidence=Evidence(count=len(refs), tasks=(IDENT,)),
    )

    pending, notes = policy_rulings(
        Anomalies(open=(held,)),
        {"error:*": action},
        unwritable={"dead": UnwritableLog(task="rollouts", location="logs/dead.eval")},
    )

    assert [
        (entry.fields["disposition"], entry.fields["effect"]) for entry in pending
    ] == [(action, effect)] * granted
    assert ["rollouts" in note for note in notes] == [True] * (not granted)


def test_a_failed_rerun_precedent_stops_the_pattern() -> None:
    # after a `reran_failed` an operator must look, or policy re-runs every fresh
    # generation forever
    history = Anomalies(
        open=(window(state=AnomalyState.OPEN, generation=2),),
        settled=(
            window(state=AnomalyState.ACCEPTED, generation=1, failed_resolutions=1),
        ),
    )

    pending, notes = policy_rulings(history, {"error:*": "rerun"}, unwritable={})

    assert pending == []
    (note,) = notes
    assert "already failed" in note


def test_a_pending_authorized_rerun_makes_the_pattern_wait_silently() -> None:
    # a class-scoped ruling now would supersede the one in flight and
    # re-trigger application -- waiting costs a turn and no note, because
    # nothing was declined
    both = Anomalies(
        open=(
            window(state=AnomalyState.RULED, generation=1),
            window(state=AnomalyState.OPEN, generation=2),
        )
    )

    pending, notes = policy_rulings(both, {"error:*": "rerun"}, unwritable={})

    assert (pending, notes) == ([], [])


def test_a_grant_the_kind_cannot_honestly_carry_is_declined() -> None:
    pending, notes = policy_rulings(
        absorbing(kind="task"), {"error:*": "exclude"}, unwritable={}
    )

    assert pending == []
    (note,) = notes
    assert "cannot mark" in note


def test_a_standing_grant_lands_and_applies_in_the_same_turn(
    tmp_path: Path,
) -> None:
    workspace = erroring(tmp_path)
    turn(workspace)
    append_event(workspace.journal, PAUSED, by="test", reason="hold the respawn")

    result = turn(workspace, preauthorized={"error:*Timeout*": "rerun"})

    rulings = [
        event.payload
        for event in read_journal(workspace.journal).events
        if event.type == RULING
    ]
    (recorded,) = rulings
    assert recorded["by"] == "policy"
    assert len(applications(workspace)) == 1
    (ruled,) = result.anomalies.open
    assert ruled.state is AnomalyState.RULED

    # the application names the ruling the journal actually holds: the refold
    # comes from the file, so `for` matches the instant `append_event` stamped
    # -- a re-synthesized timestamp would miss, and the next turn would apply
    # the same ruling again
    journalled = [
        event.ts
        for event in read_journal(workspace.journal).events
        if event.type == RULING
    ]
    assert applications(workspace)[0]["for"] == journalled[0]
    turn(workspace)
    assert len(applications(workspace)) == 1


def test_status_previews_a_standing_grant_without_recording_it(
    tmp_path: Path,
) -> None:
    """The preview shows the decision the next tend will record — and journals nothing.

    Without the shared-path fold, `status` reported a class the file had already answered as an open question, and a reader acted on a state the very next tend would contradict.
    """
    workspace = erroring(tmp_path)

    result = status(workspace, preauthorized={"error:*Timeout*": "rerun"})

    (ruled,) = result.anomalies.open
    assert ruled.state is AnomalyState.RULED
    assert ruled.ruling is not None and ruled.ruling.by == "policy"
    rulings = [
        event
        for event in read_journal(workspace.journal).events
        if event.type == RULING
    ]
    assert rulings == []


def test_false_declines_the_files_standing_grants(tmp_path: Path) -> None:
    """`--preauthorized false` holds every grant the file would apply, for one turn.

    The second turn proves the grant was live all along: with nothing declining it, the same file records the ruling.
    """
    workspace = erroring(tmp_path)
    workspace.directives.write_text(
        "preauthorized:\n  'error:*Timeout*': rerun\n", encoding="utf-8"
    )
    workspace.journal.parent.mkdir(parents=True, exist_ok=True)
    append_event(workspace.journal, PAUSED, by="test", reason="hold the respawn")

    declined = turn(workspace, preauthorized=False)
    rulings = [
        event
        for event in read_journal(workspace.journal).events
        if event.type == RULING
    ]
    assert rulings == []
    (window,) = declined.anomalies.open
    assert window.state is not AnomalyState.RULED

    granted = turn(workspace)
    (recorded,) = [
        event
        for event in read_journal(workspace.journal).events
        if event.type == RULING
    ]
    assert recorded.payload["by"] == "policy"
    (ruled,) = granted.anomalies.open
    assert ruled.state is AnomalyState.RULED


def test_re_ruling_after_a_failed_rerun_reruns_the_failed_sample(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fresh ruling's population includes the recorded re-run failure.

    The re-run's failure superseded the record the first ruling covered, so it lives in `failed_refs` rather than `refs` — and a ruling made after it must act on it, or nothing re-runs and the window can pass with the sample still failed.
    """
    workspace = workspace_at(tmp_path)
    calls: list[tuple[str, str, int]] = []

    def requeue(task_id: str, sample_id: str, epoch: int) -> RequeueView | Unavailable:
        calls.append((task_id, sample_id, epoch))
        return accepted()

    monkeypatch.setattr("inspect_steward._tend.rulings.requeue_sample", requeue)

    failed_at = "2026-08-31T01:00:00Z"
    reruled_at = "2026-08-31T02:00:00Z"
    fresh = replace(inst("s1"), ref="e1:s1:1:u-fresh", uuid="u-fresh")
    reruled = replace(
        over(inst("s1"), ts=reruled_at),
        failed_refs={fresh.ref: failed_at},
    )

    apply(workspace, census(fresh), anomalies=Anomalies(open=(reruled,)))

    assert calls == [("T1", "s1", 1)]


def test_a_failure_the_ruling_never_saw_is_not_rerun_under_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ruled population is the window's refs, never an attempt instant.

    A fresh failure inside the same still-running attempt predates nothing:
    it opens the next generation, awaiting its own ruling — requeuing it
    under the old one would be a re-run nobody authorized.
    """
    workspace = workspace_at(tmp_path)
    calls: list[str] = []

    def requeue(task_id: str, sample_id: str, epoch: int) -> RequeueView | Unavailable:
        calls.append(sample_id)
        return accepted()

    monkeypatch.setattr("inspect_steward._tend.rulings.requeue_sample", requeue)
    # the window absorbed s1 and was ruled; s2 errored after the ruling, in
    # the same attempt, so the census holds both
    ruled = Anomalies(open=(over(inst("s1")),))

    apply(workspace, census(inst("s1"), inst("s2")), anomalies=ruled)

    assert calls == ["s1"]
    (event,) = applications(workspace)
    assert [entry["id"] for entry in event["requeued"]] == ["s1"]


def test_one_decision_over_two_generations_is_applied_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # a class-scoped ruling closes every non-terminal window of its class, so
    # two generations can stand RULED under one instant -- their refs merge
    # into one application, one journal event, no duplicate directives for
    # the task they share
    workspace = workspace_at(tmp_path)
    calls: list[str] = []

    def requeue(task_id: str, sample_id: str, epoch: int) -> RequeueView | Unavailable:
        calls.append(sample_id)
        return accepted()

    monkeypatch.setattr("inspect_steward._tend.rulings.requeue_sample", requeue)
    both = Anomalies(
        open=(
            over(inst("s1"), generation=1),
            over(inst("s2"), generation=2),
        )
    )

    apply(workspace, census(inst("s1"), inst("s2")), anomalies=both)

    assert sorted(calls) == ["s1", "s2"]
    (event,) = applications(workspace)
    assert len(event["requeued"]) == 2


# --- what reconcile is handed, and what the report reads -------------------


def test_rerun_ruled_maps_evidence_tasks_to_the_newest_instant() -> None:
    older = window(ts="2026-08-30T20:00:00Z", tasks=("a", "b"))
    newer = window(ts=RULED_AT, tasks=("b",), generation=2)

    assert rerun_ruled(Anomalies(open=(older, newer))) == {
        "a": "2026-08-30T20:00:00Z",
        "b": RULED_AT,
    }


def test_dispositions_count_only_the_current_attempt() -> None:
    # the split sits beside the errored cell, which counts the current log's
    # samples -- a superseded attempt's instance would make the two disagree
    superseded = Instance(
        class_key=CLASS,
        ref="e0:s9:1:u-s9",
        task=IDENT,
        location="logs/old.eval",
        attempt_created=CREATED,
        eval_id="e0",
        sample_id="s9",
        epoch=1,
        uuid="u-s9",
    )
    ruled = Anomalies(
        open=(),
        settled=(
            over(
                inst("s1"),
                inst("s2"),
                superseded,
                state=AnomalyState.ACCEPTED,
                disposition=Disposition.EXCLUDE,
            ),
        ),
    )
    fold = dispositions(
        census(inst("s1"), inst("s2"), superseded),
        ruled,
        {IDENT: "logs/a.eval"},
        applied=Applied(),
        sight=Sight(),
    )

    assert fold.by_task == {IDENT: {"excluded": 2}}
    assert (fold.marked("excluded", [IDENT]), fold.marked("zeroed", [IDENT])) == (2, 0)


SCAN_CLASS = "scan:scoring_integrity:reward_hacking"


def flagged(instance: Instance) -> InstanceBatch:
    """The same sample row, in a second class — what a scanner flagging an errored sample produces."""
    return InstanceBatch(
        class_key=SCAN_CLASS,
        kind="scan",
        substrate=False,
        instances=(replace(instance, class_key=SCAN_CLASS),),
    )


def settled(*instances: Instance, key: str, disposition: Disposition) -> Anomaly:
    """A ruled window of `key` that absorbed exactly these rows."""
    base = over(*instances, state=AnomalyState.ACCEPTED, disposition=disposition)
    assert base.ruling is not None
    return replace(
        base,
        class_key=key,
        kind=kind_of(key),
        ruling=replace(base.ruling, class_key=key),
    )


def test_one_sample_in_two_classes_leaves_the_scores_once() -> None:
    # a sample that errored *and* was flagged is one row in the results and two
    # rows in the census; counting the instances would put "2 excluded" three
    # lines above a denominator that says one
    both = inst("s1")
    fold = dispositions(
        [*census(both), flagged(both)],
        Anomalies(
            settled=(
                settled(both, key=CLASS, disposition=Disposition.EXCLUDE),
                settled(both, key=SCAN_CLASS, disposition=Disposition.EXCLUDE),
            )
        ),
        {IDENT: "logs/a.eval"},
        applied=Applied(),
        sight=Sight(),
    )

    assert (fold.marked("excluded", [IDENT]), fold.marked("zeroed", [IDENT])) == (1, 0)
    # and the errored cell still counts it, because that split is about the
    # error and one class covers it
    assert fold.by_task == {IDENT: {"excluded": 1}}


def test_two_rulings_that_disagree_about_one_sample_settle_on_the_exclusion() -> None:
    # a row cannot be both out of the denominator and scored zero inside it;
    # the exclusion is the one the arithmetic can carry, and both decisions
    # keep their own entry in `anomalies.md` either way
    both = inst("s1")
    fold = dispositions(
        [*census(both), flagged(both)],
        Anomalies(
            settled=(
                settled(both, key=CLASS, disposition=Disposition.EXCLUDE),
                settled(both, key=SCAN_CLASS, disposition=Disposition.ZERO),
            )
        ),
        {IDENT: "logs/a.eval"},
        applied=Applied(),
        sight=Sight(),
    )

    assert (fold.marked("excluded", [IDENT]), fold.marked("zeroed", [IDENT])) == (1, 0)


def counted(class_key: str = CLASS, **counts: Any) -> MarkCounts:
    """Where the samples of the one `exclude` these tests make stand."""
    return MarkCounts(class_key=class_key, ruled_at=RULED_AT, **counts)


UNREAD = "in a log that has not finished (a.eval)"
BLIND = "in no log that could be read, while x.eval cannot be read"
UNREADABLE_SAMPLES = "in a log whose samples would not read (b.eval)"

CURRENT = Seen(task=IDENT, location="logs/a.eval", results=True)
"""The sample's log, seen as its task's current log and read whole."""

SUPERSEDED = Seen(task=IDENT, location="logs/a.eval", results=False)
"""The sample's log, seen in the directory as a log whose samples are not results: a superseded attempt, or the log of a task the run no longer has."""


@pytest.mark.parametrize(
    ("in_census", "current", "edited", "sight", "expected"),
    [
        pytest.param(
            True, "logs/a.eval", False, Sight(), counted(waiting=1), id="read"
        ),
        pytest.param(
            True, "logs/a.eval", True, Sight(), counted(written=1), id="written"
        ),
        pytest.param(
            True,
            "logs/b.eval",
            False,
            Sight(logs={"e1": SUPERSEDED}),
            counted(gone=1),
            id="replaced",
        ),
        pytest.param(
            True,
            "logs/b.eval",
            True,
            Sight(logs={"e1": SUPERSEDED}),
            counted(gone=1),
            id="written, then replaced",
        ),
        pytest.param(
            False,
            "logs/a.eval",
            False,
            Sight(logs={"e1": replace(CURRENT, unread=UNREAD)}),
            counted(hidden={UNREAD: 1}),
            id="its log was not read",
        ),
        pytest.param(
            False,
            "logs/a.eval",
            True,
            Sight(logs={"e1": replace(CURRENT, unread=UNREAD)}),
            counted(written=1, unseen={UNREAD: 1}),
            id="written, and its log was not read",
        ),
        pytest.param(
            False,
            "logs/a.eval",
            False,
            Sight(logs={"e1": CURRENT}),
            counted(gone=1),
            id="its log was read whole without it",
        ),
        pytest.param(
            False,
            "logs/a.eval",
            False,
            Sight(blind=("x.eval",)),
            counted(hidden={BLIND: 1}),
            id="no log read holds it and one cannot be read",
        ),
        pytest.param(
            False,
            "logs/a.eval",
            False,
            Sight(blind=("x.eval",), archived=lambda: frozenset({"e0"})),
            counted(hidden={BLIND: 1}),
            id="one cannot be read and the archive holds other logs only",
        ),
        pytest.param(
            False,
            "logs/b.eval",
            False,
            Sight(blind=("x.eval",), archived=lambda: frozenset({"e1"})),
            counted(gone=1),
            id="its log is in the archive while one cannot be read",
        ),
        pytest.param(
            False,
            "logs/b.eval",
            True,
            Sight(blind=("x.eval",), archived=lambda: frozenset({"e1"})),
            counted(gone=1),
            id="written, and its log is in the archive while one cannot be read",
        ),
        pytest.param(
            False,
            "logs/b.eval",
            False,
            Sight(logs={"e1": SUPERSEDED}, blind=("x.eval",)),
            counted(gone=1),
            id="its log is a superseded one while one cannot be read",
        ),
        pytest.param(
            False,
            "logs/a.eval",
            False,
            Sight(),
            counted(gone=1),
            id="its log left a directory that reads",
        ),
    ],
)
def test_a_ruled_sample_is_written_only_where_the_journal_records_the_write(
    in_census: bool, current: str, edited: bool, sight: Sight, expected: MarkCounts
) -> None:
    """Every sample an `exclude` covers is placed from the ruling's own refs: written, waiting, owed with the reason it could not be placed, or positively out of the results. A sample the census does not hold is never written for that reason alone, and never out of the results for that reason alone while a file cannot be read."""
    sample = inst("s1")
    excluded = Anomalies(
        settled=(
            window(
                state=AnomalyState.ACCEPTED,
                disposition=Disposition.EXCLUDE,
                refs=frozenset({sample.ref}),
            ),
        )
    )
    record = Applied(
        by_class={
            CLASS: (
                Application(
                    ruling_ts=RULED_AT, ts=RULED_AT, edited=frozenset({sample.uuid})
                ),
            )
        }
    )

    fold = dispositions(
        census(*([sample] if in_census else [])),
        excluded,
        {IDENT: current},
        applied=record if edited else Applied(),
        sight=sight,
    )

    assert fold.marks == (expected,)
    assert fold.owed == (
        {sample.uuid: next(iter(expected.hidden), "")} if expected.owed else {}
    )


TASK_SCAN = "scan:scoring_integrity:reward_hacking:probe:0123abcd"

RETRY = Seen(task=IDENT, location="logs/b.eval", results=True)
"""The current log of the task, written by a retry of the attempt `e1`."""


@pytest.mark.parametrize(
    ("sight", "expected", "excluded"),
    [
        pytest.param(
            Sight(logs={"e1": CURRENT}),
            counted(class_key=TASK_SCAN, waiting=1),
            1,
            id="its row is gone and it names the current log",
        ),
        pytest.param(
            Sight(logs={"e1": replace(CURRENT, unread=UNREAD)}),
            counted(class_key=TASK_SCAN, waiting=1),
            1,
            id="its row is gone and it names the current log, unfinished",
        ),
        pytest.param(
            Sight(
                logs={"e1": SUPERSEDED, "e2": RETRY},
                uuids=lambda location: frozenset({"u-s1"}),
            ),
            counted(class_key=TASK_SCAN, waiting=1),
            1,
            id="a retry carried it into the current log",
        ),
        pytest.param(
            Sight(
                logs={"e1": SUPERSEDED, "e2": RETRY},
                uuids=lambda location: frozenset({"u-other"}),
            ),
            counted(class_key=TASK_SCAN, gone=1),
            0,
            id="a retry ran it again",
        ),
        pytest.param(
            Sight(logs={"e1": SUPERSEDED, "e2": RETRY}, uuids=lambda location: None),
            counted(class_key=TASK_SCAN, hidden={UNREADABLE_SAMPLES: 1}),
            0,
            id="the current log's samples would not read",
        ),
        pytest.param(
            Sight(logs={"e2": RETRY}, uuids=lambda location: frozenset({"u-s1"})),
            counted(class_key=TASK_SCAN, waiting=1),
            1,
            id="its row names an archived log and the current log holds it",
        ),
        pytest.param(
            Sight(
                logs={"e2": RETRY},
                blind=("x.eval",),
                uuids=lambda location: frozenset({"u-s1"}),
            ),
            counted(class_key=TASK_SCAN, waiting=1),
            1,
            id="the current log holds it while a file cannot be read",
        ),
        pytest.param(
            Sight(logs={"e2": RETRY}, uuids=lambda location: frozenset()),
            counted(class_key=TASK_SCAN, gone=1),
            0,
            id="its row names a log that left and no current log holds it",
        ),
        pytest.param(
            Sight(
                logs={"e2": RETRY},
                blind=("x.eval",),
                uuids=lambda location: frozenset(),
            ),
            counted(class_key=TASK_SCAN, hidden={BLIND: 1}),
            0,
            id="no current log holds it and a file cannot be read",
        ),
        pytest.param(
            Sight(),
            counted(class_key=TASK_SCAN, gone=1),
            0,
            id="its task has no log in a directory that reads",
        ),
    ],
)
def test_a_ruled_scan_finding_is_placed_by_its_sample_and_not_by_its_row(
    sight: Sight, expected: MarkCounts, excluded: int
) -> None:
    """A scan finding's `exclude` stands for the sample. With no row in the census, the sample is looked for in the current log of the finding's task, so a row that is deleted, unreadable or names a log that left does not make the exclusion disappear, and the totals count the sample it is on."""
    sample = replace(inst("s1"), class_key=TASK_SCAN)
    ruled = Anomalies(
        settled=(settled(sample, key=TASK_SCAN, disposition=Disposition.EXCLUDE),)
    )
    current = {IDENT: sight.logs["e2"].location} if "e2" in sight.logs else {}
    if "e1" in sight.logs and sight.logs["e1"].results:
        current = {IDENT: "logs/a.eval"}

    fold = dispositions([], ruled, current, applied=Applied(), sight=sight)

    assert fold.marks == (expected,)
    assert fold.marked("excluded", [IDENT]) == excluded


def test_a_sample_two_decisions_cover_is_owed_once() -> None:
    """The gate counts samples, so a sample that both an error ruling and a scan ruling exclude is one sample still to be written."""
    both = inst("s1")
    fold = dispositions(
        [*census(both), flagged(both)],
        Anomalies(
            settled=(
                settled(both, key=CLASS, disposition=Disposition.EXCLUDE),
                settled(both, key=SCAN_CLASS, disposition=Disposition.EXCLUDE),
            )
        ),
        {IDENT: "logs/a.eval"},
        applied=Applied(),
        sight=Sight(),
    )

    assert [counts.owed for counts in fold.marks] == [1, 1]
    assert fold.owed == {both.uuid: ""}


def test_a_covered_rerun_failure_takes_the_rerulings_bucket() -> None:
    """Re-ruling after a failed re-run classifies the failure it covers.

    The failure's ref lives in `failed_refs`, never `refs` — mapped off `refs` alone it read undecided, kept `excluded` at 0, and wrote the wrong scoring denominator. Coverage is instant-aware in both directions: under the ruling that merely authorized the re-run, the same failure still awaits a decision.
    """
    failed_at = "2026-08-31T01:00:00Z"
    reruled_at = "2026-08-31T02:00:00Z"
    fresh = replace(inst("s1"), ref="e1:s1:1:u-fresh", uuid="u-fresh")

    awaiting = replace(over(inst("s1")), failed_refs={fresh.ref: failed_at})
    held = dispositions(
        census(inst("s1"), fresh),
        Anomalies(open=(awaiting,)),
        {IDENT: "logs/a.eval"},
        applied=Applied(),
        sight=Sight(),
    )
    assert held.by_task == {IDENT: {"rerunning": 1, "undecided": 1}}

    excluded = replace(
        over(
            inst("s1"),
            state=AnomalyState.ACCEPTED,
            disposition=Disposition.EXCLUDE,
            ts=reruled_at,
        ),
        failed_refs={fresh.ref: failed_at},
    )
    ruled = dispositions(
        census(inst("s1"), fresh),
        Anomalies(open=(), settled=(excluded,)),
        {IDENT: "logs/a.eval"},
        applied=Applied(),
        sight=Sight(),
    )
    assert ruled.by_task == {IDENT: {"excluded": 2}}
    assert ruled.marked("excluded", [IDENT]) == 2


def test_the_report_splits_the_errored_cell_and_qualifies_the_score(
    tmp_path: Path,
) -> None:
    # the qualification beside the number, never a recomputed number: the
    # headline still comes off the log verbatim, and these two lines say what
    # population it describes
    workspace = erroring(tmp_path)
    turn(workspace)
    ruling(workspace, "exclude", effect="2 samples excluded from scoring")

    document = collect_markdown(turn(workspace))

    assert "2 (2 excluded)" in document
    assert "Scores are over 2 of 4 samples (2 excluded)." in document


def test_a_decision_survives_the_next_generation_opening_beside_it() -> None:
    # per instance, the window that absorbed it decides: an excluded first
    # generation must not read as undecided because a fresh second one opened
    # -- that would move the scoring denominator back on samples already ruled
    generations = Anomalies(
        open=(over(inst("s2"), state=AnomalyState.OPEN, generation=2),),
        settled=(
            over(
                inst("s1"),
                state=AnomalyState.ACCEPTED,
                disposition=Disposition.EXCLUDE,
                generation=1,
            ),
        ),
    )

    fold = dispositions(
        census(inst("s1"), inst("s2")),
        generations,
        {IDENT: "logs/a.eval"},
        applied=Applied(),
        sight=Sight(),
    )

    assert fold.by_task == {IDENT: {"excluded": 1, "undecided": 1}}
    assert (fold.marked("excluded", [IDENT]), fold.marked("zeroed", [IDENT])) == (1, 0)


def test_an_unruled_class_is_undecided_and_a_ruled_rerun_is_rerunning() -> None:
    undecided = dispositions(
        census(inst("s1")),
        Anomalies(),
        {IDENT: "logs/a.eval"},
        applied=Applied(),
        sight=Sight(),
    )
    rerunning = dispositions(
        census(inst("s1")),
        Anomalies(open=(over(inst("s1")),)),
        {IDENT: "logs/a.eval"},
        applied=Applied(),
        sight=Sight(),
    )

    assert undecided.by_task == {IDENT: {"undecided": 1}}
    assert rerunning.by_task == {IDENT: {"rerunning": 1}}
    assert undecided.marked("excluded", [IDENT]) == 0
    assert rerunning.marked("excluded", [IDENT]) == 0


# --- the by-task table's fold -------------------------------------------------

OPERATOR = "limit:operator"
SCAN = "scan:scoring_integrity:reward_hacking"
INTERRUPTED = "Sample errored: interrupted by operator"


def batch(class_key: str, *instances: Instance) -> InstanceBatch:
    """A census batch of one class, re-keying the instances to it."""
    return InstanceBatch(
        class_key=class_key,
        kind=kind_of(class_key),
        substrate=False,
        instances=tuple(replace(one, class_key=class_key) for one in instances),
    )


def decided(
    class_key: str, *instances: Instance, disposition: Disposition | None
) -> Anomaly:
    """A window over these instances: open where `disposition` is `None`, ruled otherwise."""
    if disposition is None:
        state = AnomalyState.OPEN
    elif disposition is Disposition.RERUN:
        state = AnomalyState.RULED
    else:
        state = AnomalyState.ACCEPTED
    one = over(
        *instances,
        state=state,
        disposition=disposition or Disposition.RERUN,
        kind=kind_of(class_key),
    )
    return replace(
        one,
        class_key=class_key,
        ruling=replace(one.ruling, class_key=class_key)
        if one.ruling is not None
        else None,
    )


def folded(windows: tuple[Anomaly, ...]) -> Anomalies:
    return Anomalies(
        open=tuple(one for one in windows if one.open),
        settled=tuple(one for one in windows if not one.open),
    )


@pytest.mark.parametrize(
    ("class_key", "message", "scored", "disposition", "cell"),
    [
        (CLASS, "", False, None, "errored"),
        (CLASS, "", False, Disposition.DISMISS, "errored"),
        (CLASS, "", False, Disposition.ACCEPT, "errored"),
        (CLASS, "", False, Disposition.RERUN, "errored"),
        (CLASS, "", False, Disposition.EXCLUDE, "excluded"),
        (CLASS, "", False, Disposition.ZERO, "zeroed"),
        (CLASS, INTERRUPTED, False, None, "terminated"),
        (OPERATOR, "", True, None, "scored_early"),
        (OPERATOR, "", True, Disposition.ACCEPT, "scored_early"),
        (OPERATOR, "", False, None, "terminated"),
        (OPERATOR, "", True, Disposition.EXCLUDE, "excluded"),
        # a tool-call approval guard termination, keyed off the reason
        (OPERATOR, "Tool call approver requested termination.", True, None, "approver"),
        (
            OPERATOR,
            "Tool call approver requested termination.",
            True,
            Disposition.EXCLUDE,
            "excluded",
        ),
        # the operator limits of dynamic tasks are a class of their own, and
        # land in the same cells
        (
            dynamic_class(OPERATOR),
            "Tool call approver requested termination.",
            True,
            None,
            "approver",
        ),
        (dynamic_class(OPERATOR), "", True, None, "scored_early"),
        (dynamic_class(OPERATOR), "", False, None, "terminated"),
        (SCAN, "", False, None, None),
        (SCAN, "", False, Disposition.DISMISS, None),
        (SCAN, "", False, Disposition.ACCEPT, None),
        (SCAN, "", False, Disposition.ZERO, "zeroed"),
        (SCAN, "", False, Disposition.EXCLUDE, "excluded"),
    ],
)
def test_each_sample_row_lands_in_one_cell_of_the_by_task_table(
    class_key: str,
    message: str,
    scored: bool,
    disposition: Disposition | None,
    cell: str | None,
) -> None:
    one = replace(inst("s1"), message=message, scored=scored)

    fold = dispositions(
        [batch(class_key, one)],
        folded((decided(class_key, one, disposition=disposition),)),
        {IDENT: "logs/a.eval"},
        applied=Applied(),
        sight=Sight(),
    )

    assert fold.outcomes == ({IDENT: {cell: 1}} if cell else {})


def test_a_row_two_classes_describe_takes_the_stronger_outcome_once() -> None:
    errored = inst("s1")
    flagged = replace(inst("s1"), class_key=SCAN)
    census_of_both = [batch(CLASS, errored), batch(SCAN, flagged)]

    # a scan ruling zeroes a sample that also errored: one row, and it is zeroed
    zeroed = dispositions(
        census_of_both,
        folded(
            (
                decided(CLASS, errored, disposition=None),
                decided(SCAN, flagged, disposition=Disposition.ZERO),
            )
        ),
        {IDENT: "logs/a.eval"},
        applied=Applied(),
        sight=Sight(),
    )
    assert zeroed.outcomes == {IDENT: {"zeroed": 1}}

    # and exclusion wins over zeroing, as the denominator already decides
    both = dispositions(
        census_of_both,
        folded(
            (
                decided(CLASS, errored, disposition=Disposition.EXCLUDE),
                decided(SCAN, flagged, disposition=Disposition.ZERO),
            )
        ),
        {IDENT: "logs/a.eval"},
        applied=Applied(),
        sight=Sight(),
    )
    assert both.outcomes == {IDENT: {"excluded": 1}}


def test_the_table_counts_per_task_and_only_the_current_attempt() -> None:
    # a ref carries its eval id, so one sample id in two tasks is two refs
    other = replace(inst("s1", task="task-two"), ref="e2:s1:1:u2-s1", eval_id="e2")
    superseded = replace(inst("s9"), location="logs/old.eval")

    fold = dispositions(
        census(inst("s1"), inst("s2"), other, superseded),
        folded((decided(CLASS, inst("s1"), inst("s2"), other, disposition=None),)),
        {IDENT: "logs/a.eval", "task-two": "logs/a.eval"},
        applied=Applied(),
        sight=Sight(),
    )

    assert fold.outcomes == {IDENT: {"errored": 2}, "task-two": {"errored": 1}}


# --- where a used-up ruling's failure points -----------------------------


def _spent(workspace: Workspace, outputs: dict[str, str | None]) -> list[MarkRun]:
    """Finished runs in attempt order, each with the `run.log` content given — or no file for `None`."""
    spent: list[MarkRun] = []
    for attempt, (run, content) in enumerate(outputs.items(), start=1):
        directory = workspace.marks_run(run)
        directory.mkdir(parents=True, exist_ok=True)
        if content is not None:
            (directory / "run.log").write_text(content)
        spent.append(
            MarkRun(
                run=run,
                class_key="c",
                ruling_ts="T0",
                disposition=Disposition.ZERO,
                targets=(),
                started=f"2026-09-0{attempt}T00:00:00Z",
                exited=True,
                status=1,
            )
        )
    return spent


def test_the_failure_points_at_the_newest_run_log_with_content(tmp_path: Path) -> None:
    workspace = workspace_at(tmp_path)
    spent = _spent(
        workspace, {"abc-1": "first attempt's error", "abc-2": "error", "abc-3": ""}
    )

    output = _diagnostic_output(workspace, spent, Disposition.ZERO)

    assert output == str(workspace.marks_run("abc-2") / "run.log")


@pytest.mark.parametrize(
    ("disposition", "names_workers"),
    [(Disposition.ZERO, True), (Disposition.EXCLUDE, False)],
)
def test_when_no_run_wrote_a_zero_also_names_the_side_worker_logs(
    tmp_path: Path, disposition: Disposition, names_workers: bool
) -> None:
    """A zero's side workers keep the only copy of why nothing landed; an exclude has none to read."""
    workspace = workspace_at(tmp_path)
    spent = _spent(workspace, {"abc-1": None, "abc-2": ""})

    output = _diagnostic_output(workspace, spent, disposition)

    assert output.startswith(str(workspace.marks_run("abc-2") / "run.log"))
    assert (str(workspace.marks_workers) in output) is names_workers
