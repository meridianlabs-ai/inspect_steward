"""Reading a log directory as structured state.

Steward converges a log directory toward a manifest. This module is the read half of that: a directory of eval logs becomes an observation, and an observation plus a manifest becomes a per-task verdict — complete, incomplete, missing, dynamic, or orphaned. `reconcile` turns those verdicts into actions; nothing here decides anything.

The work splits at the filesystem boundary rather than at the manifest:

- `observe_logs` does the I/O. It groups attempts by `task_identifier` and knows nothing about what was *supposed* to run — which is what lets it serve `logs-archive/` and any other directory where there is no manifest to compare against (workflow.md, *Steward never destroys a result, but it does curate the directory*).
- `observe_tasks` is pure. It answers completeness, which needs the manifest's per-task sample and epoch counts, and it names identifiers present in the directory but absent from the definition.

**A dynamic task is not in the manifest, but its log belongs to the run.** A task can add another task to the running eval (`enqueue_task()`). Here the added task is called a dynamic task, and the task that added it its creator. A dynamic task's log matches no manifest task, and it does not record which task added it. What Inspect does record is the `eval()` call that wrote it: every log of one call has the same `eval.run_id`. So a dynamic task's log is tied to the logs of the other tasks of its call (`call_logs`), of which its creator's is one, and it goes where they go: it belongs in the directory exactly while one of them is there as the log of a manifest task, and then it is `DYNAMIC`, not `ORPHANED`. A worker that runs one task makes one call with one such log, the creator's. A worker that runs several makes one call for all of them, and a dynamic task's log then stays for as long as any of those tasks is in the manifest with its log in the directory. That rule is decided here and nowhere else. Each observation of a dynamic task carries the logs of its call and what they say (`TaskObservation.call_logs`, `TaskObservation.run_match`), and everything that keeps, archives or restores logs reads them: a tend observes the directory as it is, signoff reads the same observation, and a launch observes the directory as its restore will leave it (`ObservedLogs.with_attempts`). One kind of dynamic task can be recognised today: a fed task, which gets its samples one at a time from its creator through a handle (`samples_from_handle()`), for example the task that runs a search's rollouts. Inspect writes a fed task's log with the reserved dataset name `samples_from_handle`. A task added with a dataset of its own has no marker in its log, so it cannot be told apart from a stray log or from a task that was dropped from the definition, and it is still an orphan.

Two properties are borrowed from the journal, because they are properties of anything Steward reads on a schedule and cannot afford to choke on:

- **An unreadable log costs one log, never the directory.** A zip that exists but has not yet been written far enough to have a header is an ordinary transient during worker startup, and a tend that raised on it would be a tend that never ran. Damage is reported with a reason, and the caller decides whether to complain.
- **Only headers are ever read here.** Anomaly classification (`instances.py`) goes below the header — summaries and single samples, at costs its own docstring accounts for — and that module is now where the read discipline is stated whole. What survives intact everywhere is the rule the old absolute was really for: never a transcript, never events, never a whole log (agent.md, *Never read a full eval log*).
"""

import asyncio
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

# task_identifier is the pairing mechanism eval_set() itself uses; it is
# versioned rather than public, which is why the manifest records its version
from inspect_ai._eval.evalset import task_identifier

# the dataset name Inspect gives a fed task. Inspect's own `eval_set()` uses
# the same check to keep fed logs out of results and retries
from inspect_ai._eval.task.sample_source import HANDLE_DATASET_NAME

# the same per-task narrowing `eval_run` applies before a log records what ran
from inspect_ai._eval.task.util import resolve_task_sample_ids
from inspect_ai.log import (
    EvalLog,
    EvalLogInfo,
    headline_metric,
    list_eval_logs_async,
    read_eval_log,
    read_eval_log_async,
)
from inspect_ai.util._sandbox.environment import resolve_sandbox_environment

from .manifest import SELECTION, Manifest, ManifestTask

if TYPE_CHECKING:
    # the cache reads `LogAttempt` from here, so the run-time import goes one way
    # only and the annotation below is a string
    from .cache import AttemptCache

DEFAULT_READ_CONCURRENCY = 20
"""Headers read at once. A ceiling against file descriptors and connection pools rather than a tuned number."""

TASK_ID_SHOWN = 12
"""How much of a task id a dynamic task's display key carries (`TaskObservation.key`).

The length `inspect ctl task` cuts a task id to when it lists the running tasks, and `inspect ctl` takes the start of an id as `TASK`. So the id in a key is the id an operator sees there, and can be typed back.
"""


