"""Applying rulings: the tend acts on what an operator (or a standing policy) decided.

Step 23 made an errored class a question with a recorded answer; this module is the acting half. A `rerun` ruling on a **running** task is applied warm — `inspect ctl sample requeue`, one errored sample at a time, re-running in-attempt under a fresh uuid — and on a **landed** one by invalidation: the log is reopened (`invalidate_samples` + `write_eval_log`), which flips the observation to `INVALIDATED` and authorizes the respawn reconcile schedules first. A task-kind rerun needs no executor at all — the errored task respawns mechanically, and the ruling's whole application is the stall-guard forgiveness (`reconcile`'s `ruled`). `limit:` samples in a still-running task are the one population neither path can reach (requeue refuses non-errored samples; the landed path waits) — they wait for the task to complete, deliberately.

**The memory is per-target, derived, and keyed by the ruling's instant.** Every application journals an `action` event (`ruling_applied`, folded by `_anomaly.applied`) recording exactly which targets it acted on; whether a ruling stands fully applied is recomputed each turn as `unapplied(census) == []`, never stored — a stored flag written on a turn where some targets 409'd would be a false witness the pass check then trusts. A re-ruling (a new ts) owes fresh applications by construction, which is what makes re-applying after a failed re-run automatic.

**Effect first, journal after** — the `_carry_out` archive argument: an entry describing an effect that never happened is a lie in the one record nothing can rebuild, where a crash between the two costs a repeat against upstream operations that are idempotent (invalidation skips already-invalid samples; a repeated requeue answers `changed: false` and books as converged).

Standing pre-authorizations (`preauthorized:` in `_steward.yaml`) become ordinary `ruling` events here, `by: policy`, before the applier reads the fold — so a pattern's ruling lands and applies in one turn, and everything downstream (precedent, forgiveness, the pass check) treats it exactly like an operator's.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from typing import Any, Protocol

from inspect_ai.log import (
    MetadataEdit,
    ProvenanceData,
    edit_eval_log,
    invalidate_samples,
    read_eval_log,
    write_eval_log,
)

from .._anomaly.applied import RULING_APPLIED, Applied
from .._anomaly.fold import (
    Pending,
    UnwritableLog,
    covered_refs,
    mark_reach,
    unapplied,
)
from .._anomaly.model import (
    ABSORBING,
    SAMPLE_MARKED,
    WRITTEN_MARKS,
    Anomalies,
    Anomaly,
    AnomalyState,
    Disposition,
    Ruling,
    composed_effect,
    honest,
    needs_manifest_task,
)
from .._evalset.classify import (
    OPERATOR_LIMIT,
    dynamic_class,
    manifest_class,
    task_error_class,
)
from .._evalset.instances import (
    Instance,
    InstanceBatch,
    in_results,
    ref_sample,
    ref_uuid,
)
from .._evalset.observe import LogAttempt, ObservedTasks, TaskObservation
from .._marks import MARK_ATTEMPTS, MarkRun, Runs, Target, resolve_runs, spawn_runner
from .._schedule import InFlight
from .._worker import LiveFleet, Unavailable, requeue_sample
from .._workspace import ACTION, RULING, Workspace, append_event, steward_log
from .items import finding_label
from .placement import Placer, Sight, placer

ACCEPTANCE_KEY = "steward_accepted"
"""The log-metadata key one acceptance writes. A fixed name rather than one composed from the class, because the reader who wants it months later is grepping for a word, and a key assembled per class would be unfindable."""

FLIPPABLE = frozenset({"error", "cancelled"})
"""The log statuses an acceptance may amend. `started` is deliberately absent — see `_flip`."""


class Acted(Protocol):
    """The slice of the turn's `_Acted` this executor writes to.

    A protocol rather than an import, so the runtime graph stays one-way — the turn imports this module, and this module needs only the shared posture: failures cost their class and never the turn, and a journal append flips the flag that makes the turn re-read its own record.
    """

    failures: list[str]
    journalled: bool


def rerun_ruled(anomalies: Anomalies) -> dict[str, str]:
    """The tasks a standing `rerun` ruling covers, each with the ruling's instant.

    What the turn hands `reconcile`: the stall guard forgives attempt history at or before the instant, and the scheduler sorts these tasks first. The newest ruling wins where windows overlap, because forgiveness runs from the latest authorization.
    """
    ruled: dict[str, str] = {}
    for anomaly in anomalies.open:
        ruling = anomaly.ruling
        if (
            anomaly.state is not AnomalyState.RULED
            or ruling is None
            or ruling.disposition is not Disposition.RERUN
        ):
            continue
        for identifier in anomaly.evidence.tasks:
            if identifier not in ruled or ruling.ts > ruled[identifier]:
                ruled[identifier] = ruling.ts
    return ruled


def accepted_tasks(anomalies: Anomalies) -> dict[str, str]:
    """The tasks a standing `accept` ruling has settled, each with the instant that settled it.

    The counterpart to `rerun_ruled`, in the same shape and for the same reason: a rerun ruling authorizes more attempts, an acceptance ends them, and both have to be told apart from a later decision about something else. `reconcile` neither spawns nor stalls a task named here.

    **`task:` kinds only, and the narrowness is the whole safety property.** A `limit:` or `score:` acceptance is a claim about the data *inside* a log — the operator kills stand, the zero headline stands — and says nothing about whether the task should run again; its task is ordinarily `COMPLETE` anyway. Letting one latch would mean that accepting the operator kills in a task which is *also* short for an unrelated reason silently ended that task, which is a decision nobody made. A `task:` class is the only kind whose subject is the attempt itself.

    **The instant is carried rather than flattened away**, which a set lost. The latch releases on a launch that postdates the accepting ruling — and with only a set of identifiers, `_latched` had to ask whether *any* settled window postdated the launch, so an unrelated `exclude` or `dismiss` recorded on the same task after a relaunch re-latched it and quietly stopped its respawns. Each identifier is now compared against the decision that actually accepted it. The newest wins where two acceptances cover one task, because the latch runs from the latest one.

    The same predicate the executor amends a log on (`_flip`), and the two agree on purpose. The executor once covered every accepted kind, guarded by the log's own status — which held only while *a `limit:` acceptance's log has already succeeded* held, and that is an assumption about a run rather than a property of one.
    """
    accepted: dict[str, str] = {}
    for anomaly in anomalies.settled:
        ruling = anomaly.ruling
        if (
            anomaly.state is not AnomalyState.ACCEPTED
            or anomaly.kind != "task"
            or ruling is None
            or ruling.disposition is not Disposition.ACCEPT
        ):
            continue
        for identifier in anomaly.evidence.tasks:
            if identifier not in accepted or ruling.ts > accepted[identifier]:
                accepted[identifier] = ruling.ts
    return accepted


def affected_refs(
    batches: Sequence[InstanceBatch],
    current: Mapping[str, str],
    reused: Mapping[str, frozenset[str]] = {},
) -> dict[str, frozenset[str]]:
    """Per class, the instances it left **in the data** — those in a current attempt, by ref.

    The narrowing every report-facing count needs, applied through the one predicate that owns it (`_evalset.instances.in_results`) because three readers here need the same answer: the errored cell's split, the effect sentence a ruling composes, and `anomalies.md`'s scope. A window's own `evidence.count` is what it *absorbed*, and a sample that failed, was re-run and failed again is two instances of one row.

    **Refs rather than a count**, because one of the three readers needs to narrow further. A class key outlives its generations, so the class's current population can span a settled generation and an open one — and the effect sentence a new ruling composes is about the windows it is ruling, not about everything the key has ever covered. A count cannot be intersected; the refs can.

    Pure, and cheap: the census holds anomalous instances rather than samples, so this is a pass over the failures rather than over the run.

    Args:
        batches: Detection's census.
        current: Task identifier to its current attempt's log location.
        reused: Per resumed task, the sample uuids its current log holds — what keeps a scan finding on a reused sample from silently leaving the results.

    Returns:
        Class key to the refs of its instances that are in the results.
    """
    affected: dict[str, set[str]] = {}
    for batch in batches:
        for instance in batch.instances:
            if in_results(instance, current, reused):
                affected.setdefault(batch.class_key, set()).add(instance.ref)
    return {key: frozenset(refs) for key, refs in affected.items()}


def policy_rulings(
    anomalies: Anomalies,
    preauthorized: Mapping[str, str] | None,
    affected: Mapping[str, frozenset[str]] | None = None,
    *,
    unwritable: Mapping[str, UnwritableLog],
) -> tuple[list[Pending], list[str]]:
    """The rulings standing pre-authorizations grant this turn, and the grants declined.

    One pending `ruling` per absorbing window whose class matches a pattern — first match wins, in file order — worded `by: policy` with the pattern named in the reason and the effect composed exactly as `steward rule` would compose it. Once per generation by construction: the ruling closes the window, and a recurrence opens the next generation to be matched afresh, precedent accumulating.

    **A pattern names a failure, and matches it in dynamic tasks too.** The samples of dynamic tasks are in classes of their own, whose key is the manifest tasks' key with one more segment (`classify.dynamic_class`). A pattern is matched against both keys of such a class, so `limit:operator` and `error:ValueError@evals/solver.py:solve` each cover the failure wherever it happened, and a pattern that names the `:dynamic` key covers the dynamic tasks' class alone. What the class is decides whether the grant can be carried out, below.

    Five grants are declined with a note rather than recorded. A disposition the class's kind cannot honestly carry (the `honest` matrix — a pattern must not grant what an operator could not type). A `rerun` or a `zero` of a class of dynamic tasks' samples, because Steward cannot carry either out for a dynamic task (`needs_manifest_task`). An `exclude` or a `zero` that could be written for none of the samples it would cover, because every one of them is in an unfinished log that will never finish (`fold.mark_reach` over the class's open windows): recorded, all of it would be handed back the next turn into a new window, which the pattern would match again. Such a log stays in that state from the first tend after its worker is gone (`detect.Detection.unwritable`), with two exceptions in which the grant goes through on a later tend and is handed back afterwards: a later worker whose spawn instant the in-flight record lost makes a dynamic task's dead log read as being written for as long as that worker runs, and a relaunch puts a settled manifest task back in play. A `rerun` of a substrate-flagged class (a standing pattern is not the operator look §9.1 requires before re-running into broken machinery). And a `rerun` of a class whose earlier re-run already failed — after a `reran_failed` an operator must look, or policy re-runs every fresh generation forever.

    Args:
        anomalies: The fold, with this turn's census absorbed.
        preauthorized: Class patterns to dispositions, in file order, or `None` where no authority could be read.
        affected: Per class, the refs it left in the data (`affected_refs`), for the composed effect.
        unwritable: By eval id, the logs no mark can ever be written into (`detect.Detection.unwritable`).

    **An `exclude` or a `zero` that can be written for some of its samples is granted**, as an operator's is (`_cli.anomalies.refuse_out_of_reach`). The samples in a log nothing can be written into are handed back by the next tend (`fold.absorb`) into a window of their own, whose item says the ruling was not carried out for them. The pattern matches that window too, and the grant is then declined, because the window holds no other sample. The effect sentence counts the samples the mark can be written for.

    Returns:
        The pending ruling events, and one note per declined grant for `steward.log`.
    """
    if not preauthorized:
        return [], []
    rulings: list[Pending] = []
    notes: list[str] = []
    pending_rerun = {
        anomaly.class_key
        for anomaly in anomalies.open
        if anomaly.state is AnomalyState.RULED
    }
    for anomaly in anomalies.open:
        if anomaly.state not in ABSORBING:
            continue
        key = anomaly.class_key
        names = (key, manifest_class(key)) if anomaly.dynamic else (key,)
        matched = next(
            (
                (pattern, action)
                for pattern, action in preauthorized.items()
                if any(fnmatchcase(name, pattern) for name in names)
            ),
            None,
        )
        if matched is None:
            continue
        pattern, action = matched
        decided = Disposition(action)
        if not honest(anomaly.kind, decided):
            notes.append(
                f"preauthorized pattern '{pattern}' grants {decided.value}, "
                f"which cannot mark {key} (a {anomaly.kind} class) — skipped"
            )
            continue
        if needs_manifest_task(anomaly, decided):
            notes.append(
                f"preauthorized pattern '{pattern}' grants {decided.value}, "
                f"and the samples of {key} are in a dynamic task "
                f"({', '.join(anomaly.evidence.tasks)}), for which Steward "
                f"cannot carry it out (skipped)"
            )
            continue
        reach = (
            mark_reach(_open_windows(anomalies, key), unwritable)
            if decided in WRITTEN_MARKS
            else None
        )
        if reach is not None and reach.nowhere:
            notes.append(
                f"preauthorized pattern '{pattern}' grants {decided.value}, "
                f"and every sample of {key} it would cover is in a log its "
                f"worker left unfinished ({', '.join(reach.tasks)}), which "
                f"nothing can be written into (skipped)"
            )
            continue
        if decided is Disposition.RERUN:
            if anomaly.substrate:
                notes.append(
                    f"preauthorized pattern '{pattern}' grants rerun, and {key} "
                    f"looks like the machinery under the run — an operator must "
                    f"look before it re-runs (skipped)"
                )
                continue
            if key in pending_rerun:
                # an authorized re-run's outcome is still pending; a second
                # standing grant on the same class waits for it
                continue
            if any(window.failed_resolutions > 0 for window in anomalies.of_class(key)):
                notes.append(
                    f"preauthorized pattern '{pattern}' grants rerun, and a "
                    f"re-run of {key} already failed — an operator must rule "
                    f"(skipped)"
                )
                continue
        rulings.append(
            Pending(
                type=RULING,
                fields={
                    "class": key,
                    "disposition": decided.value,
                    "reason": f"preauthorized in _steward.yaml ('{pattern}')",
                    "by": "policy",
                    "effect": composed_effect(
                        anomalies,
                        key,
                        decided,
                        affected,
                        stranded=reach.stranded if reach is not None else (),
                    ),
                },
            )
        )
    return rulings, notes


def _open_windows(anomalies: Anomalies, key: str) -> list[Anomaly]:
    """The windows a ruling on a class made now would close: every one that is not terminal."""
    return [anomaly for anomaly in anomalies.open if anomaly.class_key == key]


def apply_rulings(
    workspace: Workspace,
    anomalies: Anomalies,
    batches: Sequence[InstanceBatch],
    applied: Applied,
    inflight: InFlight,
    fleet: LiveFleet,
    observed: ObservedTasks,
    spawned: set[str],
    acted: Acted,
    reused: Mapping[str, frozenset[str]] = {},
    paused: bool = False,
    *,
    sight: Sight,
) -> None:
    """Carry out every standing ruling's unapplied remainder — re-runs, acceptances, and marks.

    Per decision — windows grouped by `(class, ruling instant)`, since a class-scoped ruling can close two generations at once and they must not double-apply.

    A **rerun** takes RULED sample-kind windows: the ruled population is `unapplied` over the windows' merged refs — the one membership definition the routing and the pass check share — grouped per evidence task and partitioned by liveness. A running task's targets are warm-requeued; a landed one's are invalidated in its current attempt; a task with nothing left and no witness yet gets a `converged` record (an operator requeued by hand, or upstream retries absorbed the errors — without the witness the window would stick RULED forever). What could not be reached this turn — a 409 mid-finish, a busy worker, a task a worker was just spawned for — is deferred with **no record**, so exactly the remainder retries next turn.

    An **acceptance** takes ACCEPTED windows and reads from `anomalies.settled` rather than `.open`, because that is where the fold puts them: every accepting disposition settles its window on the spot (`_ruled_state`), so a carrier looking in `.open` would find nothing at all. **The two differ in the grain of their target, and everything else follows from that.** A rerun acts on samples, so its remainder is `unapplied` over the census; an acceptance acts on *logs*, so its remainder is the window's evidence tasks minus the ones this ruling already reached. Same doctrine one level up: nothing stores *fully applied*, a deferral leaves no record, and one failing class costs that class and never the turn — the `_act` posture.

    An **exclusion or zero** is written into the log too, and by a process of its own (`_marks`): the tend computes the remainder — the ruled samples in the results (`placement.placer`, over `sight`) minus the uuids already edited — and starts a detached runner for it, which journals what it wrote. The tend never touches the log for these: recomputing its metrics can import the task's module, and a zero needs a scratch run of the task's scorer. What the tend keeps is the bound — a ruling whose runs keep failing is reported rather than retried forever — and the same liveness rule as the rest: a task with a live or freshly spawned worker waits.
    """
    census = {batch.class_key: batch for batch in batches}
    lookup = {task.identifier: task for task in observed.tasks}
    unreadable = {entry.location for entry in observed.unreadable}
    running = inflight.running_identifiers
    for anomaly, ruling, refs, tasks in _grouped(
        anomalies.open, Disposition.RERUN
    ).values():
        if anomaly.kind == "task":
            # a task-kind rerun needs no executor: the errored task respawns
            # mechanically, and the ruling's whole application is reconcile's
            # stall-guard forgiveness
            continue
        try:
            _apply(
                workspace,
                anomaly,
                ruling,
                tasks,
                frozenset(refs),
                census.get(anomaly.class_key),
                applied,
                running,
                fleet,
                lookup,
                unreadable,
                spawned,
                acted,
            )
        except Exception as ex:
            failure = (
                f"could not apply the rerun ruling on {anomaly.class_key}: "
                f"{type(ex).__name__}: {ex}"
            )
            acted.failures.append(failure)
            steward_log(workspace.log, failure)

    for anomaly, ruling, _covered, tasks in _grouped(
        anomalies.settled, Disposition.ACCEPT
    ).values():
        try:
            _accept(
                workspace,
                anomaly,
                ruling,
                tasks,
                applied,
                running,
                lookup,
                spawned,
                acted,
            )
        except Exception as ex:
            failure = (
                f"could not apply the acceptance on {anomaly.class_key}: "
                f"{type(ex).__name__}: {ex}"
            )
            acted.failures.append(failure)
            steward_log(workspace.log, failure)

    marking = [
        entry
        for disposition in MARKING
        for entry in _grouped(anomalies.settled, disposition).values()
    ]
    if not marking:
        return
    # the process table is read once, and only on a turn with a mark to carry
    current = {
        task.identifier: task.current.location
        for task in observed.tasks
        if task.current is not None
    }
    place = placer(batches, current, reused, sight)
    runs = resolve_runs(workspace.marks_runs)
    for anomaly, ruling, refs, tasks in marking:
        if paused and ruling.disposition is Disposition.ZERO:
            # a zero runs the task's scorer in a scratch fleet, and pausing
            # means no new workers. An exclusion writes a file and proceeds,
            # as a re-run's invalidation does
            steward_log(
                workspace.log,
                f"holding the zero on {anomaly.class_key}: the run is paused, and "
                f"its side run would start workers",
            )
            continue
        try:
            _mark(
                workspace,
                anomaly,
                ruling,
                frozenset(refs),
                tasks,
                place,
                applied,
                running,
                spawned,
                lookup,
                runs,
                acted,
            )
        except Exception as ex:
            failure = (
                f"could not carry out the {ruling.disposition.value} on "
                f"{anomaly.class_key}: {type(ex).__name__}: {ex}"
            )
            acted.failures.append(failure)
            steward_log(workspace.log, failure)


MARKING = (Disposition.EXCLUDE, Disposition.ZERO)
"""The dispositions a runner writes into the log."""


def _mark(
    workspace: Workspace,
    anomaly: Anomaly,
    ruling: Ruling,
    refs: frozenset[str],
    tasks: Sequence[str],
    place: Placer,
    applied: Applied,
    running: set[str],
    spawned: set[str],
    lookup: dict[str, TaskObservation],
    runs: Runs,
    acted: Acted,
) -> None:
    """Start a runner for one marking ruling's remainder, or say why not.

    The remainder is the ruled samples **in the results** minus the uuids the journal says are written. Each sample is placed from the ruling's own refs (`placement.placer`), the placing the counts and the report share, so a sample whose finding is missing from this turn's census is still written: a scan row can go while its sample stays. Narrowed here rather than in the runner because a sample re-run since the ruling is not in the data the ruling is about, and a runner sent after it would fail to find it every turn until the budget ran out.

    One run per ruling per turn, and none while one is running. A run that finished without journaling its application is a spent attempt, whatever it said on the way out; past `MARK_ATTEMPTS` of those the ruling is reported as a failure the turn could not carry out, which is the `action_failed` item and the gate's refusal, and stays so until somebody rules afresh.
    """
    key = anomaly.class_key
    edited = applied.edited_uuids(key, ruling.ts)
    remaining: list[Target] = []
    for ref in sorted(refs):
        uuid = ref_uuid(ref)
        sample = ref_sample(ref)
        if not uuid or uuid in edited or sample is None:
            continue
        placed = place(anomaly.kind, ref, tasks)
        if not placed.location:
            continue
        # the log to write into is the task's current one, which is where the
        # sample was placed: a scan row can name the log a retry replaced
        remaining.append(
            Target(
                task=placed.task,
                location=placed.location,
                eval_id=_current(lookup, placed.task).eval_id,
                sample_id=sample[0],
                epoch=sample[1],
                uuid=uuid,
            )
        )
    if not remaining:
        return
    # by task and sample, which is the same order on every turn: a ref leads
    # with its log's eval id, and that is a random value
    remaining.sort(key=lambda target: (target.task, target.sample_id, target.epoch))
    if (live := runs.running(key, ruling.ts)) is not None:
        steward_log(
            workspace.log,
            f"run {live.run} is still writing the {ruling.disposition.value} on {key}",
        )
        return
    landed = applied.runs(key, ruling.ts)
    spent = [run for run in runs.finished(key, ruling.ts) if run.run not in landed]
    if len(spent) >= MARK_ATTEMPTS:
        output = _diagnostic_output(workspace, spent, ruling.disposition)
        acted.failures.append(
            f"could not write the {ruling.disposition.value} on "
            f"{finding_label(key)}: the run failed {len(spent)} times — read "
            f"{output}"
        )
        return

    targets: list[Target] = []
    deferred: list[dict[str, Any]] = []
    for target in remaining:
        if target.task in running:
            deferred.append(_deferral(target, "a worker is running it"))
        elif target.task in spawned:
            deferred.append(_deferral(target, "a worker was just spawned for it"))
        elif _current(lookup, target.task).status == "started":
            # a dynamic task is never in `running`, which holds manifest tasks,
            # and a runner sent to an unfinished log finishes without writing
            # and counts as a spent attempt. The wait ends one of three ways:
            # the log finishes and takes the write; a later attempt replaces
            # it, and the sample is then out of the results; or the log will
            # never finish, and the sample is handed back for a fresh decision
            # (`_anomaly.fold.absorb`). Until then the sample counts as owed
            # (`MarkCounts`), which is what keeps the run from being signed
            deferred.append(_deferral(target, "its log is still being written"))
        else:
            targets.append(target)
    if targets:
        attempt = len(runs.of(key, ruling.ts)) + 1
        run = spawn_runner(workspace, key, ruling, targets, attempt=attempt)
        steward_log(
            workspace.log,
            f"started run {run} to write the {ruling.disposition.value} on {key} "
            f"into {len(targets)} sample{'s' if len(targets) != 1 else ''}",
        )
    if deferred:
        reasons = "; ".join(
            f"{entry['id']}:{entry['epoch']} in {entry['task']} ({entry['why']})"
            for entry in deferred
        )
        steward_log(
            workspace.log,
            f"deferred writing the {ruling.disposition.value} on {key}: {reasons}",
        )


def _current(lookup: Mapping[str, TaskObservation], task: str) -> LogAttempt:
    """The current log of a task a ruled sample was placed in (`placement.Placed.location`)."""
    current = lookup[task].current
    assert current is not None
    return current


def _diagnostic_output(
    workspace: Workspace, spent: Sequence[MarkRun], disposition: Disposition
) -> str:
    """Where to read about a ruling whose runs are used up.

    The newest attempt's output where it has any; otherwise the newest attempt that wrote something, since a runner that failed the same way three times said so on the first attempt as clearly as the last. When none wrote a word, the newest path still — and for a zero, the side workers' directory beside it, where a worker that never landed a log left the only copy of why.
    """
    outputs = [workspace.marks_run(run.run) / "run.log" for run in spent]
    for output in reversed(outputs):
        try:
            if output.stat().st_size > 0:
                return str(output)
        except OSError:
            continue
    fallback = str(outputs[-1])
    if disposition is Disposition.ZERO:
        fallback += f" and the side worker logs in {workspace.marks_workers}"
    return fallback


def _grouped(
    windows: Sequence[Anomaly],
    disposition: Disposition,
) -> dict[tuple[str, str], tuple[Anomaly, Ruling, set[str], list[str]]]:
    """One decision per `(class, ruling instant)`, with its refs and evidence tasks merged.

    A class-scoped ruling closes every non-terminal window of its class, so two generations can stand under the same instant — they are one decision and get one application: refs and evidence tasks merged, one journal event, never a duplicate act for a shared task. Two generations under two *different* rulings are two decisions and stay apart.
    """
    grouped: dict[tuple[str, str], tuple[Anomaly, Ruling, set[str], list[str]]] = {}
    for anomaly in windows:
        ruling = anomaly.ruling
        if ruling is None or ruling.disposition is not disposition:
            continue
        entry = grouped.get((anomaly.class_key, ruling.ts))
        if entry is None:
            grouped[(anomaly.class_key, ruling.ts)] = (
                anomaly,
                ruling,
                set(covered_refs(anomaly, ruling.ts)),
                list(anomaly.evidence.tasks),
            )
        else:
            entry[2].update(covered_refs(anomaly, ruling.ts))
            entry[3].extend(
                task for task in anomaly.evidence.tasks if task not in entry[3]
            )
    return grouped


def _apply(
    workspace: Workspace,
    anomaly: Anomaly,
    ruling: Ruling,
    tasks: list[str],
    refs: frozenset[str],
    batch: InstanceBatch | None,
    applied: Applied,
    running: set[str],
    fleet: LiveFleet,
    lookup: dict[str, TaskObservation],
    unreadable: set[str],
    spawned: set[str],
    acted: Acted,
) -> None:
    """One class's application: act, then journal what actually landed."""
    key = anomaly.class_key
    remaining = unapplied(
        list(batch.instances) if batch is not None else [],
        key,
        ruling.ts,
        applied,
        refs,
    )
    by_task: dict[str, list[Instance]] = {}
    for instance in remaining:
        by_task.setdefault(instance.task, []).append(instance)

    requeued: list[dict[str, Any]] = []
    invalidated: list[dict[str, Any]] = []
    converged: list[str] = []
    deferred: list[dict[str, Any]] = []
    for identifier in tasks:
        targets = by_task.get(identifier, [])
        if not targets:
            # nothing left to act on. If nothing was ever recorded either, the
            # convergence itself is the news: without this witness the pass
            # check could never credit a warm recovery. But only an
            # *authoritative* empty census can say so -- when one of this
            # task's logs would not read, absence means blindness, and a
            # converged record here would be a false witness the pass check
            # trusts forever
            if applied.witness(key, ruling.ts, identifier) is None:
                if _blinded(lookup.get(identifier), unreadable):
                    steward_log(
                        workspace.log,
                        f"holding the converged record for {key} on {identifier}: "
                        f"a log would not read, and an empty census is not "
                        f"evidence while the read fails",
                    )
                else:
                    converged.append(identifier)
            continue
        if identifier in running:
            _warm(fleet, identifier, targets, requeued, deferred)
        elif identifier in spawned:
            # a worker for this task was spawned moments ago and may be opening
            # the log to resume it -- rewriting it now is the one race the
            # executor can create, and waiting a turn costs nothing
            deferred.extend(
                _deferral(target, "a worker was just spawned for it")
                for target in targets
            )
        else:
            _landed(
                workspace,
                lookup.get(identifier),
                anomaly,
                ruling,
                targets,
                invalidated,
                deferred,
            )

    if requeued or invalidated or converged:
        fields: dict[str, Any] = {
            "action": RULING_APPLIED,
            "class": key,
            "for": ruling.ts,
            "by": ruling.by,
        }
        if requeued:
            fields["requeued"] = requeued
        if invalidated:
            fields["invalidated"] = invalidated
        if converged:
            fields["converged"] = converged
        if deferred:
            # provenance only, never memory: deferral is recomputed next turn
            # as census-minus-applied
            fields["deferred"] = deferred
        append_event(workspace.journal, ACTION, **fields)
        acted.journalled = True
    elif deferred:
        reasons = "; ".join(
            f"{entry['id']}:{entry['epoch']} in {entry['task']} ({entry['why']})"
            for entry in deferred
        )
        steward_log(
            workspace.log,
            f"deferred applying the rerun ruling on {key}: {reasons}",
        )


def _warm(
    fleet: LiveFleet,
    identifier: str,
    targets: list[Instance],
    requeued: list[dict[str, Any]],
    deferred: list[dict[str, Any]],
) -> None:
    """Requeue a running task's ruled samples, one directive per target.

    `changed: true` and `changed: false` both book as applied — a no-op means the re-run is already coming, and deferring it would re-requeue the re-run's own later failure, which is an unruled re-run. Only an unreachable worker or a 409 defers, with no record, so the remainder retries next turn (landed by then, ordinarily, where the invalidation path collects it).
    """
    live = fleet.tasks.get(identifier)
    if live is None or live.unavailable is not None or not live.task_id:
        why = (
            f"the worker is not answering ({live.unavailable})"
            if live is not None and live.unavailable is not None
            else "the worker has not reported a task id"
        )
        deferred.extend(_deferral(target, why) for target in targets)
        return
    for target in targets:
        outcome = requeue_sample(live.task_id, target.sample_id, target.epoch)
        if isinstance(outcome, Unavailable):
            deferred.append(_deferral(target, f"{outcome.kind}: {outcome.detail}"))
        else:
            requeued.append(
                {"task": target.task, "id": target.sample_id, "epoch": target.epoch}
            )


def _landed(
    workspace: Workspace,
    observation: TaskObservation | None,
    anomaly: Anomaly,
    ruling: Ruling,
    targets: list[Instance],
    invalidated: list[dict[str, Any]],
    deferred: list[dict[str, Any]],
) -> None:
    """Invalidate a landed task's ruled samples, in its current attempt only.

    Instances sitting in a superseded attempt are booked as needing nothing — a later attempt already answered those samples, and re-opening a superseded log would re-run work the current one holds. Targets in the current attempt are invalidated by uuid (a `score:` class, whose instance is the whole log, invalidates every sample). Whether anything is already invalid is read **per sample**, never off the log's `invalidated` header — that flag says *some* sample was invalidated, and trusting it would book one class's ruling as applied on the strength of another's write. Every target already carrying `invalidation` is the crash-recovery record — the effect landed on an earlier turn whose journal append never did — and is booked without a write.
    """
    identifier = targets[0].task
    current = observation.current if observation is not None else None
    if current is None:
        deferred.extend(
            _deferral(target, "no current attempt to reopen") for target in targets
        )
        return
    superseded = [target for target in targets if target.location != current.location]
    if superseded:
        invalidated.append(
            {
                "task": identifier,
                "location": "",
                "uuids": [target.uuid for target in superseded if target.uuid],
                "note": "superseded — a later attempt already answered these samples",
            }
        )
    active = [target for target in targets if target.location == current.location]
    if not active:
        return
    uuids = [target.uuid for target in active if target.uuid]
    if not uuids and anomaly.kind != "score":
        # an error or limit instance with no recorded uuid cannot be targeted,
        # and "all" would re-run samples nobody ruled on
        deferred.extend(
            _deferral(target, "no sample uuid recorded") for target in active
        )
        return
    try:
        log = read_eval_log(current.location)
        already = {
            sample.uuid
            for sample in log.samples or []
            if sample.invalidation is not None
        }
        needed = (
            [uuid for uuid in uuids if uuid not in already]
            if uuids
            else (
                []
                if all(s.invalidation is not None for s in log.samples or [])
                else ["all"]
            )
        )
        if not needed:
            invalidated.append(
                {
                    "task": identifier,
                    "location": current.location,
                    "eval_id": current.eval_id,
                    "uuids": uuids,
                    "note": "found already invalidated",
                }
            )
            return
        write_eval_log(
            invalidate_samples(
                log,
                needed if uuids else "all",
                ProvenanceData(
                    author=ruling.by or "steward", reason=ruling.reason or None
                ),
            )
        )
    except ValueError as ex:
        # unknown uuids: the log moved under the census -- next turn's re-read
        # supplies the fresh membership
        message = f"the log refused the uuids ({ex})"
        steward_log(
            workspace.log,
            f"could not invalidate {current.location} for {anomaly.class_key}: "
            f"{message}",
        )
        deferred.extend(_deferral(target, message) for target in active)
        return
    invalidated.append(
        {
            "task": identifier,
            "location": current.location,
            "eval_id": current.eval_id,
            "uuids": uuids,
        }
    )


def _accept(
    workspace: Workspace,
    anomaly: Anomaly,
    ruling: Ruling,
    tasks: list[str],
    applied: Applied,
    running: set[str],
    lookup: dict[str, TaskObservation],
    spawned: set[str],
    acted: Acted,
) -> None:
    """Carry out one acceptance: mark the logs it covers `success`, and record that it landed.

    An acceptance says *this attempt is the result, with a caveat the report carries*. Steward's own machinery already honours that through the latch (`accepted_tasks`), but the log on disk still says `error`, and every downstream reader — `eval_set`, the viewer, `samples_df`, whoever opens the directory in six months — reads the wreckage rather than the decision. So the header is amended to agree with the operator who ruled, and the ruling travels inside the log as provenance.

    **Two signals say a task has already been accepted, and they answer different questions.** The journal record (`Applied.accepted_tasks`) is the *memory*: the only thing that can settle a partial application, a deferral or a re-ruling, and the only witness for a `limit:` or `score:` acceptance whose log was already `success` and needed no write at all. The log's own status is the *guard*: a crash between the effect and the journal append leaves the amendment landed and the record missing, and the next turn must find `success` and book it rather than swap a header a second time. This is `_landed`'s "found already invalidated" reasoning applied to a header field instead of a sample field.
    """
    key = anomaly.class_key
    remaining = [
        identifier
        for identifier in tasks
        if identifier not in applied.accepted_tasks(key, ruling.ts)
    ]
    accepted: list[dict[str, Any]] = []
    deferred: list[dict[str, Any]] = []
    for identifier in remaining:
        if identifier in running:
            # a header swap rewrites a zip's central directory in place, and
            # doing that to a file a live worker holds open is the one way this
            # executor could destroy a result rather than fail to change one.
            # The latch has already stopped the respawns, so the wait is
            # bounded by the worker's own exit
            deferred.append(_task_deferral(identifier, "a worker is running it"))
            continue
        if identifier in spawned:
            deferred.append(
                _task_deferral(identifier, "a worker was just spawned for it")
            )
            continue
        accepted.append(_flip(lookup.get(identifier), identifier, anomaly, ruling))

    if accepted:
        fields: dict[str, Any] = {
            "action": RULING_APPLIED,
            "class": key,
            "for": ruling.ts,
            "by": ruling.by,
            "accepted": accepted,
        }
        if deferred:
            # provenance only, never memory: the remainder is recomputed next
            # turn as evidence-tasks-minus-applied
            fields["deferred"] = deferred
        append_event(workspace.journal, ACTION, **fields)
        acted.journalled = True
    elif deferred:
        reasons = "; ".join(f"{entry['task']} ({entry['why']})" for entry in deferred)
        steward_log(
            workspace.log, f"deferred applying the acceptance on {key}: {reasons}"
        )


def _flip(
    observation: TaskObservation | None,
    identifier: str,
    anomaly: Anomaly,
    ruling: Ruling,
) -> dict[str, Any]:
    """Amend one landed log to say what was decided about it, where there is one to amend.

    Most outcomes write nothing and still book the task, because *the acceptance landed here* is true whether or not a byte moved: a class whose logs already succeeded (most `limit:` and `score:` acceptances) needs no mark, and re-examining it every turn for the life of the run is the cost of not recording it.

    **Only an acceptance of the log's own failure amends the log**, which is the same predicate the latch uses and no longer the asymmetry the design claimed. The old rule — every accepted kind, guarded by the log's status — rested on *a `limit:` or `score:` acceptance's log has already succeeded*, which is an assumption rather than a guarantee. A log holding operator-killed samples can also terminate with a scorer error, and accepting `limit:operator` then cleared a task failure nobody had ruled on: the halting error went into the acceptance metadata under a decision that was about something else, the header said `success`, and the task went on respawning because a `limit:` acceptance deliberately does not latch. So the gate is the class's own kind, and then the class itself — a task that now fails differently from the failure somebody accepted is the same mistake one level down.

    **A log still being written is accepted without being rewritten.** Upstream's in-place amendment drops `header.json` from the zip and writes a fresh one — and it will happily *create* one in a log whose header is still `_journal/start.json`, which is not editing a finished eval but manufacturing one, with `results` still `None`. The file would then claim `success` and still read as having no results to the very observation that wrote it. `task:vanished` is exactly this case, and the latch is what settles it.

    **Only the current attempt is ever touched.** Which log is current decides which numbers the run reports, so amending a superseded one would change the answer rather than record a decision about it.
    """
    current = observation.current if observation is not None else None
    if current is None:
        return {"task": identifier, "flipped": False, "note": "no log to accept"}

    if anomaly.kind != "task":
        return {
            "task": identifier,
            "location": current.location,
            "flipped": False,
            "note": "the log's own failure is not what was accepted",
        }

    # header only on both halves, and the write's flag is the one that matters:
    # a header-only read followed by a full write re-inits the recorder and
    # persists `samples or []` -- which, over this read, is nothing at all
    log = read_eval_log(current.location, header_only=True)
    if log.status == "success":
        return {
            "task": identifier,
            "location": current.location,
            "flipped": False,
            "note": "already success",
        }
    if log.status not in FLIPPABLE:
        return {
            "task": identifier,
            "location": current.location,
            "flipped": False,
            "note": "the log is still being written",
        }
    if log.error is not None:
        # **only where there is a halting error to erase.** A cancelled log
        # carries none, so there is nothing a mismatched class could cost; an
        # errored one carries the account of what stopped it, and clearing that
        # under a ruling about a different failure is this guard's whole point
        failure = task_error_class(log.error.message, log.error.traceback)
        if failure != anomaly.class_key:
            return {
                "task": identifier,
                "location": current.location,
                "flipped": False,
                "note": f"the log now fails as {failure}, not {anomaly.class_key}",
            }

    record: dict[str, Any] = {
        "class": anomaly.class_key,
        "generation": anomaly.generation,
        "ruling": ruling.ts,
        "by": ruling.by,
        "reason": ruling.reason,
        "effect": ruling.effect,
        "status_before": log.status,
    }
    if log.error is not None:
        # the halting error moves rather than being kept or dropped: left
        # standing under `success` it puts an error payload on a success row in
        # every listing and the viewer, a contradiction a reader cannot
        # resolve -- and deleting it would lose the only account of what
        # happened from the one file that outlives the workspace
        record["error_before"] = {
            "message": log.error.message,
            "traceback": log.error.traceback,
        }
    edited = edit_eval_log(
        log,
        [MetadataEdit(metadata_set={ACCEPTANCE_KEY: record})],
        ProvenanceData(
            author=ruling.by or "steward",
            reason=ruling.reason or None,
            metadata={"class": anomaly.class_key, "ruling": ruling.ts},
        ),
    )
    edited = edited.model_copy(update={"status": "success", "error": None})
    # the ETag is populated by a read from S3 and is a documented no-op
    # elsewhere, so one call site is a compare-and-swap remotely and
    # best-effort locally -- where the in-place swap is not atomic, accepted
    # because it touches only a landed log no worker holds and happens at most
    # once per (class, ruling, task) for the life of the run
    write_eval_log(
        edited, current.location, if_match_etag=edited.etag, header_only=True
    )
    return {
        "task": identifier,
        "location": current.location,
        "eval_id": current.eval_id,
        "from": record["status_before"],
        "flipped": True,
    }


def _task_deferral(identifier: str, why: str) -> dict[str, Any]:
    return {"task": identifier, "why": why}


def _blinded(observation: TaskObservation | None, unreadable: set[str]) -> bool:
    """Whether any of this task's logs failed to read this turn — its census is then unknown, never authoritative."""
    if observation is None or not unreadable:
        return False
    return any(
        attempt.location in unreadable
        for attempt in (observation.current, *observation.superseded)
        if attempt is not None
    )


def _deferral(target: Instance | Target, why: str) -> dict[str, Any]:
    return {
        "task": target.task,
        "id": target.sample_id,
        "epoch": target.epoch,
        "why": why,
    }


@dataclass(frozen=True)
class MarkCounts:
    """Where the samples one `exclude` or `zero` ruling covers stand, each counted once.

    **Written is a fact the journal records, never the absence of something to do.** A runner journals the uuid of every sample it wrote (`ruling_applied.edited`, `_marks`), under the ruling it wrote for. A sample is written when that record names it, and for no other reason: a sample this turn has no finding for is not thereby written. Counted over the refs the ruling covers (`fold.covered_refs`), which the journal holds, each placed by where its log is (`placement.placer`), so the count does not change when a log or a scan row stops being read.

    A sample with no uuid is in none of the counts: the runner addresses a sample by uuid and can write nothing for one without.

    One decision is a class and the instant of its ruling, as the executor applies it (`_grouped`), and both are fields here: every part of a turn's result is printed by `--json` as it stands, so a record names what it is about in fields of its own and nothing is keyed by a pair.
    """

    class_key: str
    """The class the decision is on."""

    ruled_at: str
    """The instant of the ruling, which tells two decisions on one class apart."""

    written: int = 0
    """Samples the journal records as written under this ruling, in the results or in a log this turn could not place."""

    unseen: dict[str, int] = field(default_factory=dict[str, int])
    """Of the written samples, those this turn could not place, counted per reason (`placement.Placed.unknown`), each reason worded to follow the count.

    The write happened and the journal says so, but the turn's totals are read from the logs, and a sample in a log the turn could not look into is in none of them. So the report entry of a decision with any of these says that the totals do not count them (`anomalies_md.written_phrase`), where it would otherwise say *written into the log* over totals that show nothing excluded.
    """

    waiting: int = 0
    """Samples in the results this turn, with no write recorded: the runner has not landed yet, or its log cannot take the write yet."""

    hidden: dict[str, int] = field(default_factory=dict[str, int])
    """Samples with no write recorded that this turn could not place, counted per reason (`placement.Placed.unknown`), each reason worded to follow the count.

    Their log has not been shown to have left the results, so the mark is still owed for them: the sample may be scored and unmarked in a log this turn could not look into.
    """

    gone: int = 0
    """Samples positively out of the results, written or not: in a log a later attempt replaced, in a log of a task the run no longer has, in a log in the archive, or in no log of a directory that reads in full. Nothing is owed for them, and the decision is no longer about them."""

    @property
    def owed(self) -> int:
        """Samples the ruling still has to be written for."""
        return self.waiting + sum(self.hidden.values())


@dataclass(frozen=True)
class Dispositions:
    """Per task, what each errored sample's class has been ruled — the reporting fold.

    Pure and shared: the markdown table's errored-cell split, `--json`, and the signoff gate all read it — the gate refusing while anything is `undecided`.
    """

    by_task: dict[str, dict[str, int]] = field(
        default_factory=dict[str, dict[str, int]]
    )
    """Task identifier to bucket counts, over `error:` instances — `rerunning`, `excluded`, `zeroed`, `scored`, `accepted`, `undecided`."""

    outcomes: dict[str, dict[str, int]] = field(
        default_factory=dict[str, dict[str, int]]
    )
    """Task identifier to the samples that did not take the normal course, counted per `OUTCOMES` cell — what `anomalies.md` tabulates per task. Over every sample-marked kind, one cell per sample row."""

    marks: tuple[MarkCounts, ...] = ()
    """Per `exclude` or `zero` decision, where the samples it covers stand, in the order of class and then ruling instant.

    Applied is a state (`_marks`): the journal's mark is the decision, the log's edit is its effect, and until the runner has landed the effect the numbers a reader sees are not the numbers the ruling describes. The caveat says *written* only for a decision with no sample owed, and the by-task counts keep following the journal — a decision is a decision whether or not its effect has landed yet.
    """

    owed: dict[str, str] = field(default_factory=dict[str, str])
    """Every sample an `exclude` or a `zero` is still to be written for, by uuid, with why this turn could not place it (`placement.Placed.unknown`), or empty for a sample that is in the results and waiting for the write.

    One entry per sample, over every decision: a sample that two decisions cover is owed once. The signoff gate refuses while this holds any sample, and names the reasons.
    """

    affected: dict[str, frozenset[str]] = field(
        default_factory=dict[str, frozenset[str]]
    )
    """Per class, the instances it left **in the data** — those in a current attempt, which is what a ruling's effect sentence is counting.

    **The number a window cannot supply.** `Evidence.count` is what the window absorbed, and a sample that failed, was re-run and failed again is two instances of one row: counting it composes *6 samples excluded from scoring* over three excluded samples, three lines above a denominator line that says three. Computed here because this is the one fold that already holds both the census and the current-attempt map, and read by `composed_effect` so that an operator's ruling and a policy's compose the same sentence from the same number.
    """

    def marked(self, mark: str, tasks: Iterable[str]) -> int:
        """Samples of these tasks that a ruling excluded (`excluded`) or zeroed (`zeroed`), one per sample row.

        Per task and summed by the caller's choice of tasks, because there is no one population every reader means: the "Scores are over n of m" note counts the run's own tasks, and says the marks in dynamic tasks apart (`_tend.render.marks_note`). Read off `outcomes`, where a marked row is in the cell of its strongest mark, so a row both excluded and zeroed counts once, as excluded.

        Args:
            mark: One of `MARKS`.
            tasks: The identifiers of the tasks to count over.
        """
        return sum(self.outcomes.get(task, {}).get(mark, 0) for task in tasks)


BUCKETS = {
    Disposition.RERUN: "rerunning",
    Disposition.EXCLUDE: "excluded",
    Disposition.ZERO: "zeroed",
    Disposition.SCORE: "scored",
    Disposition.ACCEPT: "accepted",
    # a dismissal accepted the data as it stands, with no mark to carry
    Disposition.DISMISS: "accepted",
}


def dispositions(
    batches: Sequence[InstanceBatch],
    anomalies: Anomalies,
    current: Mapping[str, str],
    reused: Mapping[str, frozenset[str]] = {},
    *,
    applied: Applied,
    sight: Sight,
) -> Dispositions:
    """Fold the census against the rulings in force.

    Only instances **in the results** are counted (`_evalset.instances.in_results`), so the split agrees with the errored cell beside it: the cell counts the current log's samples, and a superseded attempt's instances — still in the census for the routing's sake — are not part of the results being described.

    **`outcomes` is per sample row, never per instance**, which is what stops one row being counted twice in the exclusion and zero counts read off it (`Dispositions.marked`). A batch is a class, and one sample can be in two of them — a sample that errored and was flagged by a scanner, or one two scanners flagged — so summing over instances would report *4 samples excluded* over three rows and put that number three lines above a denominator that disagrees. `by_task` below is unaffected and stays per instance: it is the *errored* cell's split, and classification gives an errored sample exactly one `error:` class.

    Args:
        batches: Detection's full census.
        anomalies: The fold, post-policy — the rulings in force.
        current: Task identifier to its current attempt's log location.
        reused: Per resumed task, the sample uuids its current log holds.
        applied: The applied-rulings fold, the journal's record of which marks were written.
        sight: What this turn saw of every log in the directory (`detect.Detection.sight`), which places a ruled sample the census holds no finding for.

    Returns:
        Bucket counts per task over `error:` instances, the per-task outcome cells over every sample-marked kind, where each marking decision's samples stand, the samples still owed a write, and the samples each class left in the data.
    """
    by_task: dict[str, dict[str, int]] = {}
    outcome_of: dict[str, tuple[str, str]] = {}
    for batch in batches:
        # the totals are about rows in the results, so every kind a mark can
        # honestly be recorded against counts toward them — an excluded reward
        # hack is a sample excluded from scoring exactly as an excluded timeout
        # is. `SAMPLE_MARKED` rather than `SAMPLE_SHAPED`: a `scanerror:` class
        # has a sample behind every instance and nothing to exclude
        if batch.kind not in SAMPLE_MARKED:
            continue
        # per instance, the window that covers it decides -- an excluded
        # first generation must not read as undecided because a fresh second
        # one opened beside it. Coverage is `covered_refs` under the ruling in
        # force, so a re-run failure a *later* ruling answered takes that
        # ruling's bucket, while one still awaiting a fresh decision -- or an
        # instance no window has absorbed at all -- reads undecided: nothing
        # ruled has covered it
        by_ref: dict[str, str] = {}
        for window in anomalies.of_class(batch.class_key):
            covered = (
                covered_refs(window, window.ruling.ts)
                if window.ruling is not None
                else window.refs
            )
            for ref in covered:
                by_ref[ref] = _window_bucket(window)
        for instance in batch.instances:
            if not in_results(instance, current, reused):
                continue
            bucket = by_ref.get(instance.ref, "undecided")
            if batch.kind == "error":
                counts = by_task.setdefault(instance.task, {})
                counts[bucket] = counts.get(bucket, 0) + 1
            # one cell per sample row, the strongest outcome any of its
            # instances puts it in -- an errored sample a scan also flagged is
            # one row, and the ruling that moved it is what a reader is owed
            outcome = _outcome(batch.kind, bucket, instance)
            standing = outcome_of.get(instance.ref)
            if outcome is not None and (
                standing is None
                or OUTCOMES.index(outcome) < OUTCOMES.index(standing[1])
            ):
                outcome_of[instance.ref] = (instance.task, outcome)
    place = placer(batches, current, reused, sight)
    marks, owed, marked = _mark_counts(anomalies, applied, place)
    # a mark is on the sample, and the sample can be in the results with no
    # finding in the census: a scan row that is gone, or one that names a log
    # a retry replaced and that has since left the directory. Those rows are
    # counted from where the ruling's own refs place them
    for ref, (task, bucket) in marked.items():
        standing = outcome_of.get(ref)
        if standing is None or OUTCOMES.index(bucket) < OUTCOMES.index(standing[1]):
            outcome_of[ref] = (task, bucket)
    outcomes: dict[str, dict[str, int]] = {}
    for task, outcome in outcome_of.values():
        cells = outcomes.setdefault(task, {})
        cells[outcome] = cells.get(outcome, 0) + 1
    return Dispositions(
        by_task=by_task,
        marks=marks,
        owed=owed,
        affected=affected_refs(batches, current, reused),
        outcomes=outcomes,
    )


def _mark_counts(
    anomalies: Anomalies, applied: Applied, place: Placer
) -> tuple[tuple[MarkCounts, ...], dict[str, str], dict[str, tuple[str, str]]]:
    """Place every sample each marking decision covers: written (and, of those, unseen), waiting, hidden, or gone.

    Walked from the decisions and their refs, each sample placed by where its log is (`placement.placer`), so a ruled sample is counted whether or not this turn's census holds a finding for it.

    The decisions are the ones the executor applies (`_grouped` over the settled windows), so the counts and the runner agree about what one decision covers.

    Returns:
        The counts per decision, ordered by class and ruling instant; the samples still owed a write, by uuid, each with the reason it could not be placed (`Dispositions.owed`); and per ref of a sample placed in the results, its task and the bucket of the mark on it (`MARKS`).
    """
    counts: list[MarkCounts] = []
    owed: dict[str, str] = {}
    marked: dict[str, tuple[str, str]] = {}
    for disposition in MARKING:
        decisions = _grouped(anomalies.settled, disposition)
        for (key, ruled_at), (anomaly, _ruling, refs, tasks) in decisions.items():
            if anomaly.kind not in SAMPLE_MARKED:
                continue
            edited = applied.edited_uuids(key, ruled_at)
            written = waiting = gone = 0
            unseen: dict[str, int] = {}
            hidden: dict[str, int] = {}
            for ref in sorted(refs):
                if not (uuid := ref_uuid(ref)):
                    continue
                placed = place(anomaly.kind, ref, tasks)
                if placed.gone:
                    gone += 1
                    continue
                if placed.location:
                    standing = marked.get(ref)
                    bucket = BUCKETS[disposition]
                    if standing is None or MARKS.index(bucket) < MARKS.index(
                        standing[1]
                    ):
                        marked[ref] = (placed.task, bucket)
                if uuid in edited:
                    written += 1
                    if not placed.location:
                        unseen[placed.unknown] = unseen.get(placed.unknown, 0) + 1
                elif placed.location:
                    waiting += 1
                    # a sample one decision placed in the results is waiting,
                    # whatever reason another decision's ref gave for it
                    owed[uuid] = ""
                else:
                    hidden[placed.unknown] = hidden.get(placed.unknown, 0) + 1
                    owed.setdefault(uuid, placed.unknown)
            counts.append(
                MarkCounts(
                    class_key=key,
                    ruled_at=ruled_at,
                    written=written,
                    unseen=unseen,
                    waiting=waiting,
                    hidden=hidden,
                    gone=gone,
                )
            )
    counts.sort(key=lambda one: (one.class_key, one.ruled_at))
    return tuple(counts), owed, marked


MARKS = ("excluded", "zeroed")
"""The two buckets that move the scoring population, strongest first."""

OUTCOMES = ("excluded", "zeroed", "approver", "terminated", "scored_early", "errored")
"""The cell one sample row lands in when it did not take the normal course, strongest first.

`anomalies.md` opens on a table of these per task, and a row is counted once. A ruling that moved it out of the scoring population wins over whatever the sample did on its own; an operator ending a sample wins over the error inspect recorded to end it. A scan finding contributes only through such a ruling — a flagged sample the ruling kept, or dismissed, changed nothing about the data. Limits the definition set never appear: a sample stopped at its own `time_limit` took the course the eval laid out for it. `approver` is the operator-limit subset a tool-call approval guard ended — always scored, since the guard fires mid-run on work already under way — split out from the manual and bridge kills because it is expected machinery an operator settles wholesale, not case by case.

**Exclusion wins over zeroing**, and it is the only answer arithmetic admits: `marks_note` subtracts the exclusions from the denominator, so a row counted as both is a row simultaneously in and out of the population being scored. Once a decision has taken a row out of the scores there is nothing left for a second decision to zero, which makes the precedence a statement about the data rather than a tie-break. Two rulings this far apart are worth an operator's attention, and they get it where it belongs: both classes appear in `anomalies.md` with their own reasons, and the signature names both as exceptions. What is settled here is only what the one denominator line says.
"""

OPERATOR_INTERRUPT = "interrupted by operator"
"""What inspect writes into a sample an operator ended with `--action error`.

That action records a `RuntimeError` rather than a limit, deliberately upstream, so that the sample counts as errored rather than cancelled; here it is an error instance whose message is the only trace of the operator, and the phrase is inspect's own.
"""

APPROVER_TERMINATION = "approver"
"""The mark of a tool-call approval guard in an operator limit's reason.

Inspect records such a termination as `limit:operator` with a reason beginning `Tool call approver requested termination` (`inspect_ai/model/_call_tools.py`), so this substring separates a guard termination from a manual or bridge one. A stable inspect-generated string rather than operator free text, which is why keying the by-task column on it does not put the reason into the class key.
"""


def _outcome(kind: str, bucket: str, instance: Instance) -> str | None:
    """Where one instance puts its sample row in the by-task table, or `None` where it changed nothing."""
    if bucket in MARKS:
        return bucket
    if kind == "error":
        return "terminated" if OPERATOR_INTERRUPT in instance.message else "errored"
    if instance.class_key in (OPERATOR_LIMIT, dynamic_class(OPERATOR_LIMIT)):
        if APPROVER_TERMINATION in instance.message.lower():
            return "approver"
        return "scored_early" if instance.scored else "terminated"
    return None


def _window_bucket(window: Anomaly) -> str:
    """The disposition in force over one window's instances, as a report bucket."""
    if window.state is AnomalyState.RULED:
        return "rerunning"
    if window.open or window.ruling is None:
        return "undecided"
    return BUCKETS.get(window.ruling.disposition, "undecided")


__all__ = [
    "ACCEPTANCE_KEY",
    "BUCKETS",
    "Dispositions",
    "MarkCounts",
    "OUTCOMES",
    "accepted_tasks",
    "apply_rulings",
    "dispositions",
    "policy_rulings",
    "rerun_ruled",
]
