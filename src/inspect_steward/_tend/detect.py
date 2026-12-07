"""Detection: one turn's full anomaly census, composed from what the turn already read.

This is the projection half of step 23 — the `absorb` step (`_anomaly.fold`) diffs what this module returns against the journal, so `detect()` recomputes **everything observable** every turn, idempotently, and never writes. A `status` runs it and journals nothing; losing the cache re-derives the same census.

Six signatures, each read at the cheapest tier that can answer it:

- `error:{type}@{frame}` and `limit:operator` — sample-level, from `classed_instances`' summaries and single-sample reads (`_evalset.instances`). Every one of these read out of a dynamic task's log is in a class of its own, whose key ends in `:dynamic` (`error:{type}@{frame}:dynamic`, `limit:operator:dynamic`), because Steward cannot re-run or zero a sample of a dynamic task and a ruling applies to a whole class (`_evalset.classify.dynamic_class`).
- `task:error[:{type}@{frame}]` — a log that finished `status="error"`, classed from the header's own error, no new read.
- `task:vanished` — a started log whose worker is gone. The log's contents do not discriminate an OOM from a lost host, so the class does not pretend to.
- `task:no-log[-exit:{type}@{frame}]` — a departed worker that left no log at all. The only evidence is its output tail, so the tail is what classes it (the exit-status sentry was considered and rejected: tail-only, no spawn changes).
- `score:zero:{name}:{digest}` — a COMPLETE task whose headline is exactly zero over enough samples, confirmed by the one summaries read its log already got. Narrow by design: headline `0.0`, at least `UNIFORM_ZERO_MIN` samples, and every score converting to zero — a cancellation artifact or a legitimately hard task does not trip it.
- `scan:{scanner}[:{label}]` — a sample a **boolean** scanner flagged, read off the folded scan rows (`_scan.findings`). The one signature this module does not compose itself: the rows carry the whole of an instance's identity, so the reading is `_scan`'s and only the composition is here.

Orphaned tasks are skipped whole — their logs are leaving, not failing — and cancelled logs contribute no task signature, because cancellation is somebody's decision already.

**A dynamic task's log that its eval left unfinished is abandoned, and an abandoned log is settled.** A dynamic task is never relaunched, and a resumed creator adds a fresh dynamic task with an identifier of its own, so a dynamic task's log whose worker died stays `status="started"` for good: nothing writes it again and no later attempt replaces it. Its samples are therefore read like a finished log's (`_abandoned`), where a manifest task's unfinished log is left unread because the resumed attempt re-runs what failed in it. What an abandoned log cannot take is a mark: Steward never rewrites an unfinished log, so an `exclude` or a `zero` is refused for its samples, and one ruled before the worker died is handed back for a fresh decision (`_anomaly.fold.absorb`).

**The census says what it read, and `Sight` says what it did not.** A sample missing from the census is in one of two states that must not be confused: positively not in the results (its log was superseded, was archived, or was read whole without it), or not looked at this turn (its log is unfinished, is not known to belong to the run, or would not read). Whatever counts a ruled sample as dealt with has to tell the two apart, so detection returns the second set with its reasons (`Detection.sight`) and never leaves a reader to infer it from an instance being absent.
"""

from collections.abc import Set
from dataclasses import dataclass, field, replace
from pathlib import Path

from .._anomaly.fold import TaskHealth
from .._evalset.classify import (
    MESSAGE_CAP,
    VANISHED,
    cancelled,
    dynamic_class,
    kind_of,
    no_log_class,
    parse_error,
    substrate,
    task_error_class,
    zero_class,
)
from .._evalset.instances import (
    SCAN_SHAPED,
    ClassedCache,
    Instance,
    InstanceBatch,
    SampleCounts,
    classed_instances,
)
from .._evalset.observe import (
    LogAttempt,
    ObservedLogs,
    ObservedTasks,
    RunMatch,
    TaskState,
    UnreadableLog,
)
from .._scan.findings import log_key
from .._schedule.reconcile import InFlight
from .._util.jsonl import unix_time
from .._worker import TAIL_BYTES
from .._worker import tail as read_tail
from .._worker.live import LiveFleet
from .memory import MemoryPoint