@dataclass(frozen=True)
class LogAttempt:
    """One log file in a log directory.

    A task can have more than one — a failed attempt followed by a resumed one — and Steward keeps them all, because attempt history is the diagnostic material it exists to reason about (execution.md, *Multiple logs per task*).
    """

    location: str
    """Path the log was read from."""

    identifier: str
    """`task_identifier` computed from the header."""

    created: str
    """`eval.created`. The ordering key, and the only timestamp that survives the mid-run header fallback."""

    status: str
    """`started`, `success`, `cancelled`, or `error`."""

    invalidated: bool
    """Whether any samples in the log were invalidated."""

    error: str | None
    """Error that halted the eval, if any."""

    total_samples: int
    """Samples the log claims (0 when it has no results yet)."""

    completed_samples: int
    """Samples that finished without error."""

    epochs: int | None
    """Epochs the log ran with, as recorded in its config."""

    task: str
    """Task name, for display."""

    task_id: str
    """The log's own task id. Unpredictable to Steward — each worker resolves its own — which is why it is carried rather than computed (execution.md, *`eval-set.json` must be written incrementally*)."""

    eval_id: str

    mtime: float | None
    """When the file was last written, in **milliseconds** since the epoch, as `EvalLogInfo` reports it.

    For a finished log this is when something last *changed* it, and an operator invalidating samples in it is the only thing that does — which makes it the one record of when they acted. `None` when the filesystem does not report one.
    """

    headline: float | None = None
    """The one number worth putting in a table, **as the task declared it**.

    This used to be a Steward convention — the first metric of the first score — because nothing in a log marked a metric as primary and every reader rendering a task × model table invented its own rule. Inspect answers it now: a task declares `headline_metric`, scoring resolves it onto `EvalResults.headline`, and `inspect_ai.log.headline_metric` reads whichever of the two a given log carries. So Steward reads the declaration where there is one and gets the old convention where there is not, which is exactly the fallback the resolver applies. `headline_name` still says which metric it landed on, because a number in a column is not self-describing either way.
    """

    headline_name: str | None = None
    """Which metric `headline` is, as `<score>/<metric>`."""

    headline_spec: dict[str, Any] | None = None
    """The task's own headline declaration, `eval.headline_metric` as a plain mapping, or `None` where it declared none.

    Carried beside the resolved value because a running log has no results to resolve against, and the interim figures a worker computes mid-run have to be read by the same declaration the final ones will be (`_tend.progress`).
    """

    selection: dict[str, Any] = field(default_factory=dict[str, Any])
    """Which samples this log ran — `limit`, `sample_id` and `sample_shuffle`, from `eval.config`, whichever were set.

    **Which samples ran, where `total_samples` only says how many.** All three are identity-neutral, so a run that changes one produces logs the manifest still pairs with its tasks — and a `(0, 5)` limit changed to `(5, 10)`, or a reshuffle, keeps the count identical too. Carried so `_reshaped` can tell *these five samples* from *five samples*.

    A mapping rather than a tuple because this survives a round trip through the attempt cache, where a tuple would come back a list and compare unequal to the one just read.
    """

    sandbox: str | None = None
    """The sandbox this log ran under, as `type` or `type:config`, from `eval.sandbox`.

    **The sandbox as resolved, which is not always the sandbox as asked for.** `--sandbox docker` becomes `docker:compose.yaml` where the task directory holds one, so this compares cleanly against an override that named a config and only on its type against one that did not (`_redirected`).
    """

    model_base_url: str | None = None
    """The gateway this log's model calls went to, from `eval.model_base_url`."""

    limits: dict[str, int] = field(default_factory=dict[str, int])
    """The per-sample budgets this log ran under, from `eval.config` — `turns`, `messages`, `tokens`, `time`, `working`, `cost`, whichever were set.

    Carried because *usage* comes from the control channel and the *limit* does not: `inspect ctl config` reports retune overrides rather than the task's declared values, so the denominator of a `115/300t` column can only come from here.
    """

    error_traceback: str | None = None
    """The traceback of the error that halted the eval, from `header.error`.

    Beside `error` because the two answer different questions: the message is display, the traceback is identity — a task that finished `status="error"` classes on its exception's type and raising frame (`classify.task_error_class`) with no read beyond the header this record already came from.
    """

    run_id: str = ""
    """The `eval()` call that wrote this log (`eval.run_id`). A dynamic task's log has the same `run_id` as the log of every other task of that call, its creator's among them, which is how it is tied to the run (`call_logs`)."""

    dynamic: bool = False
    """Whether this is the log of a dynamic task: a task that was added to a running eval (`enqueue_task()`) and so is not in the definition.

    Set for fed tasks only, by the dataset name `samples_from_handle`, because a fed task is the only kind of dynamic task Inspect marks in the log. A fed task gets each sample from its creator through a handle, so only the creator can run one of its samples again, and the number of samples is not known in advance.
    """

    model: str = ""
    """The model the log's task ran under (`eval.model`).

    Carried for a dynamic task, whose log is the only record of it: a dynamic task runs under the model of the task that added it unless it sets one of its own, and it has no manifest row to say which. Its row and its display key are named from this log (`TaskObservation.key`, `_tend.progress`).
    """

    @property
    def errored_samples(self) -> int:
        """Samples that ran and failed.

        Nonzero is normal rather than exceptional: worker mode forces `fail_on_error=False`, so a task finishes `success` carrying whatever residue of errored samples it accumulated (execution.md, *Recovery*).
        """
        return max(0, self.total_samples - self.completed_samples)


@dataclass(frozen=True)
class UnreadableLog:
    """A file the run's results depend on and that could not be read.

    A log, ordinarily. Also a scan directory's compacted rows, which are a second thing a signature covers and a second hole nobody can size: a parquet that will not read is indistinguishable from a scanner that flagged nothing, and *nothing was flagged* is exactly the answer a signoff must not be allowed to assume.
    """

    location: str
    reason: str

    what: str = "a log"
    """What the file was being read as, for the item's sentence. The only reason this is a field is that the sentence is read by an operator deciding whether to acknowledge it, and *could not be read as a log* over a `.parquet` sends them to look for the wrong thing."""


