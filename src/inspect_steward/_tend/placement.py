"""Where a ruled sample is: in the run's results, out of them, or not known.

A ruling is a decision about samples, and the journal keeps the ref of every sample it covers (`_anomaly.fold.covered_refs`). A ref names the sample's log by eval id and the sample by uuid (`_evalset.instances.sample_ref`). Everything that acts on a ruling or reports one asks the same question of the samples it reads, and this module is the one place it is answered: the mark writer (which samples still need the write, and in which log), the signoff gate (which samples are still owed a write), `anomalies.md` and the signature's exceptions (which of the samples of the window a decision closed it still covers), and the totals (which samples a mark took out of the scores).

**The answer comes from where the sample's log is, never from a finding being absent.** The census (`_tend.detect`) lists failures and scan findings, and a finding can be missing while its sample is still in the results: a scan result row is deleted, its file is moved, its scanner is removed, or the row names a log that has since left the directory while a retry carried the sample into the task's current log. So a sample is placed by positive evidence only:

- *In the results*: the census holds it in its task's current log; or, for a scan finding, its row names a current log, or the sample's uuid is in the current log of the finding's task.
- *Out of the results*: its log is in the directory and is not its task's current log, or is the log of a task the run no longer has; its log is the current one, was read whole, and does not hold it; its log is in the archive; or every file in the directory read and none is its log.
- *Not known*: its log is the current one and its samples were not all read, or its log is in neither the directory nor the archive while a file in the directory cannot be read. The reason is carried, worded for an operator.
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import cached_property

from .._evalset.instances import (
    SCAN_SHAPED,
    Instance,
    InstanceBatch,
    in_results,
    ref_eval,
    ref_uuid,
    sample_uuids,
)
from .._evalset.logkey import log_key


@dataclass(frozen=True)
class Placed:
    """Where one ruled sample is this turn.

    One of three answers. *In the results*: `location` names the current log that holds the sample. *Not known*: `unknown` says why. *Out of the results*: both are empty, and nothing is owed or reported for the sample.
    """

    task: str = ""
    """The task whose current log holds the sample, or may hold it. Empty where the sample is out of the results, and where it is in no log that could be read."""

    location: str = ""
    """The current log of `task` that holds the sample, where it is in the results."""

    unknown: str = ""
    """Why this turn cannot say whether the sample is in the results, worded to follow a count of samples (`in a log that has not finished (NAME)`)."""

    @property
    def gone(self) -> bool:
        """Whether the sample is positively out of the run's results."""
        return not self.location and not self.unknown


GONE = Placed()
"""A sample that is positively out of the run's results."""


@dataclass(frozen=True)
class Seen:
    """What one turn saw of one log in the directory whose header read."""

    task: str
    """The identifier of the task the log is a log of."""

    location: str

    results: bool
    """Whether the log's samples are part of what the run reports: it is the current log of a task the run has. False for a superseded attempt, for the log of a task the definition no longer names, and for a dynamic task's log that is not known to belong to the run."""

    unread: str = ""
    """Why the samples of this log are not all in the census although the log may hold results, worded to follow a count of samples. Empty for a log that was read whole, and for a log whose samples are not results."""


