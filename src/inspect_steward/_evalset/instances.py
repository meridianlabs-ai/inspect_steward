"""Reading anomaly instances out of logs, at a cost that stays flat.

Observation reads headers; classification needs more — an errored sample's traceback lives in the sample, and operator-limit terminations appear only in the sample summaries. This module is the amended read discipline, stated once (it also amends `observe.py`'s "only headers are ever read"):

- **Headers**: every log, every turn, cached by mtime+size (unchanged, `cache.py`).
- **Sample summaries** (`read_eval_log_sample_summaries` — one cheap read per log): once per *settled* log, cached; per turn for a *running* log only when its worker's live read says errors exist. A dynamic task's log that its eval left unfinished (an *abandoned* log) is settled: nothing writes it again and no later attempt replaces it, so it is read once like a finished one. The read of a settled log also keeps the uuid of every sample in it (`ClassedLogs.uuids`), which is what scan coverage counts a task's samples by, so coverage reads no settled log of its own.
- **Single samples** (`read_eval_log_sample(..., exclude_fields=...)`): only for errored samples not already classed, once each.
- **Never** transcripts, events, or whole logs — the expensive read the old rule always existed for survives intact.

**Settled logs read summaries unconditionally on first settle**, not only when the header shows errors: an operator-terminated sample is an anomaly instance (workflow.md §14) and the header carries no limit counts at all. The cost story holds anyway — a settled log is immutable, so its summaries are read once per campaign, and steady state (everything settled, nothing new) costs zero reads beyond the listing, exactly like the header cache.

The cache (`.steward/classed.json`) follows `cache.py`'s discipline exactly: version-stamped and discarded on mismatch, never raises, a tend writes it and a `status` only reads, pruned to what the listing still names. Losing it costs one slow turn and never an answer — instance identity is content-derived, so a re-read re-emits what the journal already absorbed and the fold drops it.
"""

import json
import os
import tempfile
from collections.abc import Callable, Mapping, Set
from dataclasses import asdict, dataclass, field
from functools import cache
from pathlib import Path
from typing import Any, cast

from inspect_ai.log import read_eval_log_sample, read_eval_log_sample_summaries
from inspect_ai.scorer import value_to_float

from .classify import (
    MESSAGE_CAP,
    OPERATOR_LIMIT,
    cancelled,
    error_class,
    kind_of,
    substrate,
)
from .classify import (
    parse_error as _parse_error,
)
from .observe import LogAttempt, ObservedLogs, UnreadableLog

CLASSED_VERSION = 2
"""Bumped when `Instance` changes shape. Derived data; rebuilding costs one turn."""

EXCLUDED_FIELDS = frozenset({"messages", "events", "store", "attachments"})
"""What a single-sample read leaves behind. The error and its traceback are what classification needs; the transcript is the read the discipline forbids."""


@dataclass(frozen=True)
class Instance:
    """One anomaly instance, identified so that re-detection is idempotent.

    Carries the sample's `uuid` *and* its `id`/`epoch` *and* the log location per instance, deliberately: invalidation keys on uuids, every `inspect ctl` line keys on id+epoch, and the mismatch between the two is the detail most likely to be missed (step 25's pinned interface).
    """

    class_key: str
    ref: str
    """Content-derived identity — `{eval_id}:{id}:{epoch}:{uuid}` for sample instances, `{identifier}@{marker}` for task attempts — which is what lets the fold dedupe across cache loss."""

    task: str = ""
    """Task identifier."""

    location: str = ""
    """The log, or empty for a worker that left none."""

    message: str = ""
    """Verbatim evidence, truncated. Display only."""

    attempt_created: str = ""
    """When the attempt holding this instance was created — what orders it against a ruling."""

    substrate: bool = False
    eval_id: str = ""
    sample_id: str = ""
    epoch: int = 0
    uuid: str = ""
    limit_reason: str = ""
    retries: int = 0
    scored: bool = False
    """Whether the sample carries a score. What separates an operator interrupt that scored the work so far from one that ended the sample unscored — the by-task table's `scored early` and `terminated` cells."""

    @property
    def kind(self) -> str:
        return kind_of(self.class_key)


@dataclass(frozen=True)
class InstanceBatch:
    """Every observed instance of one class, this turn — the seam with the anomaly fold."""

    class_key: str
    kind: str
    substrate: bool
    instances: tuple[Instance, ...]

    dynamic: bool = False
    """Whether this is a class of dynamic tasks' samples (`classify.dynamic_class`). Steward cannot re-run or zero a sample of a dynamic task, so a class holds the samples of dynamic tasks or of manifest tasks, never both."""