@dataclass(frozen=True)
class ObservedLogs:
    """What a log directory contains, grouped by task identifier."""

    log_dir: str

    attempts: dict[str, list[LogAttempt]] = field(
        default_factory=dict[str, list[LogAttempt]]
    )
    """Attempts per identifier, newest first by `created`, and where two were created in the same second the more complete copy first (`_recency`)."""

    unreadable: list[UnreadableLog] = field(default_factory=list[UnreadableLog])

    @property
    def intact(self) -> bool:
        return not self.unreadable

    @property
    def count(self) -> int:
        """Total logs read."""
        return sum(len(attempts) for attempts in self.attempts.values())

    @property
    def locations(self) -> list[str]:
        """Every log this observation covers, readable or not.

        The directory as it stood, which is what a cache of it has to be narrowed to — an entry for a log that has since been archived is an entry nothing will ever ask for again.
        """
        return [
            attempt.location
            for attempts in self.attempts.values()
            for attempt in attempts
        ] + [log.location for log in self.unreadable]

    def with_attempts(self, more: Iterable[LogAttempt]) -> "ObservedLogs":
        """This directory as it would read with more logs in it.

        How a launch asks about the directory its restore will leave behind: the logs that are here, plus the archived logs it is about to move back (`_launch.delta`). Observing that, and not the directory as it stands, is what lets the launch's delta and the tend that follows it reach one verdict on every dynamic task's log. The unreadable files are this directory's own.

        Args:
            more: Logs read from another directory, each kept under its own location.

        Returns:
            An observation of this directory's logs and `more` together, newest first per identifier.
        """
        attempts = {
            identifier: list(logs) for identifier, logs in self.attempts.items()
        }
        for attempt in more:
            attempts.setdefault(attempt.identifier, []).append(attempt)
        for logs in attempts.values():
            logs.sort(key=_recency, reverse=True)
        return replace(self, attempts=attempts)

    def current(self, identifier: str) -> LogAttempt | None:
        """The attempt that counts for an identifier.

        The latest *successful* attempt wins, falling back to the newest attempt when none succeeded. Deliberately not upstream's rule, which takes the newest by file mtime whatever its status: mtime is rewritten by restoring a log from the archive, and a re-run that errored should not displace a good result (execution.md, *Multiple logs per task*).

        **Recency is the whole rule here, because nothing else is available.** A directory read without a manifest — `logs-archive/`, or an orphan's attempts — has no question to compare a log against. Where there *is* a manifest, `current_attempt` asks the better one first and applies this rule to what is left.

        **For a dynamic task this is the one log its eval wrote.** A dynamic task is never retried, so several files under its identifier are copies of that one log taken at different moments, and the first of them in `attempts` is the most complete (`_recency`). The archive of a workspace that an earlier Steward release ran can hold such copies, and a launch brings back this one only (`_launch.delta`).
        """
        return _elect(self.attempts.get(identifier, []))

    def superseded(self, identifier: str) -> list[LogAttempt]:
        """Every attempt for an identifier other than the current one."""
        current = self.current(identifier)
        return [
            attempt
            for attempt in self.attempts.get(identifier, [])
            if attempt is not current
        ]


class TaskState(StrEnum):
    """What a task's logs say about it.

    Deliberately the domain of `reconcile`'s actions rather than a taxonomy of log conditions: each value maps to one thing to do.
    """

    COMPLETE = "complete"
    """Enough has been done. Leave it alone."""

    INCOMPLETE = "incomplete"
    """A log exists and more work is needed. Resume it — subject to nothing already running, which the in-flight record answers."""

    MISSING = "missing"
    """No log at all. Spawn it fresh."""

    DYNAMIC = "dynamic"
    """The logs of a dynamic task that a tend keeps. A dynamic task is never scheduled, and while it is in this state no tend archives its logs. `TaskObservation.run_match` says why they stay. A manifest task's log was written by the same `eval()` call, so they belong to the run, and signoff keeps them too. Or no such log was read while a log in the directory is unreadable, so they are kept until that log reads, is removed, or is signed over."""

    ORPHANED = "orphaned"
    """A log whose identifier is not in the current definition, and for a dynamic task one that no manifest task's log was written with in a directory that read whole. Archive it."""


class RunMatch(StrEnum):
    """What the logs of a dynamic task's `eval()` call say about whether its log belongs to the run.

    A detail of a dynamic task's observation, beside its state: `MATCHED` and `UNDETERMINED` are both `TaskState.DYNAMIC` because a tend keeps both, and only a `MATCHED` log is known to hold samples of the run.
    """

    MATCHED = "matched"
    """A log of its `eval()` call is the log of a manifest task, so the log belongs to the run."""

    UNDETERMINED = "undetermined"
    """No log of its `eval()` call that was read is the log of a manifest task, and a log in the directory could not be read. The unreadable log may be one, so the log is kept, and nothing in it is reported as the run's. `TaskObservation.waiting_on` names the files it is kept for."""

    UNMATCHED = "unmatched"
    """Every log in the directory was read, and none of its `eval()` call is the log of a manifest task: each belongs to a task that was dropped from the definition, or there is none. The log is an orphan, and it leaves with those logs, which are orphans too."""


class IncompleteReason(StrEnum):
    """Why an incomplete task is incomplete.

    Reporting material, not an input to the decision: every incomplete task takes the same action.
    """

    STARTED = "started"
    """The log never finished. Whether its worker is still alive is the in-flight record's to say."""

    SHORT = "short"
    """Succeeded, but with fewer samples than the manifest calls for — raised epochs, a widened limit, or holes."""

    INVALIDATED = "invalidated"
    """Someone invalidated samples in it."""

    ERROR = "error"
    CANCELLED = "cancelled"

    NO_RESULTS = "no_results"
    """Claims success but carries no results at all."""

    RESHAPED = "reshaped"
    """Succeeded, and covers a different slice of the dataset than the run is now asking for — a different limit, a different sample selection, a different shuffle.

    The one incompleteness that is not about the log falling short. `task_identifier` ignores `limit`, `sample_id` and `sample_shuffle` on purpose, so that raising a limit resumes rather than orphaning what has run; the cost is that *changing which samples* run is invisible to it, and a count check cannot see it either once the counts agree. Without this a re-launch that reshuffles a limited run reports nothing to do and signs off on the previous subset.

    **Resumes, and that is the point.** Only the *slice* moved; every sample the log holds was answered under the settings still in force, so the ones still wanted are still good and only the difference has to run. A raised limit is the ordinary case and re-running its first ten samples would be pure waste.
    """

    REDIRECTED = "redirected"
    """Succeeded, and answered under settings the run has since pointed somewhere else — a different sandbox, a different model gateway.

    **The one reason that must not resume.** Every other kind of incompleteness leaves the log's finished samples worth keeping, so a spawn hands the worker its prior log and inspect reuses them per sample id. Here the sample *set* is unchanged and every answer in it is stale, so resuming would find all of them, reuse all of them, and complete having run nothing — the task would report as re-run and be byte-identical. So a redirected task starts fresh, and its prior log stays as a superseded attempt.

    Checked before the reasons that resume, because it outranks them: a log that is both short and redirected has to reset, and letting `SHORT` answer first would resume it.
    """