@dataclass(frozen=True)
class Sight:
    """What one turn saw of the log directory, which places a ruled sample the census does not hold.

    The census holds findings. A ruled sample with no finding this turn is placed from its ref: the eval id says which log it was read from, and the uuid says which sample it is.
    """

    logs: dict[str, Seen] = field(default_factory=dict[str, Seen])
    """Every log in the directory whose header read, by eval id."""

    blind: tuple[str, ...] = ()
    """The files in the directory whose header would not read, by name. Any of them may be a log that `logs` does not hold."""

    archived: Callable[[], frozenset[str]] = frozenset
    """Reads the eval id of every log in the run's archive whose header reads. Called only for a sample whose log is not in `logs` while `blind` is not empty: a log that is in the archive is not one of the files that cannot be read."""

    uuids: Callable[[str], frozenset[str] | None] = sample_uuids
    """Reads the sample uuids a log holds, by its location, or `None` where they would not read. Asked only about the current log of a task whose scan rows may name another log: here, to place a scan finding whose row does, and by scan coverage (`_tend.turn.reused_samples`). A turn's reader answers from the uuids its classification kept and reads only a log that classification did not cover (`_evalset.instances.uuid_reader`)."""

    @cached_property
    def _current(self) -> dict[str, Seen]:
        """Per task the run has, its current log."""
        return {seen.task: seen for seen in self.logs.values() if seen.results}

    def place(self, kind: str, ref: str, tasks: Sequence[str] = ()) -> Placed:
        """Place a ruled sample that the census does not hold in a current log.

        Args:
            kind: The kind of the class the sample was ruled under, which says whether its ref names the log the sample was read from or the log a scanner was pointed at.
            ref: The sample's ref (`_evalset.instances.sample_ref`).
            tasks: The tasks the ruled window names. For a scan finding whose row names a log that has left the directory, these are the tasks whose current log may hold the sample.

        Returns:
            Where the sample is.
        """
        eval_id = ref_eval(ref)
        seen = self.logs.get(eval_id)
        if kind in SCAN_SHAPED:
            # a scan row names the log the scanner read the sample from, and a
            # row that names a current log is about a sample in the results:
            # that is how the census reads a row (`_scan.findings`), and it
            # holds as well for a row that can no longer be read
            if seen is not None and seen.results:
                return Placed(task=seen.task, location=seen.location)
            if (carried := self._carried(ref, seen, tasks)) is not None:
                return carried
        if seen is not None:
            if seen.unread:
                return Placed(task=seen.task, unknown=seen.unread)
            return GONE
        if not self.blind:
            return GONE
        if eval_id in self.archived():
            return GONE
        return Placed(
            unknown=(
                f"in no log that could be read, while {', '.join(self.blind)} "
                f"cannot be read"
            )
        )

    def _carried(
        self, ref: str, seen: Seen | None, tasks: Sequence[str]
    ) -> Placed | None:
        """Where a retry carried a scan finding's sample, or `None` where no current log read holds it.

        A retry writes a new log that keeps the samples that had finished, under their uuids, and their scan rows go on naming the log the scanner read them from. So the sample is looked for by uuid in the current log of each task it can belong to: the task of the log its row names, where that log is still in the directory, and the tasks the ruled window names.
        """
        uuid = ref_uuid(ref)
        if not uuid:
            return None
        unread: Seen | None = None
        named = [seen.task] if seen is not None else []
        for task in dict.fromkeys([*named, *tasks]):
            current = self._current.get(task)
            if current is None:
                continue
            held = self.uuids(current.location)
            if held is None:
                unread = unread or current
            elif uuid in held:
                return Placed(task=current.task, location=current.location)
        if unread is not None:
            return Placed(
                task=unread.task,
                unknown=(
                    f"in a log whose samples would not read "
                    f"({log_key(unread.location)})"
                ),
            )
        return None


Placer = Callable[[str, str, Sequence[str]], Placed]
"""Places one ruled sample, given the kind of its class, its ref, and the tasks its window names (`placer`)."""


def placer(
    batches: Sequence[InstanceBatch],
    current: Mapping[str, str],
    reused: Mapping[str, frozenset[str]],
    sight: Sight,
) -> Placer:
    """The one answer to where a ruled sample is, for every reader of a ruling.

    The census answers first, and only positively: a finding it holds in its task's current log (`in_results`) places the sample there. Every other sample is placed by `sight` from where its log is, so a finding the census lacks, or holds in a log that is not current, is never by that fact out of the results.

    Args:
        batches: Detection's census.
        current: Task identifier to its current attempt's log location.
        reused: Per resumed task, the sample uuids its current log holds.
        sight: What this turn saw of the log directory.

    Returns:
        A function from a class kind, a ref and the ruled window's tasks to where that sample is.
    """
    held: dict[str, Instance] = {
        instance.ref: instance
        for batch in batches
        for instance in batch.instances
        if in_results(instance, current, reused)
    }

    def place(kind: str, ref: str, tasks: Sequence[str]) -> Placed:
        instance = held.get(ref)
        if instance is not None:
            return Placed(task=instance.task, location=current[instance.task])
        return sight.place(kind, ref, tasks)

    return place


__all__ = ["GONE", "Placed", "Placer", "Seen", "Sight", "placer"]