SCAN_SHAPED = frozenset({"scan", "scanerror"})
"""The kinds whose instances are composed from a scan row rather than from a log read, and so are the ones a resume can strand.

Everything else takes its location from the log it was read out of, which is by construction the attempt it belongs to. A scan row names the log the *scanner* was pointed at, and after a retry that is the superseded file for every sample the retry reused (`in_results`).
"""


def in_results(
    instance: Instance,
    current: Mapping[str, str],
    reused: Mapping[str, frozenset[str]] = {},
) -> bool:
    """Whether one instance describes a row that is in the run's results.

    **The narrowing every report-facing count shares**, in one place because four of them need it — the errored cell's split, a ruling's effect sentence, `anomalies.md`'s scope, and coverage — and because a count computed two ways is two numbers that will eventually disagree in print.

    The ordinary answer is *its log is the task's current attempt*, and for everything read out of a log that is exact. A **scan** row is the exception, and the hazard is invisible until it costs a finding: after a retry the new log carries the samples that already succeeded, keeping their uuids, but their scan rows still name the file the scanner read them from — the superseded one. Under the location test alone a scanner's finding on a reused sample silently leaves the results, taking with it the ruling that was supposed to cover it.

    So for a scan-shaped instance the question becomes *is this sample in the current log*, keyed on the uuid, which is the one identity that survives a resume. `reused` carries that set for the tasks that need it — those whose scan rows may name another log than the current one — and a task absent from it is one whose rows and log agree exactly, which is most of them.

    Args:
        instance: The instance to place.
        current: Task identifier to its current attempt's log location.
        reused: Per task whose scan rows may name another log, the sample uuids its current log actually holds (`_tend.turn.reused_samples`).

    Returns:
        Whether the row it describes is part of what the run reports.
    """
    if instance.location == current.get(instance.task):
        return True
    held = reused.get(instance.task)
    if held is None or instance.kind not in SCAN_SHAPED:
        return False
    return bool(instance.uuid) and instance.uuid in held


def sample_ref(eval_id: str, sample_id: str, epoch: int, uuid: str) -> str:
    """The ref of a sample-level instance: `{eval_id}:{id}:{epoch}:{uuid}`.

    The one place the format is written for a log read, and `ref_eval`, `ref_uuid` and `ref_sample` below are the one place it is read back. A sample id is free dataset text and may hold a `:`, so the ref is read from its two ends inwards: an eval id, an epoch and a sample uuid are values Inspect generates, and none holds one.
    """
    return f"{eval_id}:{sample_id}:{epoch}:{uuid}"


def ref_eval(ref: str) -> str:
    """The eval id of the log a sample-level instance was read from (`sample_ref`).

    What places a sample the census does not hold this turn: the journal keeps a window's refs, and a log's header carries its eval id, so a ruled sample can be matched to its log without the log's samples being read.
    """
    return ref.partition(":")[0]


def ref_uuid(ref: str) -> str:
    """The sample uuid in a sample-level instance's ref (`sample_ref`), or empty for a sample that has none.

    What the journal's record of a written mark names its samples by (`_anomaly.applied.Applied.edited_uuids`), so a ruled sample can be checked against that record without the census.
    """
    return ref.rpartition(":")[2]


def ref_sample(ref: str) -> tuple[str, int] | None:
    """The sample id and epoch in a sample-level instance's ref (`sample_ref`), or `None` for a ref of another shape.

    How a ruled sample is named and addressed when the census does not hold it this turn: the journal keeps a ruling's refs, a report names a sample by `id:epoch`, and a mark is written into the sample with that id and epoch (`_marks.edit.locate`). The eval id is the first field and the epoch and the uuid are the last two, so whatever lies between is the sample id, colons included.
    """
    parts = ref.partition(":")[2].rsplit(":", 2)
    if len(parts) != 3 or not parts[1].isdecimal():
        return None
    return parts[0], int(parts[1])


@dataclass(frozen=True)
class SampleCounts:
    """How many samples a log holds, counted off its sample summaries.

    The counts a finished log's header carries (`LogAttempt.total_samples`, `LogAttempt.completed_samples`), for a log whose header has none: an unfinished log never wrote its results.
    """

    total: int
    """Samples in the log."""

    errored: int
    """Samples in it that ended with an error."""

    @property
    def completed(self) -> int:
        """Samples that finished without error."""
        return self.total - self.errored