@dataclass(frozen=True)
class TaskObservation:
    """One identifier's verdict."""

    identifier: str

    state: TaskState

    task: ManifestTask | None
    """The manifest row, or `None` for a dynamic task and for an orphan."""

    reason: IncompleteReason | None = None

    current: LogAttempt | None = None
    superseded: list[LogAttempt] = field(default_factory=list[LogAttempt])

    required_samples: int | None = None
    """Samples × epochs the manifest calls for (`None` for a dynamic task and for an orphan)."""

    call_logs: tuple[LogAttempt, ...] = ()
    """For a dynamic task, the logs its logs go with (`call_logs`), oldest first: every log of a task that is not dynamic that the same `eval()` call wrote, the log of the task that added it among them. Empty for any other task, and for a dynamic task with no such log in the directory.

    The link every decision about a dynamic task's log is made from. Its log is kept while one of these is a manifest task's log (`run_match`), is left alone while a live worker is running the task one of them belongs to (`_schedule.reconcile`), keeps these in the signed directory with it (`_signoff.curate`), and comes back from the archive when one of these is, or is restored as, a manifest task's log in the directory (`_launch.delta`).
    """

    run_match: RunMatch | None = None
    """For a dynamic task, what `call_logs` say about whether its log belongs to the run. `None` for any other task."""

    waiting_on: tuple[str, ...] = ()
    """For a dynamic task whose `run_match` is `UNDETERMINED`, the locations of the unreadable files it is kept for: every file in the directory that could not be read, since any of them may be the log of a manifest task of its `eval()` call. Empty for any other task."""

    @property
    def dynamic(self) -> bool:
        """Whether these are the logs of a dynamic task, whatever has happened to its creator.

        True of the log itself, so it does not change when a relaunch drops the tasks it ran with and the state goes from `DYNAMIC` to `ORPHANED`, or when a log in the directory stops reading. It is the question to ask about what the log is: the log of a task that its creator started and no worker was given, so one that is never scheduled and never retried. Whether its samples are reported with the run is a second question (`run_dynamic`). It is true only of a task fed through a handle, the one kind of dynamic task Inspect marks in the log, so it is not the question the tuning loop asks, which leaves out every task a worker was not given (`_tend.turn._signals`).
        """
        return self.run_match is not None

    @property
    def run_dynamic(self) -> bool:
        """Whether these are the logs of a dynamic task that is known to belong to the run (`belongs_to_run`).

        The one population of dynamic work that is reported: its errored samples are classed, and its samples are the ones in the dynamic clause of the totals line and in the scoring note's sentence about dynamic tasks. False for a dynamic task's log kept only because a log is unreadable, and for one whose `eval()` call has no task left in the definition.
        """
        return belongs_to_run(self.run_match)

    @property
    def counted(self) -> bool:
        """Whether this is one of the run's tasks, so that the samples of its current log are the run's results.

        True for a task in the manifest. False for a dynamic task, whose log is kept with the run and shown, and for an orphan, whose log is leaving. Every figure that describes the run's results (the task count, the sample totals, the scoring note, scan coverage, what a signature covers and what is published) asks this one question, so that a log being present in the directory is never read as its samples counting.
        """
        return self.task is not None

    @property
    def attempts(self) -> list[LogAttempt]:
        """Every log of this task, oldest first."""
        attempts = list(self.superseded)
        if self.current is not None:
            attempts.append(self.current)
        return sorted(attempts, key=lambda attempt: attempt.created)

    @property
    def key(self) -> str:
        """Human-facing display key: the manifest's for a task in the definition, and one built from the log for a task with no manifest row.

        **A dynamic task is named by its task name and its task id** (`rollouts (task kZq8NHWLUE3U)`). A creator can add any number of tasks under one name, and the task id is what Inspect gives each of them afresh, so it is the one thing in the log that tells two apart. It does not change from tend to tend, it is in the log's file name, and `inspect ctl` takes it as `TASK`. The key is the same whatever the state of the log, so a statement that names the task (an item, a heading in `analysis.md`) names it the same way for as long as the log is in the directory. A table shows the bare name where no other row has it (`_tend.progress.short_keys`).

        An orphan is named by its log's task name alone.
        """
        if self.task is not None:
            return self.task.key
        if self.current is None:
            return self.identifier
        if self.dynamic:
            return f"{self.current.task} (task {self.current.task_id[:TASK_ID_SHOWN]})"
        return self.current.task

    @property
    def observed_samples(self) -> int:
        return self.current.total_samples if self.current is not None else 0

    @property
    def errored_samples(self) -> int:
        return self.current.errored_samples if self.current is not None else 0


@dataclass(frozen=True)
class ObservedTasks:
    """A manifest read against a log directory."""

    tasks: list[TaskObservation]
    """One per manifest task, in manifest order, followed by the dynamic tasks and the orphans."""

    unreadable: list[UnreadableLog] = field(default_factory=list[UnreadableLog])

    def by_state(self, state: TaskState) -> list[TaskObservation]:
        return [task for task in self.tasks if task.state == state]

    @property
    def counted(self) -> list[TaskObservation]:
        """The run's tasks (`TaskObservation.counted`), in manifest order."""
        return [task for task in self.tasks if task.counted]