UNIFORM_ZERO_MIN = 10
"""Samples a log must hold before a zero headline is worth confirming. Below this, one task of a handful of hard samples trips the detector more often than a broken grader does."""


@dataclass(frozen=True)
class Sight:
    """What one turn did not look at: the samples its census is silent about without having read them.

    The other half of the census. An instance in a batch says where a sample is. A sample in no batch is either positively not in the run's results, or in a log this turn did not read whole, and `hidden` says which. A reader that treats every missing sample as gone reports a ruled sample as dealt with whenever its log happens not to be read: an unfinished log, a dynamic task's log whose tie to the run is undetermined, a log whose summaries would not read, or scan results that would not read.
    """

    unseen: dict[str, str] = field(default_factory=dict[str, str])
    """Per eval id, why the samples of that log are not all in the census although the log may hold results: one entry for the current log of each task that is not an orphan, where that log was not read whole this turn. Worded to follow a count of samples (`in a log that has not finished (NAME)`)."""

    evals: frozenset[str] = frozenset()
    """The eval id of every log in the directory whose header read."""

    blind: tuple[str, ...] = ()
    """The files in the directory whose header would not read, by name. Any of them may be the log of an eval id that `evals` does not hold."""

    scans_unread: bool = False
    """Whether this run's scan results would not read this turn, which leaves every scan finding out of the census."""

    def hidden(self, kind: str, eval_id: str) -> str | None:
        """Why this turn cannot say whether a sample the census does not hold is in the run's results, or `None` where it can say the sample is not.

        `None` is a positive answer, reached three ways: the log is in the directory and is not its task's current log or its task is an orphan, the log was read whole and the sample is not in it, or every file in the directory read and none is the sample's log.

        Args:
            kind: The kind of the class the sample was absorbed under, which says whether its instance comes from a log read or from a scan row.
            eval_id: The eval id of the sample's log (`_evalset.instances.ref_eval`).

        Returns:
            The reason, worded to follow a count of samples, or `None`.
        """
        if kind in SCAN_SHAPED and self.scans_unread:
            return "found by a scan whose results would not read"
        if (why := self.unseen.get(eval_id)) is not None:
            return why
        if self.blind and eval_id not in self.evals:
            return (
                f"in no log that could be read, while {', '.join(self.blind)} "
                f"cannot be read"
            )
        return None


@dataclass(frozen=True)
class Detection:
    """The census: every instance of every class observed this turn."""

    batches: list[InstanceBatch]
    """One batch per class, sorted by class key."""

    unreadable: list[UnreadableLog]
    """Settled logs whose summaries would not read — real damage, merged into the existing unreadable item path by the turn."""

    abandoned: frozenset[str]
    """Locations of the dynamic tasks' logs that their eval left unfinished (`_abandoned`). Their samples are in the census, and no mark can be written into them."""

    abandoned_samples: dict[str, SampleCounts]
    """Per abandoned log, the samples it holds, counted by the read that classed them. An unfinished log's header has no counts, so these are what its row and the dynamic totals show. An abandoned log whose samples would not read has no entry."""

    sight: Sight
    """What this census did not look at (`Sight`)."""

    @property
    def stranded(self) -> dict[str, dict[str, str]]:
        """Per class, the samples in an abandoned log: each one's ref, to the task whose log it is.

        By ref and not by class, because what refuses an `exclude` or a `zero` is a sample the ruling would cover being in a log nothing can be written into (`_anomaly.fold.unwritable_tasks`). A class key outlives its windows, and a sample that an earlier window of the class already settled must not refuse a mark for a later window that does not hold it.
        """
        refs: dict[str, dict[str, str]] = {}
        for batch in self.batches:
            for instance in batch.instances:
                if instance.location in self.abandoned:
                    refs.setdefault(batch.class_key, {})[instance.ref] = instance.task
        return refs