@dataclass(frozen=True)
class _LogEntry:
    """What one settled log classified to, keyed by what says it changed."""

    mtime: float | None
    total: int
    completed: int
    instances: tuple[Instance, ...]
    zero: bool
    """Whether every score in it converts to zero — the uniform-zero detector's confirming read, taken during the one summaries pass this log ever gets."""

    samples: SampleCounts
    """The samples the summaries pass found in it. `total` and `completed` above are the header's, and are the cache key."""

    uuids: frozenset[str]
    """The uuid of every sample the summaries pass found in it."""


@dataclass
class ClassedCache:
    """What previous turns classified, for the logs that have not changed since.

    Keyed on mtime plus the header's own counts rather than mtime+size — the listing's size is not carried this deep, and the counts are the same mutation signal for the case that matters (an invalidation rewrites the file and moves both).
    """

    logs: dict[str, _LogEntry] = field(default_factory=dict[str, _LogEntry])

    running: dict[str, dict[str, Instance]] = field(
        default_factory=dict[str, dict[str, Instance]]
    )
    """The per-sample memo that survives a running log's constantly moving mtime, so the same errored sample is never single-sample-read twice while its log grows. Keyed by `eval_id`, entries by `id:epoch:uuid` — the uuid so a requeued sample re-classes rather than inheriting its predecessor's key."""

    hits: int = 0
    """Settled reads skipped this run. Never serialized; tests read it."""

    def get(self, attempt: LogAttempt) -> _LogEntry | None:
        entry = self.logs.get(attempt.location)
        if (
            entry is None
            or entry.mtime != attempt.mtime
            or entry.total != attempt.total_samples
            or entry.completed != attempt.completed_samples
        ):
            return None
        self.hits += 1
        return entry

    def uuids(self, attempt: LogAttempt) -> frozenset[str] | None:
        """The sample uuids a turn's classification kept for this log, or `None` where the cache has no entry for the log as it stands."""
        entry = self.get(attempt)
        return entry.uuids if entry is not None else None

    def keep(self, locations: set[str], running: set[str]) -> "ClassedCache":
        """This cache narrowed to the logs a listing still names and the evals still running."""
        return ClassedCache(
            logs={
                location: entry
                for location, entry in self.logs.items()
                if location in locations
            },
            running={
                eval_id: memo
                for eval_id, memo in self.running.items()
                if eval_id in running
            },
        )


@dataclass(frozen=True)
class ClassedLogs:
    """What classification observed across a directory, this turn."""

    instances: list[Instance] = field(default_factory=list[Instance])
    """Every sample-level instance — `error:` and `limit:` classes."""

    zero: dict[str, bool] = field(default_factory=dict[str, bool])
    """Per settled log location: whether every score in it converts to zero. What the uniform-zero detector reads."""

    unreadable: list[UnreadableLog] = field(default_factory=list[UnreadableLog])
    """Settled logs whose summaries could not be read — real damage, routed to the existing `unreadable` item path. A *running* log that will not read yet is skipped silently instead: it is being written."""

    samples: dict[str, SampleCounts] = field(default_factory=dict[str, SampleCounts])
    """Per settled log location: the samples its summaries hold. What gives an abandoned log its counts, since its header has none."""
    whole: set[str] = field(default_factory=set[str])
    """Locations of the logs whose every sample was classified: each settled log whose summaries read, this turn or on the turn the cache remembers. `instances` holds every instance such a log has, so a sample missing from them is not in the log. A running log is never here, even when its worker's error gate had it read: its instances are a memo that only grows."""

    uuids: dict[str, frozenset[str]] = field(default_factory=dict[str, frozenset[str]])
    """Per settled log location: the uuid of every sample its summaries hold. One entry for each log in `whole`. A sample keeps its uuid when a retry copies it into a new log, so this is what says whether a scan row recorded under another log is about a sample of this one (`_tend.coverage`)."""