async def observe_logs_async(
    log_dir: str | Path,
    *,
    concurrency: int = DEFAULT_READ_CONCURRENCY,
    cache: "AttemptCache | None" = None,
) -> ObservedLogs:
    """Read a log directory into attempts grouped by task identifier.

    Reads headers only, and reads them concurrently — which matters for the `.eval` format Inspect writes by default, where a header read genuinely awaits on I/O, and matters most when `log_dir` is remote.

    Args:
        log_dir: Directory to read. A directory that does not exist is an empty observation.
        concurrency: Headers to read at once.
        cache: Attempts already known from a previous turn, consulted per file against the listing's modification time and size. Filled in as this turn reads, and narrowed to what the listing still names, so the caller can write it back. Omitted, every header is read.

    Returns:
        Attempts per identifier and one entry per file that could not be read.
    """
    log_dir = str(log_dir)

    # not recursive: a log directory is flat by design, and scan output lives
    # in a subdirectory of it (execution.md, *One flat directory*)
    infos = await list_eval_logs_async(log_dir, recursive=False)

    semaphore = asyncio.Semaphore(concurrency)

    async def read(info: EvalLogInfo) -> LogAttempt | UnreadableLog:
        if cache is not None and (known := cache.get(info)) is not None:
            return known
        async with semaphore:
            try:
                header = await read_eval_log_async(info, header_only=True)
            except Exception as ex:
                return UnreadableLog(
                    location=info.name, reason=f"{type(ex).__name__}: {ex}"
                )
        attempt = _attempt(info.name, info.mtime, header)
        if cache is not None:
            cache.put(info, attempt)
        return attempt

    results = await asyncio.gather(*(read(info) for info in infos))

    attempts: dict[str, list[LogAttempt]] = {}
    unreadable: list[UnreadableLog] = []
    for result in results:
        if isinstance(result, UnreadableLog):
            unreadable.append(result)
        else:
            attempts.setdefault(result.identifier, []).append(result)

    for identifier in attempts:
        attempts[identifier].sort(key=_recency, reverse=True)

    return ObservedLogs(
        log_dir=log_dir,
        attempts=attempts,
        unreadable=sorted(unreadable, key=lambda log: log.location),
    )


def observe_logs(
    log_dir: str | Path,
    *,
    concurrency: int = DEFAULT_READ_CONCURRENCY,
    cache: "AttemptCache | None" = None,
) -> ObservedLogs:
    """Read a log directory into attempts grouped by task identifier.

    Args:
        log_dir: Directory to read. A directory that does not exist is an empty observation.
        concurrency: Headers to read at once.
        cache: Attempts already known from a previous turn. See `observe_logs_async`.

    Returns:
        Attempts per identifier and one entry per file that could not be read.
    """
    return asyncio.run(
        observe_logs_async(log_dir, concurrency=concurrency, cache=cache)
    )


def observe_tasks(manifest: Manifest, logs: ObservedLogs) -> ObservedTasks:
    """Classify a manifest's tasks against a log directory.

    Pure: no clock, no filesystem, no processes.

    Args:
        manifest: Desired state, read from the definition.
        logs: The log directory, as `observe_logs` read it.

    Returns:
        One observation per manifest task, in manifest order, followed by one per identifier found in the directory that the manifest does not name.
    """
    tasks = [_observe_task(manifest, task, logs) for task in manifest.tasks]

    named = {task.identifier for task in manifest.tasks}
    written_with = call_logs(logs)
    tasks.extend(
        _observe_unnamed(identifier, logs, named, written_with)
        for identifier in sorted(logs.attempts)
        if identifier not in named
    )

    return ObservedTasks(tasks=tasks, unreadable=logs.unreadable)


def belongs_to_run(match: RunMatch | None) -> bool:
    """Whether a log with this match is a dynamic task's log that is known to belong to the run.

    The one statement of the test, for the observation of a task (`TaskObservation.run_dynamic`) and for anything that carries a task's match on without the observation, as a progress row does (`_tend.progress.TaskProgress.run_dynamic`).

    Args:
        match: A task's `TaskObservation.run_match`, which is `None` for a task that is not dynamic.
    """
    return match is RunMatch.MATCHED


def call_logs(logs: ObservedLogs) -> dict[str, tuple[LogAttempt, ...]]:
    """The logs each dynamic task's log goes with, by the location of the dynamic task's log.

    A dynamic task's log does not record which task added it, and nothing else Inspect writes does. What it records is the `eval()` call it was written by (`run_id`), which the log of the task that added it shares with the log of every other task of that call. So the logs it goes with are every log in the directory with that `run_id` that is not itself a dynamic task's log. With one task per worker that is its creator's log alone. With several tasks in one worker it is the log of every task of that `eval()` call, and its creator's is one of them, not told apart from the rest.

    This is the one definition of the link. `observe_tasks` reads a dynamic task's state from it, signoff reads from it which superseded attempts stay (`_signoff.curate`), and a launch reads from it which archived attempts come back with a restored task (`_launch.delta`). It needs no manifest, so it serves the archive, and the log directory and its archive read together, as well as the log directory.

    Args:
        logs: A directory of logs, as `observe_logs` read it.

    Returns:
        One entry per dynamic task log: the logs of its `eval()` call, oldest first, which is empty where no other log has its `run_id`.
    """
    by_run: dict[str, list[LogAttempt]] = {}
    dynamic: list[LogAttempt] = []
    for attempts in logs.attempts.values():
        for attempt in attempts:
            if attempt.dynamic:
                dynamic.append(attempt)
            else:
                by_run.setdefault(attempt.run_id, []).append(attempt)
    for written in by_run.values():
        written.sort(key=lambda attempt: (attempt.created, attempt.location))
    return {
        attempt.location: tuple(by_run.get(attempt.run_id, ())) for attempt in dynamic
    }