def detect(
    observed: ObservedTasks,
    logs: ObservedLogs,
    inflight: InFlight,
    fleet: LiveFleet,
    *,
    workers_dir: Path,
    cache: ClassedCache,
    findings: list[Instance] | None = None,
    findings_unread: bool = False,
    memory_before: MemoryPoint | None = None,
) -> Detection:
    """Compose the turn's anomaly census.

    Args:
        observed: The manifest read against the log directory — what says which identifiers are the run's own and which tasks stand complete.
        logs: The directory, as observation read it.
        inflight: The worker record — running workers gate `task:vanished`, departed ones are `task:no-log` candidates.
        fleet: The live fleet — its per-task error counts are the gate that keeps a healthy running log unread.
        workers_dir: `.steward/workers/`, where a departed worker's output tail lives.
        cache: What previous turns classified. Filled in as this turn reads; the caller prunes and writes it back on execute.
        findings: Flagged samples read off the folded scan rows (`_scan.findings.scan_findings`), or `None` for a run that scans nothing. Composed by the caller because the read needs the scan directory, which is the manifest's to name and not this module's to resolve.
        findings_unread: Whether some of this run's scan results would not read, so that `findings` is not every flagged sample. Never true for a run that scans nothing.
        memory_before: The host's memory as the previous tend recorded it, or `None` where none did. A worker that died without a traceback is classed the same either way; the reading rides in the evidence, because an OOM kill is the one death that leaves nothing else behind, and the number that explains it was visible a turn earlier.

    Returns:
        One batch per class, and what could not be read.
    """
    tracked = _tracked(observed, logs)
    abandoned = _abandoned(observed, inflight, fleet)
    classed = classed_instances(
        tracked,
        errored_running=_errored_running(tracked, fleet),
        cache=cache,
        abandoned=abandoned,
    )

    dynamic_tasks = {
        task.identifier for task in observed.tasks if task.state is TaskState.DYNAMIC
    }
    instances = [
        replace(instance, class_key=dynamic_class(instance.class_key))
        if instance.task in dynamic_tasks
        else instance
        for instance in classed.instances
    ]
    # every class read out of a dynamic task's log, and no other class: no
    # other signature below is composed for a dynamic task
    dynamic = {
        instance.class_key for instance in instances if instance.task in dynamic_tasks
    }
    context = _memory_context(memory_before)
    instances.extend(
        _task_failures(
            _tracked(observed, logs, include_dynamic=False), inflight, context
        )
    )
    instances.extend(
        _departed_without_logs(observed, logs, inflight, workers_dir, context)
    )
    instances.extend(_uniform_zeros(observed, classed.zero))
    instances.extend(findings or [])

    return Detection(
        batches=_batched(instances, dynamic),
        unreadable=classed.unreadable,
        abandoned=abandoned,
        abandoned_samples={
            location: classed.samples[location]
            for location in abandoned
            if location in classed.samples
        },
        sight=_sight(observed, logs, classed.whole, scans_unread=findings_unread),
    )


def _abandoned(
    observed: ObservedTasks, inflight: InFlight, fleet: LiveFleet
) -> frozenset[str]:
    """Locations of the dynamic tasks' logs that their eval left unfinished.

    A dynamic task's log is written by the `eval()` call its creator runs in, and by nothing else. So an unfinished one is abandoned unless there is positive evidence that the process in that call is alive (`_being_written`). Without that evidence it is abandoned at once, on the first tend after its worker is gone, and it stays abandoned whatever is spawned afterwards: a respawned worker is a new process in a new call, and adds a dynamic task with a new identifier and a log of its own.

    Judged per log, from the logs of that log's own `eval()` call (`TaskObservation.call_logs`), so a file elsewhere in the directory that cannot be read changes nothing here. Only a log that is known to belong to the run is judged (`TaskObservation.run_dynamic`): one kept because the log it belongs with may be the unreadable one has no log of a manifest task to judge it by, and its samples are not in the census either way (`_tracked`).
    """
    return frozenset(
        attempt.location
        for task in observed.tasks
        if task.run_dynamic
        for attempt in task.attempts
        if attempt.status == "started"
        and not _being_written(attempt, task.call_logs, inflight, fleet)
    )


