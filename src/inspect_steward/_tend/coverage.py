"""How much of what landed was actually scanned.

**The number a scan finding cannot supply.** A census of what the scanners flagged says nothing about what they *reached*, and the two failures it cannot tell apart are the ones that matter: a run where every scanner answered and found nothing, and a run where the scanners never ran. Both produce an empty findings list, and a signature taken over the second says *nothing was flagged* about transcripts nothing ever looked at.

**Recorded rows against landed samples**, in the design's own words (scheduling.md §4.2) — and a row counts as recorded once *every* scanner has answered for its transcript, which is upstream's own resume predicate rather than a rule invented here: a sample two of three scanners reached is a sample the third will be sent back for. An **errored** row still counts. A scanner that threw is its own anomaly class (`scanerror:`), and counting it here as well would report one failure twice in two places that disagree about what to do with it.

**The count is over sample uuids, and the log a scan row names is only a shortcut to it.** A task's coverage is: of the sample uuids its current log holds, how many each scanner has answered for. A scan row carries its transcript, which is the sample's uuid, and the log the scanner read the sample from. The log is not a stable key. A retry writes a new log that carries the samples that already succeeded under their original uuids, while their scan rows still name the earlier file; a signoff then archives that file, so it is no longer in the directory at all. Counting rows by the log they name undercounts by the whole reused population, and summing across a task's logs overcounts by the attempts that were replaced.

**The uuids are consulted only where the shortcut is not exact.** A row that names a task's current log is about a sample in that log, and for most tasks every row does: `len(answered)` is the count. The uuids are needed for a task whose samples may have rows under another log, which is two cases (`_tend.turn.reused_samples`): the task has an earlier attempt in the directory and rows naming its logs, or some scanner has rows naming a log that is not in the directory (`_scan.findings.ScanFindings.unplaced`) and falls short of the task's samples on the rows that name the task's own logs. For such a task the count is the intersection of the uuids its current log holds with every transcript the scanner answered for under the task's logs or under a log that has left the directory.

**Coverage reads no log of its own to get them.** A log's uuids are in its sample summaries, and every settled log's summaries are read once, when its samples are classified, and remembered in the classification cache with the uuids (`_evalset.instances.ClassedLogs.uuids`). A task is counted here only once its current log has results, and such a log is settled, so the uuids are in hand on a tend, on a `status`, and when signoff counts after its last fold. There is therefore no read at the moment of counting whose failure could turn a figure into an unknown. The one way a counted task's uuids are missing is that its log's summaries would not read when it was classified, which the turn reports as an unreadable log in its own right.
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

    False for a task whose rows may name another log than its current one (`_tend.turn.reused_samples`) and whose current log would not give up its sample uuids: the uuid set that would have made the count honest is unavailable, and every other number in reach is one about samples that may no longer be in the results, or one that leaves out samples that are. `scanned` is then `0` — the only figure that claims nothing — and the surfaces render it as unknown rather than as zero, because *nothing is known to be scanned* and *nothing was scanned* would send a reader looking for two different problems. A task whose every row names its current log is never in this state, whatever will not read: its rows are counted as they are, so a shortfall they show is not hidden.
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
    answered: Mapping[str, Mapping[str, Set[str]]],
    *,
    unplaced: Mapping[str, Set[str]],
    reused: Mapping[str, frozenset[str]],
    unverified: Collection[str] = (),
    unread: Collection[str] = (),
    scanning: bool,
) -> Coverage:
    """Fold the recorded transcripts against the landed samples.

    **Over the run's results and nothing else in the directory.** The landed samples are those of the current log of each counted task (`ObservedTasks.counted`), and a transcript is counted only as one of them. A scan row about a sample of a dynamic task, or of a superseded attempt that the current log does not carry, is in the scan directory for as long as its log is in the log directory, and it is not coverage of the run.

    Args:
        observed: The log directory read against the manifest.
        answered: Per scanner, per task, the transcripts that scanner has answered for under a log of that task (`_scan.findings.ScanFindings.answered`). One entry per configured scanner. A sample counts as scanned once every scanner has answered for it.
        unplaced: Per scanner, the transcripts it answered for under a log that is not in the directory (`_scan.findings.ScanFindings.unplaced`). Counted for a task in `reused` whose current log holds them, and for no other.
        reused: Per task whose rows may name another log than its current one, the sample uuids its current log actually holds (`_tend.turn.reused_samples`). A task absent from this mapping and from `unverified` is one whose rows all name its current log, which is most of them.
        unverified: Tasks that needed that uuid set and whose current log would not give it up, so the intersection could not be taken. **Not the same as absent**, and the difference is the whole of this argument's existence — see below.
        unread: The scanners whose rows would not read (`_scan.findings.ScanFindings.unread`). Each has an empty entry in `answered`, so no sample counts as scanned by every scanner, and none of them gets a count of its own.
        scanning: Whether this run scans at all. False produces an empty coverage, so a run with no scan material grows no column.

    Returns:
        The per-task pairs and the run's totals.

    **Three states, because two of them would silently agree on the wrong answer.** A task whose rows all name its current log needs no intersection, so `len(answered)` is exact. A task whose rows may name another log and whose current log read gets the intersection. A task whose rows may name another log and whose current log **would not read** gets neither — and falling back to `len(answered)` there is the specific failure this argument exists to prevent, because for a resumed task that number is the union across attempts. Four samples scanned under the old log, two of them replaced by re-runs nothing has scanned, reads as `4` against a denominator of `4`: a run reported as fully scanned on the strength of rows about samples that are no longer in it.
    """
    if not scanning:
        return Coverage()
    unknown = set(unverified)
    by_task: dict[str, TaskCoverage] = {}
    scanners = {scanner: 0 for scanner in answered if scanner not in unread}
    for task in observed.counted:
        if task.current is None or task.current.total_samples <= 0:
            continue
        landed = task.current.total_samples
        if task.identifier in unknown:
            # nothing here can be verified, and the honest report of that is a
            # cell that says so rather than a number that happens to be
            # reassuring
            by_task[task.identifier] = TaskCoverage(
                scanned=0, landed=landed, known=False
            )
            continue
        held = reused.get(task.identifier)
        reached = {
            scanner: _reached(
                by_task_answered.get(task.identifier, frozenset()),
                unplaced[scanner],
                held,
            )
            for scanner, by_task_answered in answered.items()
        }
        for scanner in scanners:
            scanners[scanner] += min(len(reached[scanner]), landed)
        # with no scanner at all there is nothing to intersect, and nothing is
        # covered
        sets = [frozenset(transcripts) for transcripts in reached.values()]
        every = frozenset[str].intersection(*sets) if sets else frozenset[str]()
        by_task[task.identifier] = TaskCoverage(
            scanned=min(len(every), landed), landed=landed
        )
    verified = [entry for entry in by_task.values() if entry.known]
    return Coverage(
        by_task=by_task,
        scanned=sum(entry.scanned for entry in verified),
        landed=sum(entry.landed for entry in verified),
        scanners=scanners,
        unread=tuple(sorted(unread)),
    )


def _reached(
    answered: Set[str], unplaced: Set[str], held: frozenset[str] | None
) -> Set[str]:
    """Which of one task's landed samples one scanner has answered for.

    **The caller clamps the count to the samples landed, and the reason is a race rather than a fudge.** The denominator comes from a header read taken at the top of the turn and the numerator from a parquet folded partway down it, so a task still running can legitimately have scanned a sample the header had not yet counted. `51 of 50` is a true statement about two reads and a useless one about a run.

    Args:
        answered: The transcripts the scanner recorded under a log of the task.
        unplaced: The transcripts the scanner recorded under a log that is not in the directory.
        held: The sample uuids the task's current log holds, or `None` for a task whose rows all name its current log.
    """
    if held is None:
        return answered
    return (answered | unplaced) & held


__all__ = [
    "Coverage",
    "TaskCoverage",
    "coverage",
]