def _observe_unnamed(
    identifier: str,
    logs: ObservedLogs,
    named: set[str],
    written_with: dict[str, tuple[LogAttempt, ...]],
) -> TaskObservation:
    """The verdict on an identifier the manifest does not name: a dynamic task's, or an orphan's.

    **Where the logs of a dynamic task belong is decided here, for every step that keeps, archives or restores them.** They go with the logs of their `eval()` call (`call_logs`). While one of those is a manifest task's log the dynamic task is `DYNAMIC`. Otherwise its logs are orphans, like the logs of that call that were read, so the same tend archives both.

    **Nothing is called an orphan on the strength of a read that failed.** A log that could not be read may be the log of a manifest task of the same `eval()` call, and a header that did not read is the only place that would say so. One failed read is also an ordinary event: a file caught between two writes, a remote directory that did not answer. So while any log in the directory is unreadable, a dynamic task that no manifest task's log was read for is kept (`DYNAMIC`), marked `RunMatch.UNDETERMINED`, which keeps its samples out of what is reported as the run's, and carries the files it is kept for (`TaskObservation.waiting_on`). That holds whether or not other logs of its call were read: with several tasks in one worker, the log that was read can be a dropped task's while the log that was not is the creator's. Keeping the log a tend longer costs nothing, where archiving it wrongly takes a launch to undo, and until then its samples are missing from every figure. The wait ends when the file reads, when it is removed, or at a signoff that goes ahead without it (`_signoff.curate`).
    """
    attempts = logs.attempts[identifier]
    current = logs.current(identifier)
    superseded = logs.superseded(identifier)
    if not any(attempt.dynamic for attempt in attempts):
        return TaskObservation(
            identifier=identifier,
            state=TaskState.ORPHANED,
            task=None,
            current=current,
            superseded=superseded,
        )

    # one entry per log of the call, however many of the task's logs it wrote
    tied = {
        log.location: log
        for attempt in attempts
        for log in written_with.get(attempt.location, ())
    }
    if any(log.identifier in named for log in tied.values()):
        match = RunMatch.MATCHED
    elif logs.unreadable:
        match = RunMatch.UNDETERMINED
    else:
        match = RunMatch.UNMATCHED
    return TaskObservation(
        identifier=identifier,
        state=(
            TaskState.ORPHANED if match is RunMatch.UNMATCHED else TaskState.DYNAMIC
        ),
        task=None,
        current=current,
        superseded=superseded,
        call_logs=tuple(
            sorted(tied.values(), key=lambda log: (log.created, log.location))
        ),
        run_match=match,
        waiting_on=(
            tuple(log.location for log in logs.unreadable)
            if match is RunMatch.UNDETERMINED
            else ()
        ),
    )


def _observe_task(
    manifest: Manifest, task: ManifestTask, logs: ObservedLogs
) -> TaskObservation:
    required = task.samples * task.epochs
    current = current_attempt(manifest, task, logs.attempts.get(task.identifier, []))
    if current is None:
        return TaskObservation(
            identifier=task.identifier,
            state=TaskState.MISSING,
            task=task,
            required_samples=required,
        )

    reason = incomplete_reason(manifest, task, current)
    return TaskObservation(
        identifier=task.identifier,
        state=TaskState.COMPLETE if reason is None else TaskState.INCOMPLETE,
        task=task,
        reason=reason,
        current=current,
        superseded=[
            attempt
            for attempt in logs.attempts.get(task.identifier, [])
            if attempt is not current
        ],
        required_samples=required,
    )


def current_attempt(
    manifest: Manifest, task: ManifestTask, attempts: Sequence[LogAttempt]
) -> LogAttempt | None:
    """The attempt that answers for a task, once the question being asked is known.

    `ObservedLogs.current` cannot ask this — it serves directories with no manifest to compare against, so its rule is the newest successful attempt and nothing else. That rule holds until a run's shape moves and moves back: slice A, then B, then A again, where the newest success answers B and the one before it answers A. Taking the newest then re-runs work that is sitting in the directory, and for a redirect it re-runs it from nothing.

    So the shape picks which attempts can be the run's answer, and everything else — short, errored, invalidated — decides what to do with the one that is picked. **Where any attempt was produced under the shape the run is asking for, the election is held among those attempts alone**, by the manifest-free rule: the newest that succeeded, or the newest of them where none did. An attempt that answers another question never displaces one that answers this one, whatever its status. A success under another gateway or sandbox holds no sample worth keeping, and electing it starts the task from nothing. A success under another slice is ordinarily the log the attempts under this slice were resumed from, and a resumed attempt's log holds every sample of its predecessor that is still wanted (Inspect copies them in before the log's first write), so resuming from the newest attempt under this slice keeps all of that and whatever was finished since. The one election this costs anything is a slice returned to whose own attempt never finished while a later attempt under another slice did: the task resumes from its unfinished attempt and may run again samples that the other log holds. Where no attempt matches, the manifest-free rule stands over all of them: whichever log is going to be resumed is better chosen by *newest successful* than by nothing.

    **The election does not change when attempts that answer another question are added to the directory**, which is what a launch relies on. A restore brings a task back only where an archived attempt answers the shape, and may bring back other attempts with it that do not (`_launch.delta`): they are never elected, so the task carries on from the attempt that answers.

    Public because `launch` orders a restore by it: the attempt that will be elected is moved first, so a restore that stops half-way leaves a directory in which the election is already the final one.

    Args:
        manifest: Desired state, whose overrides and options say what shape is being asked for.
        task: The manifest row the attempts are paired with.
        attempts: The task's attempts, newest first.

    Returns:
        The elected attempt, or `None` where the task has none.
    """
    answering = [
        attempt for attempt in attempts if answers_shape(manifest, task, attempt)
    ]
    return _elect(answering or attempts)


def _elect(attempts: Sequence[LogAttempt]) -> LogAttempt | None:
    """The newest successful attempt of some, or the newest of them where none succeeded.

    Args:
        attempts: Attempts of one identifier, newest first.
    """
    return next(
        (attempt for attempt in attempts if attempt.status == "success"),
        attempts[0] if attempts else None,
    )