def classed_instances(
    logs: ObservedLogs,
    *,
    errored_running: set[str],
    cache: ClassedCache,
    abandoned: Set[str],
) -> ClassedLogs:
    """Classify every log's errored and operator-limited samples.

    Args:
        logs: The directory, as observation read it.
        errored_running: Locations of running logs whose worker reports errored samples — the gate that keeps a healthy fleet from paying per-turn summaries reads.
        cache: What previous turns classified. Filled in as this turn reads; the caller prunes and writes it back.
        abandoned: Locations of `started` logs that nothing will write again. Each is read as a settled log is: once, and cached.

    Returns:
        The instances observed, the per-log zero flags, and what could not be read.
    """
    out = ClassedLogs()
    for attempts in logs.attempts.values():
        for attempt in attempts:
            if attempt.status == "started" and attempt.location not in abandoned:
                if attempt.location in errored_running:
                    out.instances.extend(_running(attempt, cache))
                continue
            entry = cache.get(attempt)
            if entry is None:
                classified = _settled(attempt)
                if isinstance(classified, UnreadableLog):
                    out.unreadable.append(classified)
                    continue
                entry, complete = classified
                if complete:
                    cache.logs[attempt.location] = entry
                # authoritative now, however it classed: the memo was only ever
                # a stand-in for this read
                cache.running.pop(attempt.eval_id, None)
            out.instances.extend(entry.instances)
            out.zero[attempt.location] = entry.zero
            out.samples[attempt.location] = entry.samples
            out.whole.add(attempt.location)
            out.uuids[attempt.location] = entry.uuids
    return out


def sample_uuids(location: str) -> frozenset[str] | None:
    """The sample uuids one log actually holds, or `None` where its summaries would not read.

    **The only stable identity a resumed task has.** A retry writes a new log carrying the samples that already succeeded — same uuid, new file — beside fresh attempts at the ones that failed, and the header records neither set. So *which samples are in the results* is a question only the summaries answer, and answering it any other way is a count that is wrong by exactly the reused population (scheduling.md §4.2).

    One summaries read, on the discipline this module already states — never a transcript, never a whole log. Deliberately **uncached** and deliberately narrow. A settled log's uuids are kept by the read that classifies it (`ClassedLogs.uuids`), so this read is for a log that read has not covered (`uuid_reader`): one still being written, or a settled one whose summaries would not read when it was classified. `None` rather than an empty set for a read that failed, so a caller cannot mistake *would not read* for *holds nothing* and report a coverage of zero over a log full of samples.
    """
    try:
        summaries = read_eval_log_sample_summaries(location)
    except Exception:
        return None
    return _uuids(summaries)


def _uuids(summaries: list[Any]) -> frozenset[str]:
    """The uuid of every sample in a log's summaries. A sample written without one has no identity that survives a retry, and is left out."""
    return frozenset(
        summary.uuid for summary in summaries if isinstance(summary.uuid, str)
    )


def uuid_reader(
    kept: Mapping[str, frozenset[str]],
    read: Callable[[str], frozenset[str] | None],
) -> Callable[[str], frozenset[str] | None]:
    """A reader of the sample uuids a log holds, by its location, that reads a log only where no classification has.

    **The uuids of a settled log are already in hand.** Classification reads every settled log's summaries once and keeps the uuids with what it classified (`ClassedLogs.uuids`, and the cache between turns), so asking about such a log reads nothing and cannot fail. That covers the current log of every task that has results, which is every log scan coverage counts over.

    A log classification has not covered costs one summaries read, at most once however often it is asked about, so two askers in one turn never read one log twice or get two answers about it.

    Args:
        kept: Per log location, the sample uuids a classification kept.
        read: Reads the sample uuids of one log, or `None` where its summaries will not read.

    Returns:
        A function from a log's location to the sample uuids it holds, or to `None` where they are not kept and will not read.
    """

    @cache
    def uuids(location: str) -> frozenset[str] | None:
        return kept[location] if location in kept else read(location)

    return uuids


def _settled(attempt: LogAttempt) -> tuple[_LogEntry, bool] | UnreadableLog:
    """One settled log's classification, and whether it is complete enough to cache.

    A single-sample read that fails degrades that instance to a message-only class rather than losing it — but the log is then not cached, so the next turn retries for the better key. Bounded at one summaries read per turn per such log.
    """
    try:
        summaries = read_eval_log_sample_summaries(attempt.location)
    except Exception as ex:
        return UnreadableLog(
            location=attempt.location,
            reason=f"sample summaries could not be read ({type(ex).__name__}: {ex})",
        )
    instances: list[Instance] = []
    complete = True
    for summary in summaries:
        classed, whole = _classify(attempt, summary)
        complete = complete and whole
        if classed is not None:
            instances.append(classed)
    return (
        _LogEntry(
            mtime=attempt.mtime,
            total=attempt.total_samples,
            completed=attempt.completed_samples,
            instances=tuple(instances),
            zero=_all_zero(summaries),
            samples=SampleCounts(
                total=len(summaries),
                errored=sum(
                    1
                    for summary in summaries
                    if isinstance(summary.error, str) and summary.error
                ),
            ),
            uuids=_uuids(summaries),
        ),
        complete,
    )