def _being_written(
    attempt: LogAttempt,
    creators: tuple[LogAttempt, ...],
    inflight: InFlight,
    fleet: LiveFleet,
) -> bool:
    """Whether there is evidence that the process that writes a dynamic task's log is alive.

    Either of two facts is evidence. A live worker reported a row for the task this turn: a row is matched to a task by the log it names (`_worker.live`), and no worker is ever given a dynamic task, so the row can only be the task's own. Or a running worker can be the process that made the log's `eval()` call: it was given the task of one of the log's creator logs from that call, and that creator log was not created before the worker was spawned. A process writes only logs created after it was spawned, so a worker respawned for the creator is not evidence for the logs of the call that died, however long it takes to write a log of its own.

    A worker whose spawn instant is not known (`RunningWorker.started` empty: the in-flight record was lost) counts as able to have written any log of its tasks, so a log is held back from being abandoned for as long as that worker runs and no longer.
    """
    live = fleet.tasks.get(attempt.identifier)
    if live is not None and live.unavailable is None:
        return True
    return any(
        creator.identifier in worker.identifiers
        and not _created_before(creator, worker.started)
        for creator in creators
        if creator.run_id == attempt.run_id
        for worker in inflight.running
    )


def _created_before(attempt: LogAttempt, spawned: str) -> bool:
    """Whether a log was created before a spawn began, which is `False` where either instant cannot be read.

    Compared to the second: a log's `created` is written to the second and the in-flight record's instant to the millisecond, so a log created in the second its worker was spawned in must not read as older than the worker.
    """
    created, began = unix_time(attempt.created), unix_time(spawned)
    return created is not None and began is not None and created < int(began)


def _sight(
    observed: ObservedTasks, logs: ObservedLogs, whole: Set[str], *, scans_unread: bool
) -> Sight:
    """What this turn's sample-level census did not look at, and why.

    One entry per task that is not an orphan, for its current log, where that log's samples were not read whole. The current log is the only one whose samples are results, and an orphan's log is leaving the run, so a sample in any other log is positively not in the results and has no entry.

    Args:
        observed: The manifest read against the directory, which says what each task is and which of its logs is current.
        logs: The directory, whose unreadable files may each be a log no header here names.
        whole: Locations of the logs whose every sample was classified (`ClassedLogs.whole`).
        scans_unread: Whether some of this run's scan results would not read.
    """
    unseen: dict[str, str] = {}
    for task in observed.tasks:
        current = task.current
        if current is None or task.state is TaskState.ORPHANED:
            continue
        name = log_key(current.location)
        if task.state is TaskState.DYNAMIC and task.run_match is not RunMatch.MATCHED:
            unseen[current.eval_id] = (
                f"in a log that is not known to belong to the run while a log in "
                f"the directory cannot be read ({name})"
            )
        elif current.location not in whole:
            unseen[current.eval_id] = (
                f"in a log that has not finished ({name})"
                if current.status == "started"
                else f"in a log whose samples would not read ({name})"
            )
    return Sight(
        unseen=unseen,
        evals=frozenset(
            attempt.eval_id for task in observed.tasks for attempt in task.attempts
        ),
        blind=tuple(log_key(entry.location) for entry in logs.unreadable),
        scans_unread=scans_unread,
    )


def scan_attempts(observed: ObservedTasks, logs: ObservedLogs) -> dict[str, LogAttempt]:
    """The run's log attempts keyed the way a scan row names them (`_scan.findings.log_key`).

    Narrowed through the same `_tracked` every other signature is narrowed through, so a row belonging to an orphan finds nothing here and is dropped — the exclusion arrived at through the join rather than through a second predicate that could come to disagree with the first. A dynamic task's rows are dropped the same way: its samples are not part of the run's results, so a finding on one has nothing to mark or re-run.

    **Every attempt, superseded ones included**, which is what `classed_instances` does with a superseded log's errored samples and what `_task_failures` does with its header. The census is the run's whole failure history and the narrowing to *what is in the results* happens exactly once, at the reporting layer (`rulings.affected_refs`) — so a finding on an attempt a re-run replaced still asks for a ruling, exactly as that attempt's errors do, and neither is counted into the denominators.
    """
    return {
        log_key(attempt.location): attempt
        for attempts in _tracked(
            observed, logs, include_dynamic=False
        ).attempts.values()
        for attempt in attempts
    }