def _recency(attempt: LogAttempt) -> tuple[str, bool, float, str]:
    """The key attempts of one identifier are ordered by, greatest first.

    `created` orders attempts. The rest orders copies of one log, which share it. Inspect rewrites a log file whole each time it flushes, so a copy of a log taken while it was being written (a move that met the file mid-run, or one interrupted between its copy and its delete) is that log as it stood at an earlier moment. A copy that finished is therefore ahead of one that did not, and of two that did not, the one written later is ahead. The location makes the order total, so two readings of one directory always agree.
    """
    return (
        attempt.created,
        attempt.status != "started",
        attempt.mtime or 0.0,
        attempt.location,
    )


def incomplete_reason(
    manifest: Manifest, task: ManifestTask, attempt: LogAttempt
) -> IncompleteReason | None:
    """Why an attempt does not answer for a task, or `None` when it does.

    **The one definition of *complete*, so that nothing can hold a second one.** `observe_tasks` calls this to classify a task, and the log store's read calls it to decide whether a candidate is worth copying in — and those two answering differently is not a discrepancy, it is a launch reporting *this work does not run here* about a task the very next tend queues. A store filter written from the same ingredients but not the same code drifted exactly that way: it compared `completed_samples` where this compares `total_samples`, so a signed log carrying samples somebody accepted as errored was published by one and refused by the other.

    **A redirect answers first**, because it invalidates every sample in the log where every other reason leaves them worth resuming, so one of those must not mask it.

    Args:
        manifest: Desired state, whose overrides and options say what is being asked for.
        task: The manifest row this attempt is paired with.
        attempt: The log to judge.

    Returns:
        The reason more work is needed, or `None` where this attempt is the answer.
    """
    return (
        _redirected(manifest, attempt)
        or _incomplete_reason(attempt, task.samples * task.epochs)
        or _reshaped(manifest, task, attempt)
    )


def answers_shape(manifest: Manifest, task: ManifestTask, attempt: LogAttempt) -> bool:
    """Whether an attempt was produced under the shape the run is now asking for.

    Both halves of shape: which samples were run (`_reshaped`) and what the run talked to (`_redirected`).

    Public because `launch` asks the same question of two directories a tend does not — of `logs-archive/`, before calling a restored log a reason the work does not run again, and of `logs/`, before counting a task among those a reshape costs. Asking it there rather than re-deriving it is what keeps the launch's preview and the tend's verdict the same answer.

    Args:
        manifest: Desired state, whose overrides and options say what shape is being asked for.
        task: The manifest row this attempt is paired with.
        attempt: The log to judge.

    Returns:
        Whether the attempt's samples are answers to the question now being asked.
    """
    return (
        _redirected(manifest, attempt) is None
        and _reshaped(manifest, task, attempt) is None
    )


def _reshaped(
    manifest: Manifest, task: ManifestTask, attempt: LogAttempt
) -> IncompleteReason | None:
    """Whether the log answers the question the run is now asking.

    Compares the run's *effective* selection — the override where there is one, the definition's own value otherwise — against what the log recorded running with. Both halves matter: an override is how a re-launch changes the slice, and `options` is how an edit to the definition does, and neither moves the identifier.

    **Silent where the manifest cannot say.** A field `options` does not carry is a field a manifest captured by an older inspect never recorded, and reading its absence as `None` would call a shuffled run stale on the day the reader is upgraded — permanently, since the next run records the same nothing. So the definition side is consulted only where the key is present; an override is always comparable, because Steward wrote it.
    """
    for name in SELECTION:
        override = getattr(manifest.overrides, name, None)
        if override is None and name not in manifest.options:
            continue
        wanted = override if override is not None else manifest.options[name]
        if name == "sample_id" and wanted is not None:
            # a `task:id` selector belongs to one task, and `eval_run` strips it
            # per task before the log records what ran -- so an unresolved list
            # compares against a resolved one and never matches. Pass every task
            # name in the run, as `eval_run` does: a `prefix:` counts as a task
            # selector only when it names one of them, so a namespaced id like
            # `user:cybergym/arvo_6008` (no such task) passes through whole
            # rather than being mistaken for a selector and dropped.
            wanted = resolve_task_sample_ids(
                task.name, wanted, [row.name for row in manifest.tasks]
            )
        if _selection(wanted) != _selection(attempt.selection.get(name)):
            return IncompleteReason.RESHAPED
    return None


def _redirected(manifest: Manifest, attempt: LogAttempt) -> IncompleteReason | None:
    """Whether an override has pointed the task at something else since the log was written.

    `sandbox` and `model_base_url` are identity-neutral and plainly affect results — a different image or a different gateway is a different answer to the same question. Upstream records that gap as inherited from task identity rather than created here; what Steward can do about it is refuse to call such a log settled, and refuse to resume it (`IncompleteReason.REDIRECTED`).

    **Only an override is compared, and only against what it actually said.** The definition's own values are not in `options`, so there is nothing to compare them with — an edit to either is invisible here, as it is to the identifier. And a log records the sandbox *resolved*: `--sandbox docker` becomes `docker:compose.yaml` where the task directory holds one, so comparing the config half of a type-only override would mark every such run stale forever. A type-only override is therefore compared on its type alone; one that names a config suppresses that resolution upstream and is compared whole.
    """
    overrides = manifest.overrides
    if overrides is None:
        return None

    if (
        overrides.model_base_url is not None
        and overrides.model_base_url != attempt.model_base_url
    ):
        return IncompleteReason.REDIRECTED

    # the same normalisation `resolve_task_sandbox` applies, so that the two
    # spellings of one sandbox -- `docker` and `SandboxEnvironmentSpec("docker")`
    # -- are the one value here that they are there
    sandbox = resolve_sandbox_environment(overrides.sandbox)
    if sandbox is not None:
        recorded = attempt.sandbox
        if sandbox.config is None:
            wanted = sandbox.type
            recorded = None if recorded is None else recorded.partition(":")[0]
        else:
            wanted = f"{sandbox.type}:{sandbox.config}"
        if wanted != recorded:
            return IncompleteReason.REDIRECTED

    return None