def _running(attempt: LogAttempt, cache: ClassedCache) -> list[Instance]:
    """A running log's instances: the memo, plus a read for whatever is new.

    Skipped silently on a read failure — a log being written is ordinarily briefly unreadable, and the settled path catches up when it lands.
    """
    try:
        summaries = read_eval_log_sample_summaries(attempt.location)
    except Exception:
        return list(cache.running.get(attempt.eval_id, {}).values())
    memo = cache.running.setdefault(attempt.eval_id, {})
    for summary in summaries:
        key = f"{summary.id}:{summary.epoch}:{summary.uuid or ''}"
        if key in memo:
            continue
        classed, whole = _classify(attempt, summary)
        if classed is None:
            continue
        if whole:
            memo[key] = classed
        else:
            # observed this turn, and re-read next turn for the better key
            return [*memo.values(), classed]
    return list(memo.values())


def _classify(attempt: LogAttempt, summary: Any) -> tuple[Instance | None, bool]:
    """One summary's instance, if it is one, and whether the classification is whole."""
    error = summary.error
    if isinstance(error, str) and error:
        if cancelled(error):
            return None, True
        message, traceback, whole = _sample_error(attempt, summary, error)
        parsed = _parse_error(message, traceback)
        return (
            _instance(
                attempt,
                summary,
                class_key=error_class(message, traceback),
                message=message,
                flagged=substrate(parsed, message),
            ),
            whole,
        )
    if summary.limit == "operator":
        reason = summary.limit_reason if isinstance(summary.limit_reason, str) else ""
        return (
            _instance(
                attempt,
                summary,
                class_key=OPERATOR_LIMIT,
                message=reason[:MESSAGE_CAP],
                flagged=False,
            ),
            True,
        )
    return None, True


def _sample_error(
    attempt: LogAttempt, summary: Any, fallback: str
) -> tuple[str, str | None, bool]:
    """The error's message and traceback, from the sample itself.

    The summary carries the message alone; identity wants the traceback's type and raising frame. A read that fails degrades to the message — usually still a typed key, since upstream records `repr(ex)` — and reports itself as partial so the log is not cached against a retry.
    """
    try:
        sample = read_eval_log_sample(
            attempt.location,
            id=summary.id,
            epoch=summary.epoch,
            exclude_fields=set(EXCLUDED_FIELDS),
        )
    except Exception:
        return fallback, None, False
    error = sample.error
    if error is None:
        return fallback, None, True
    return error.message or fallback, error.traceback, True


def _instance(
    attempt: LogAttempt,
    summary: Any,
    *,
    class_key: str,
    message: str,
    flagged: bool,
) -> Instance:
    uuid = summary.uuid if isinstance(summary.uuid, str) else ""
    retries = summary.retries if isinstance(summary.retries, int) else 0
    reason = summary.limit_reason if isinstance(summary.limit_reason, str) else ""
    scores: dict[str, Any] | None = summary.scores
    return Instance(
        class_key=class_key,
        ref=sample_ref(attempt.eval_id, str(summary.id), summary.epoch, uuid),
        task=attempt.identifier,
        location=attempt.location,
        message=message[:MESSAGE_CAP],
        attempt_created=attempt.created,
        substrate=flagged,
        eval_id=attempt.eval_id,
        sample_id=str(summary.id),
        epoch=summary.epoch,
        uuid=uuid,
        limit_reason=reason[:MESSAGE_CAP],
        retries=retries,
        scored=bool(scores),
    )


_LETTERS = frozenset({"C", "I", "P", "N"})
"""The score letters `value_to_float` maps by default. Any other string means the confirmation abstains rather than guessing — the converter's own fallback would read an unrecognised value as zero, which is precisely the false confirm this read exists to prevent."""