def task_health(observed: ObservedTasks) -> dict[str, TaskHealth]:
    """Per task, whether it stands recovered — what resolution detection consumes.

    A task with an unreadable log is not recovered, whatever its headers say: the census is blind to whatever that log holds, and both pass branches trust the census's silence — the landed one that a new attempt carried no fresh failures, the warm one that nothing of the ruled population is left unapplied. A recovery the fold cannot verify waits for the read; the `unreadable` item is already saying why.
    """
    unreadable = {entry.location for entry in observed.unreadable}
    health: dict[str, TaskHealth] = {}
    for task in observed.tasks:
        if task.task is None:
            continue
        complete = task.state is TaskState.COMPLETE and not any(
            attempt.location in unreadable
            for attempt in (task.current, *task.superseded)
            if attempt is not None
        )
        health[task.identifier] = TaskHealth(
            complete=complete,
            settled=task.current.created
            if complete and task.current is not None
            else "",
        )
    return health


def _tracked(
    observed: ObservedTasks, logs: ObservedLogs, *, include_dynamic: bool = True
) -> ObservedLogs:
    """The directory narrowed to the run's own identifiers.

    An orphan's logs are on their way to the archive; classifying their failures would open windows nothing can ever resolve. The same goes for a dynamic task's log that is kept only because a log in the directory could not be read (`RunMatch.UNDETERMINED`): it is not known to belong to the run, and once the directory reads cleanly it may be an orphan.

    Args:
        observed: The manifest read against the directory, which says what each identifier is.
        logs: The directory.
        include_dynamic: Whether to keep the logs of dynamic tasks. They are kept for reading errored samples. They are dropped for task-level failures and scan findings: a dynamic task is started by its creator and Steward cannot relaunch it, so only the creator's failure is reported, and a dynamic task's samples are not part of the run's results.
    """
    dropped = {
        task.identifier
        for task in observed.tasks
        if task.state is TaskState.ORPHANED
        or (
            task.state is TaskState.DYNAMIC
            and (not include_dynamic or task.run_match is not RunMatch.MATCHED)
        )
    }
    if not dropped:
        return logs
    return ObservedLogs(
        log_dir=logs.log_dir,
        attempts={
            identifier: attempts
            for identifier, attempts in logs.attempts.items()
            if identifier not in dropped
        },
        unreadable=logs.unreadable,
    )


def _errored_running(logs: ObservedLogs, fleet: LiveFleet) -> set[str]:
    """Running logs worth a summaries read: their own worker says errors exist."""
    gated: set[str] = set()
    for identifier, attempts in logs.attempts.items():
        live = fleet.tasks.get(identifier)
        if live is None or live.unavailable is not None or live.samples.errored <= 0:
            continue
        gated.update(
            attempt.location for attempt in attempts if attempt.status == "started"
        )
    return gated


def _memory_context(before: MemoryPoint | None) -> str:
    """The evidence clause a traceback-less death carries, or nothing where no turn read the host.

    Display only and never in the class key: the reading says what the host looked like, not what killed the worker, and the class does not pretend to know (module docstring, `task:vanished`).
    """
    if before is None or before.total <= 0:
        return ""
    fraction = before.headroom / before.total
    return f" · host memory headroom was {fraction:.0%} at the previous tend"


def _task_failures(
    logs: ObservedLogs, inflight: InFlight, context: str = ""
) -> list[Instance]:
    """`task:error` for halted logs, `task:vanished` for abandoned ones."""
    running = inflight.running_identifiers
    instances: list[Instance] = []
    for identifier, attempts in logs.attempts.items():
        for attempt in attempts:
            if attempt.status == "error" and not cancelled(attempt.error):
                parsed = parse_error(attempt.error, attempt.error_traceback)
                instances.append(
                    _task_instance(
                        identifier,
                        attempt,
                        class_key=task_error_class(
                            attempt.error, attempt.error_traceback
                        ),
                        message=(attempt.error or "")[:MESSAGE_CAP],
                        flagged=substrate(parsed, attempt.error),
                    )
                )
            elif attempt.status == "started" and identifier not in running:
                instances.append(
                    _task_instance(
                        identifier,
                        attempt,
                        class_key=VANISHED,
                        message="the log is mid-write and its worker is gone" + context,
                        flagged=False,
                    )
                )
    return instances