def _selection(value: Any) -> tuple[str, ...] | None:
    """One selection value, comparable across a round trip through JSON.

    A `(0, 5)` limit is a tuple in a manifest and a list in a log header, and a `sample_id` is a scalar or a list depending on how it was said. Neither difference is a change to what runs.
    """
    if isinstance(value, (list, tuple)):
        items: list[Any] = list(cast(list[Any], value))
        return tuple(str(item) for item in items)
    return None if value is None else (str(value),)


def _incomplete_reason(
    attempt: LogAttempt, required_samples: int
) -> IncompleteReason | None:
    """Why more work is needed, or `None` when it is not.

    The same four conditions `eval_set()` applies (`list_latest_eval_logs`), with the manifest's per-task `samples` and `epochs` standing in for the `ResolvedTask` upstream's `log_samples_complete` resolves them from.
    """
    if attempt.status == "started":
        return IncompleteReason.STARTED
    if attempt.status == "error":
        return IncompleteReason.ERROR
    if attempt.status == "cancelled":
        return IncompleteReason.CANCELLED
    if attempt.invalidated:
        return IncompleteReason.INVALIDATED
    if attempt.total_samples == 0 and required_samples > 0:
        return IncompleteReason.NO_RESULTS
    if attempt.total_samples < required_samples:
        return IncompleteReason.SHORT
    return None


def read_attempt(location: str) -> LogAttempt:
    """Read one log's header as an attempt, for a log no observation covers.

    **The store is the caller, and it is the third directory to need this.** `observe_logs` answers for a *directory*, which is what `logs/` and `logs-archive/` are; a reuse store hands back individual logs from wherever it indexed them, and a launch has to ask `answers_shape` of one before copying it in. Reading a whole directory to judge one file would be the wrong shape and, for a table pointing at many prefixes, not even possible.

    Args:
        location: The log to read.

    Returns:
        The attempt, with no `mtime` — the field exists for the turn cache's staleness check, and nothing caches a log it is about to copy.

    Raises:
        OSError: The log could not be read.
        ValueError: It read and was not a log.
    """
    return _attempt(location, None, read_eval_log(location, header_only=True))


def _attempt(location: str, mtime: float | None, header: EvalLog) -> LogAttempt:
    results = header.results
    headline, headline_name = _headline(header)
    return LogAttempt(
        location=location,
        identifier=task_identifier(header, None),
        created=header.eval.created,
        status=header.status,
        invalidated=header.invalidated,
        error=header.error.message if header.error is not None else None,
        error_traceback=header.error.traceback if header.error is not None else None,
        total_samples=results.total_samples if results is not None else 0,
        completed_samples=results.completed_samples if results is not None else 0,
        epochs=header.eval.config.epochs,
        task=header.eval.task,
        task_id=header.eval.task_id,
        eval_id=header.eval.eval_id,
        mtime=mtime,
        headline=headline,
        headline_name=headline_name,
        headline_spec=(
            header.eval.headline_metric.model_dump(exclude_none=True)
            if header.eval.headline_metric is not None
            else None
        ),
        selection={
            name: value
            for name, value in (
                ("limit", header.eval.config.limit),
                ("sample_id", header.eval.config.sample_id),
                ("sample_shuffle", header.eval.config.sample_shuffle),
            )
            if value is not None
        },
        sandbox=_sandbox(header),
        model_base_url=header.eval.model_base_url,
        limits=_limits(header),
        run_id=header.eval.run_id,
        # a fed task is the only kind of dynamic task Inspect marks in the log
        dynamic=header.eval.dataset.name == HANDLE_DATASET_NAME,
        model=header.eval.model,
    )


def _sandbox(header: EvalLog) -> str | None:
    """The log's sandbox in the `type:config` form the command line uses.

    Spelled out rather than `str(spec)`, which is pydantic's repr (`type='docker' config=None`) and would compare against nothing.
    """
    sandbox = header.eval.sandbox
    if sandbox is None:
        return None
    if sandbox.config is None:
        return sandbox.type
    return f"{sandbox.type}:{sandbox.config}"


def _headline(header: EvalLog) -> tuple[float | None, str | None]:
    """The metric the task declared, or the first metric of the first score.

    Both come from `headline_metric`, which reads the headline resolved at scoring time, falls back to the task's declaration for a log written before that existed, and falls back again to the convention when nothing was declared. Steward applies no rule of its own: two readers of one log agreeing is the whole point of the field, and a second opinion here would be the disagreement it was added to end.
    """
    resolved = headline_metric(header)
    if resolved is None:
        return None, None
    return float(resolved.metric.value), f"{resolved.score.name}/{resolved.name}"


LIMITS = {
    "turns": "turn_limit",
    "messages": "message_limit",
    "tokens": "token_limit",
    "time": "time_limit",
    "working": "working_limit",
    "cost": "cost_limit",
}
"""Per-sample budgets: the name a column is labelled with, and the `EvalConfig` field it comes from.

Spelled out rather than derived by appending `_limit`, because the two do not agree — a *turn* limit is `turn_limit` and its column is `turns` — and a name built by concatenation reads every one of these as absent without saying so.
"""


def _limits(header: EvalLog) -> dict[str, int]:
    """Whichever per-sample budgets the task declared."""
    config = header.eval.config
    declared = {name: getattr(config, field, None) for name, field in LIMITS.items()}
    return {
        name: int(value)
        for name, value in declared.items()
        if isinstance(value, float | int) and not isinstance(value, bool) and value > 0
    }