def _all_zero(summaries: list[Any]) -> bool:
    """Whether every score in a log converts to exactly zero.

    The uniform-zero detector's confirming half: a headline of 0.0 produced by cancellation over ±1 scores does not confirm, and a log with no scores at all confirms nothing.
    """
    to_float = value_to_float()
    scored = False
    for summary in summaries:
        scores: dict[str, Any] = summary.scores or {}
        for score in scores.values():
            value = score.value
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                converted = float(value)
            elif isinstance(value, str) and value in _LETTERS:
                converted = to_float(value)
            else:
                return False
            scored = True
            if converted != 0.0:
                return False
    return scored


def read_classed_cache(path: Path) -> ClassedCache:
    """Read the cache, treating every failure as an empty one.

    Args:
        path: `.steward/classed.json`.

    Returns:
        What it held, or an empty cache when absent, unreadable, or from another version.
    """
    try:
        loaded: object = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return ClassedCache()
    if not isinstance(loaded, dict):
        return ClassedCache()
    document = cast(dict[str, object], loaded)
    if document.get("version") != CLASSED_VERSION:
        return ClassedCache()

    cache = ClassedCache()
    logs = document.get("logs")
    if isinstance(logs, dict):
        for location, raw in cast(dict[str, object], logs).items():
            entry = _log_entry(raw)
            if entry is not None:
                cache.logs[location] = entry
    running = document.get("running")
    if isinstance(running, dict):
        for eval_id, raw in cast(dict[str, object], running).items():
            if not isinstance(raw, dict):
                continue
            memo: dict[str, Instance] = {}
            for key, one in cast(dict[str, object], raw).items():
                instance = _read_instance(one)
                if instance is not None:
                    memo[key] = instance
            if memo:
                cache.running[eval_id] = memo
    return cache


def _log_entry(raw: object) -> _LogEntry | None:
    if not isinstance(raw, dict):
        return None
    record = cast(dict[str, object], raw)
    mtime, total, completed = (
        record.get("mtime"),
        record.get("total"),
        record.get("completed"),
    )
    listed = record.get("instances")
    samples, errored = record.get("samples"), record.get("errored")
    uuids = record.get("uuids")
    if (
        not isinstance(total, int)
        or not isinstance(completed, int)
        # an entry without the sample counts or the sample uuids is not used:
        # its log is read again
        or not isinstance(samples, int)
        or not isinstance(errored, int)
        or not isinstance(uuids, list)
    ):
        return None
    instances: list[Instance] = []
    for one in cast(list[object], listed) if isinstance(listed, list) else []:
        instance = _read_instance(one)
        if instance is None:
            # one damaged entry costs one re-read, not the whole cache
            return None
        instances.append(instance)
    return _LogEntry(
        mtime=mtime if isinstance(mtime, (int, float)) else None,
        total=total,
        completed=completed,
        instances=tuple(instances),
        zero=record.get("zero") is True,
        samples=SampleCounts(total=samples, errored=errored),
        uuids=frozenset(
            uuid for uuid in cast(list[object], uuids) if isinstance(uuid, str)
        ),
    )


def _read_instance(raw: object) -> Instance | None:
    if not isinstance(raw, dict):
        return None
    try:
        return Instance(**cast(dict[str, Any], raw))
    except TypeError:
        return None


def write_classed_cache(path: Path, cache: ClassedCache) -> None:
    """Write the cache, and never at the cost of the turn.

    Args:
        path: `.steward/classed.json`.
        cache: What this turn classified, already pruned by the caller.
    """
    document: dict[str, Any] = {
        "version": CLASSED_VERSION,
        "logs": {
            location: {
                "mtime": entry.mtime,
                "total": entry.total,
                "completed": entry.completed,
                "zero": entry.zero,
                "samples": entry.samples.total,
                "errored": entry.samples.errored,
                "uuids": sorted(entry.uuids),
                "instances": [asdict(instance) for instance in entry.instances],
            }
            for location, entry in cache.logs.items()
        },
        "running": {
            eval_id: {key: asdict(instance) for key, instance in memo.items()}
            for eval_id, memo in cache.running.items()
        },
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(
            dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(document, stream)
            os.replace(temporary, path)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise
    except OSError:
        return


__all__ = [
    "CLASSED_VERSION",
    "EXCLUDED_FIELDS",
    "ClassedCache",
    "ClassedLogs",
    "SCAN_SHAPED",
    "Instance",
    "InstanceBatch",
    "SampleCounts",
    "classed_instances",
    "in_results",
    "read_classed_cache",
    "ref_eval",
    "ref_sample",
    "ref_uuid",
    "sample_ref",
    "sample_uuids",
    "uuid_reader",
    "write_classed_cache",
]