def _task_instance(
    identifier: str,
    attempt: LogAttempt,
    *,
    class_key: str,
    message: str,
    flagged: bool,
) -> Instance:
    return Instance(
        class_key=class_key,
        ref=f"{identifier}@{attempt.eval_id}",
        task=identifier,
        location=attempt.location,
        message=message,
        attempt_created=attempt.created,
        substrate=flagged,
        eval_id=attempt.eval_id,
    )


def _departed_without_logs(
    observed: ObservedTasks,
    logs: ObservedLogs,
    inflight: InFlight,
    workers_dir: Path,
    context: str = "",
) -> list[Instance]:
    """`task:no-log` — a worker died and its task has no log at all to say why.

    The bar is deliberately *any* attempt, not an attempt newer than the spawn: a resumed worker continues a log whose `created` predates it, so a newer-than test would report the same death twice — once as `vanished` off the log, once here off the tail. Where a log exists, whatever its age, the log is the evidence and the error/vanished signatures carry it; only a task with nothing in the directory has the worker's output tail as its whole story. Orphans never reach here — a departed worker's identifiers come from the manifest that launched it.
    """
    orphaned = {
        task.identifier for task in observed.tasks if task.state is TaskState.ORPHANED
    }
    instances: list[Instance] = []
    for worker in inflight.departed:
        tail: str | None = None
        flagged = False
        for identifier in worker.identifiers:
            if identifier in orphaned or logs.attempts.get(identifier):
                continue
            if tail is None:
                tail = read_tail(workers_dir / f"{worker.worker}.log")
                # the whole tail as the message, deliberately: an ENOSPC or a
                # credentials failure printed anywhere in a dying worker's last
                # 4KB is the substrate whatever raised it
                flagged = substrate(parse_error(None, tail), tail)
            instances.append(
                Instance(
                    class_key=no_log_class(tail),
                    ref=f"{identifier}@{worker.worker}",
                    task=identifier,
                    message=(tail[-MESSAGE_CAP:] if tail else "no output at all")
                    + context,
                    attempt_created=worker.started,
                    substrate=flagged,
                )
            )
    return instances


def _uniform_zeros(observed: ObservedTasks, zero: dict[str, bool]) -> list[Instance]:
    """`score:zero` — a completed task whose every score converts to zero."""
    instances: list[Instance] = []
    for task in observed.tasks:
        attempt = task.current
        if (
            task.task is None
            or task.state is not TaskState.COMPLETE
            or attempt is None
            or attempt.headline != 0.0
            or attempt.total_samples < UNIFORM_ZERO_MIN
            or not zero.get(attempt.location, False)
        ):
            continue
        instances.append(
            Instance(
                class_key=zero_class(task.key, task.identifier),
                ref=f"{task.identifier}@{attempt.eval_id}",
                task=task.identifier,
                location=attempt.location,
                message=(
                    f"headline {attempt.headline_name or 'metric'} is 0.0 and every "
                    f"score in {attempt.total_samples} samples converts to zero"
                ),
                attempt_created=attempt.created,
                eval_id=attempt.eval_id,
            )
        )
    return instances


def _batched(instances: list[Instance], dynamic: Set[str]) -> list[InstanceBatch]:
    """One batch per class. `dynamic` holds the keys of the classes of dynamic tasks' samples."""
    grouped: dict[str, list[Instance]] = {}
    for instance in instances:
        grouped.setdefault(instance.class_key, []).append(instance)
    return [
        InstanceBatch(
            class_key=class_key,
            kind=kind_of(class_key),
            # eager by design: one substrate-flagged instance colours the class
            substrate=any(instance.substrate for instance in listed),
            instances=tuple(listed),
            dynamic=class_key in dynamic,
        )
        for class_key, listed in sorted(grouped.items())
    ]


__all__ = [
    "TAIL_BYTES",
    "UNIFORM_ZERO_MIN",
    "Detection",
    "Sight",
    "detect",
    "scan_attempts",
    "task_health",
]
