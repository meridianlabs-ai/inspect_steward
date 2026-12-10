"""Leaving `logs/` holding exactly what the attestation covers.

**The argument for curating here is not tidiness, it is that this is the only moment "superseded" is unambiguous** (workflow.md §13.1). Mid-run the answer flickers: a log may be superseded by an attempt still in flight, the newest log by timestamp may be incomplete while an older one finished, and a re-run authorized at 11pm may itself fail and leave its predecessor as the current result after all. Signoff is the point where every task has settled and the gate has pinned a manifest digest, so *the signed set* is exactly definable — and it is definable at no other time.

**Steward never deletes an eval log**, so this is a move into `logs-archive/` and nothing else (`_evalset.archive`). Reversible, journalled with its reason, and visible in a sibling directory rather than merely promised.
"""

from dataclasses import dataclass

from .._evalset.archive import archive_log
from .._evalset.observe import (
    LogAttempt,
    ObservedTasks,
    TaskObservation,
    TaskState,
)


@dataclass(frozen=True)
class Superseded:
    """One log the signature does not cover, and the task it belonged to."""

    location: str
    identifier: str
    key: str
    """The task's display key, for a message an operator reads."""


@dataclass(frozen=True)
class Curated:
    """What curation moved, and what would not move."""

    moved: list[tuple[Superseded, str]]
    """Each archived log, with where it now is."""

    failures: list[str]
    """Moves that did not happen, one sentence each."""


def plan(observed: ObservedTasks) -> list[Superseded]:
    """Every attempt a live task has superseded, oldest first.

    **The rule is *not current*, never *the status looks bad*.** A task latched short by an acceptance has a current log whose status is `error`, and that log is the result the attestation covers — with a caveat in `anomalies.md`. Choosing on status would archive the evidence for the exception the signature just recorded.

    **An orphan is the exception, and its every attempt goes — the current one included.** Nothing belonging to an identifier the definition no longer names belongs in the directory a signature covers. A tend ordinarily archives those the moment it meets them (`_schedule.reconcile._archiving`), leaving nothing here to find; but a **paused** run makes no changes to itself, so reconcile archives nothing while the pause stands, and signoff permits a paused run to be signed. Between them that left orphan results sitting in `logs/` under a signature that does not cover them, the timer disarmed, and no turn ever coming to tidy up. So this takes whatever is left rather than assuming the other half ran — and the two cannot fight over a file, because the claim is held across both.

    **A superseded attempt stays if a dynamic task's log that belongs to the run was written with it.** A dynamic task's log is kept with the run because a manifest task's log was written by the same `eval()` call (`TaskObservation.call_logs`). Its samples are not copied into any later attempt, so it has to stay in the signed directory, and it only stays `DYNAMIC` while that manifest log is there too. Archiving the superseded attempt would turn the dynamic task's log into an orphan, and the next tend would archive it after the signature was recorded. An attempt kept this way is still superseded and is not one of the run's results: signoff withdraws it from a log store that holds it (`kept_superseded`) and leaves its samples out of the coverage it records.

    **A dynamic task's log that is not known to belong to the run goes.** While a log in the directory cannot be read, a tend keeps every dynamic task's log that no manifest task's log was read for, because the unreadable log may be the one it belongs with (`RunMatch.UNDETERMINED`), and a tend never archives on a read that failed. A signature is where that wait ends. The gate refuses while an unreadable log is unacknowledged, so by the time this runs an operator has accepted every such log as unreadable and the signature says its numbers are over what could be read. A dynamic task's log that nothing readable ties to the run is then outside what is signed, like an orphan's, and it is moved out of the directory the signature covers. The next launch brings it back if a log it was written with is in the directory by then.

    **Every log of a dynamic task that does belong to the run stays.** Superseded means a later attempt replaced an earlier one, and that never happens to a dynamic task: it is never retried, and a resumed creator adds a fresh dynamic task under an identifier of its own. Two logs under one dynamic identifier are therefore two copies of the one log its eval wrote, taken at different moments, which is what a move that met the file while it was being written, or one interrupted between its copy and its delete, leaves behind. An observation takes the most complete copy for the task's log (`ObservedLogs.current`), but what the other holds is not checked against it, so neither is moved out of the directory the signature covers.

    Pure — no filesystem, no clock.

    Args:
        observed: The manifest read against the log directory, as the gate's turn saw it.

    Returns:
        The logs to move, in the order they were created.
    """
    kept = _kept_with_dynamic(observed)
    return [
        Superseded(location=attempt.location, identifier=task.identifier, key=task.key)
        for task in observed.tasks
        for attempt in sorted(_leaving(task, kept), key=lambda attempt: attempt.created)
    ]


def kept_superseded(observed: ObservedTasks) -> list[str]:
    """The superseded attempts of manifest tasks that `plan` leaves in the directory because a dynamic task's log was written with them.

    The part of what a later attempt replaced that curation does not move. Signoff owes these what it owes a superseded attempt it archives: a log store that holds one has to stop handing it out (`sign._withdraw_kept`).

    Pure — no filesystem, no clock.

    Args:
        observed: The manifest read against the log directory, as the gate's turn saw it.

    Returns:
        Their locations, in manifest order.
    """
    kept = _kept_with_dynamic(observed)
    return [
        attempt.location
        for task in observed.counted
        for attempt in task.superseded
        if attempt.location in kept
    ]


def _kept_with_dynamic(observed: ObservedTasks) -> set[str]:
    """Locations of the logs that stay because a dynamic task's log that belongs to the run was written with them."""
    return {
        log.location
        for task in observed.tasks
        if task.run_dynamic
        for log in task.call_logs
    }


def _leaving(task: TaskObservation, kept: set[str]) -> list[LogAttempt]:
    """The attempts of one task that do not belong in the signed directory.

    Args:
        task: The task.
        kept: Locations of the logs that stay because a dynamic task's log goes with them.
    """
    if task.state is TaskState.ORPHANED:
        return task.attempts
    if task.state is TaskState.DYNAMIC:
        return [] if task.run_dynamic else task.attempts
    return [attempt for attempt in task.superseded if attempt.location not in kept]


def curate(superseded: list[Superseded], log_dir: str) -> Curated:
    """Move each superseded attempt into the archive.

    **A move that fails is reported and does not fail the signature.** The signature is the operator's act; a filesystem that would not cooperate must not unmake a decision they already made, and a log that could not be archived is still a log — the direction this design fails in everywhere. The next signoff tries again.

    Args:
        superseded: What `plan` selected.
        log_dir: The run's log directory, which the archive is derived from.

    Returns:
        What moved and what did not.
    """
    moved: list[tuple[Superseded, str]] = []
    failures: list[str] = []
    for log in superseded:
        try:
            moved.append((log, archive_log(log.location, log_dir)))
        except OSError as ex:
            failures.append(f"{log.location} could not be archived: {ex}")
    return Curated(moved=moved, failures=failures)
