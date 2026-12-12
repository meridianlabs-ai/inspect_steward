"""How much of what landed was actually scanned.

**The number a scan finding cannot supply.** A census of what the scanners flagged says nothing about what they *reached*, and the two failures it cannot tell apart are the ones that matter: a run where every scanner answered and found nothing, and a run where the scanners never ran. Both produce an empty findings list, and a signature taken over the second says *nothing was flagged* about transcripts nothing ever looked at.

**Recorded rows against landed samples**, in the design's own words (scheduling.md §4.2) — and a row counts as recorded once *every* scanner has answered for its transcript, which is upstream's own resume predicate rather than a rule invented here: a sample two of three scanners reached is a sample the third will be sent back for. An **errored** row still counts. A scanner that threw is its own anomaly class (`scanerror:`), and counting it here as well would report one failure twice in two places that disagree about what to do with it.

**Counted by sample uuid, over the run's results.** A task's coverage is: of the sample uuids its current log holds, how many each scanner has a row for. The log a row names is not a stable key. A retry writes a new log that carries the samples that already succeeded under their original uuids, while their scan rows still name the earlier file, and a signoff then archives that file: counting rows by the log they name undercounts by the whole reused population, and summing across a task's logs overcounts by the attempts that were replaced. Only the run's own tasks are counted (`ObservedTasks.counted`), so a row about a sample of a dynamic task, or of a superseded attempt that the current log does not carry, adds nothing. The uuids of a finished log are kept by the one read that classifies it (`_evalset.instances.ClassedLog.uuids`), so the count costs a tend no read of its own (`_tend.turn.reused_samples`).
"""

from collections.abc import Collection, Mapping, Set
from dataclasses import dataclass, field

from .._evalset.observe import ObservedTasks


@dataclass(frozen=True)
class TaskCoverage:
    """One task's transcripts scanned against its samples landed."""

    scanned: int
    landed: int

    known: bool = True
    """Whether the numerator could be established at all.

    False for a task whose current log would not give up its sample uuids: which samples are in the results is not known, so no row can be counted as about one of them. `scanned` is then `0` — the only figure that claims nothing — and the surfaces render it as unknown rather than as zero, because *nothing is known to be scanned* and *nothing was scanned* would send a reader looking for two different problems.
    """

    @property
    def complete(self) -> bool:
        """Whether every landed sample is accounted for. Never true where nothing could be verified."""
        return self.known and self.scanned >= self.landed


@dataclass(frozen=True)
class Coverage:
    """What the scanners reached, per task and run-wide.

    Empty for a run that scans nothing at all, which is what takes the column off the table rather than filling it with zeroes about a question nobody asked.
    """

    by_task: dict[str, TaskCoverage] = field(default_factory=dict[str, TaskCoverage])
    """Task identifier to its own pair, for the run's own tasks (`ObservedTasks.counted`). A task with no current log is absent — there is nothing landed to be over."""

    scanned: int = 0
    landed: int = 0
    """The run's totals, **over the tasks whose coverage could be verified**. A task whose numerator is unknown contributes to neither, because adding its landed samples to a denominator whose numerator is a guess would report a gap nobody measured."""

    scanners: dict[str, int] = field(default_factory=dict[str, int])
    """Per scanner, how many of `landed` that scanner has answered for.

    `scanned` counts a sample once every scanner has answered, so it says that the run falls short and not which scanner does. These say which, over the same samples: the samples in the current log of each counted task whose coverage could be verified. A scanner whose rows would not read has no entry here: how many samples it answered for is not known, and it is named in `unread` instead.
    """

    unread: tuple[str, ...] = ()
    """The scanners whose rows would not read, in name order. `scanned` counts nothing for the run while there is one, because a sample counts only once every scanner has answered for it and what these answered for is unknown."""

    @property
    def gap(self) -> int:
        """Landed samples no scanner has answered for, among the tasks that could be counted."""
        return max(0, self.landed - self.scanned)

    @property
    def unverified(self) -> tuple[str, ...]:
        """Tasks whose coverage could not be established at all, in table order."""
        return tuple(
            identifier for identifier, entry in self.by_task.items() if not entry.known
        )


def coverage(
    observed: ObservedTasks,
    answered: Mapping[str, Set[str]],
    *,
    reused: Mapping[str, frozenset[str]],
    unread: Collection[str] = (),
    scanning: bool,
) -> Coverage:
    """Fold the answered samples against the landed ones.

    Args:
        observed: The log directory read against the manifest.
        answered: Per scanner, the sample uuids it has answered for (`_scan.findings.ScanFindings.answered`). One entry per configured scanner. A sample counts as scanned once every scanner has answered for it.
        reused: Per task, the sample uuids its current log holds (`_tend.turn.reused_samples`). A task with landed samples that is absent is one whose current log would not give them up, and its coverage is unknown.
        unread: The scanners whose rows would not read (`_scan.findings.ScanFindings.unread`). Each has an empty entry in `answered`, so no sample counts as scanned by every scanner, and none of them gets a count of its own.
        scanning: Whether this run scans at all. False produces an empty coverage, so a run with no scan material grows no column.

    Returns:
        The per-task pairs and the run's totals.
    """
    if not scanning:
        return Coverage()
    by_task: dict[str, TaskCoverage] = {}
    scanners = {scanner: 0 for scanner in answered if scanner not in unread}
    for task in observed.counted:
        if task.current is None or task.current.total_samples <= 0:
            continue
        landed = task.current.total_samples
        held = reused.get(task.identifier)
        if held is None:
            # nothing here can be verified, and the honest report of that is a
            # cell that says so rather than a number that happens to be
            # reassuring
            by_task[task.identifier] = TaskCoverage(
                scanned=0, landed=landed, known=False
            )
            continue
        for scanner in scanners:
            scanners[scanner] += len(held & answered[scanner])
        # with no scanner at all there is nothing to intersect, and nothing is
        # covered
        every = held.intersection(*answered.values()) if answered else frozenset[str]()
        by_task[task.identifier] = TaskCoverage(scanned=len(every), landed=landed)
    verified = [entry for entry in by_task.values() if entry.known]
    return Coverage(
        by_task=by_task,
        scanned=sum(entry.scanned for entry in verified),
        landed=sum(entry.landed for entry in verified),
        scanners=scanners,
        unread=tuple(sorted(unread)),
    )


__all__ = [
    "Coverage",
    "TaskCoverage",
    "coverage",
]
