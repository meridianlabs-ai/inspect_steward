"""One row per task: how far it has got, and how hard it is working.

The counts a turn already computes answer *what is Steward doing* — two to spawn, one to archive. They do not answer the question anybody actually opens a status view to ask, which is **how is the run going**, and that question is about samples rather than tasks. A sweep of four tasks is four rows either way; the difference is whether a row says `incomplete` or `37/502  20%  83r  63q`.

**Every column comes from something already being read.** Sample counts, the headline metric, and the per-sample budgets are in the log header, which observation reads anyway and the cache now mostly skips. Live counts, in-flight totals, and the model connection pool come from the running worker's own socket, which is only consulted when something is actually running. A finished campaign costs one directory listing.

**Settled and live rows are the same shape, filled from different places.** A task whose worker has exited is described entirely by its log; one still running is described by its log for the denominators and by its process for everything that moves. Both produce a `TaskProgress`, so the renderer has no branch and the two cannot drift apart in what they report.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from inspect_ai.log import EvalMetric, EvalResults, EvalScore, HeadlineMetric

# private, deliberately: the rule that turns a declaration into one metric is
# Inspect's, and `observe._headline` says why Steward must not keep a second
# one. `headline_metric` reads only a log with results, which a running task
# has not got; exporting this is the upstream ask
from inspect_ai.log._headline import resolve_headline_metric

from .._evalset.display import KeyParts, ShortKeys, shorten_keys
from .._evalset.instances import ClassedLog
from .._evalset.observe import (
    LogAttempt,
    ObservedTasks,
    RunMatch,
    TaskObservation,
    TaskState,
    belongs_to_run,
)
from .._util.size import format_bytes
from .._worker import (
    LiveFleet,
    LiveParked,
    LiveStuck,
    LiveTask,
    ProcessUsage,
    process_usage,
)
from .coverage import TaskCoverage

SUFFIX = {
    "turns": "t",
    "messages": "m",
    "tokens": "tk",
    "time": "s",
    "working": "w",
    "cost": "$",
}
"""What a budget is labelled with, so a limit column says which limit it is showing without a header.

`tk` rather than `k` for tokens, because the counts are abbreviated and `10Mk` reads as a unit prefix rather than as a noun.
"""

ORDER = ("turns", "tokens", "messages", "cost", "working", "time")
"""Which budget a row shows when a task declared several, most telling first.

**One column, not one per limit.** A task declaring a turn limit and a token limit is not asking a reader to pick between two numbers, and a table wide enough for six of them is a table nobody reads on a phone.

The order is by how directly the budget describes the *work*: turns and tokens are what an agent spends, messages is a proxy for turns, and the three at the end are wall-clock and money — real ceilings, but ones that say more about the machine than about the task. Ordered rather than chosen by whichever is closest to tripping, because a column that changes which limit it reports between one turn and the next is not a column a reader can follow.
"""


@dataclass(frozen=True)
class Budget:
    """A per-sample limit and how far the typical running sample has got against it."""

    name: str
    used: int
    limit: int

    @property
    def suffix(self) -> str:
        return SUFFIX.get(self.name, "?")

    @property
    def fraction(self) -> float:
        return self.used / self.limit if self.limit else 0.0

    @property
    def text(self) -> str:
        """The cell, as a table renders it — `122/200t`, `1.1M/10Mtk`.

        Flush against the number, like `83r` and `63q` in the columns to its left. The whole cell is one quantity and the space made it read as two.
        """
        if self.name in ("time", "working"):
            return f"{self.used}/{self.limit}{self.suffix}"
        return f"{compact(self.used)}/{compact(self.limit)}{self.suffix}"


def compact(value: int) -> str:
    """A count short enough for a column: `122`, `48k`, `1.1M`.

    Token budgets run to seven and eight digits, and a cell reading `1143820/10000000` costs more width than the rest of the row together while being harder to compare against the limit beside it than `1.1M/10M` is.
    """
    for unit, scale in (("M", 1_000_000), ("k", 1_000)):
        if value >= scale:
            scaled = value / scale
            return f"{scaled:.1f}{unit}" if scaled < 10 else f"{round(scaled)}{unit}"
    return str(value)


@dataclass(frozen=True)
class TaskProgress:
    """One task's row."""

    key: str
    """Display key — name, args, and model, as the manifest computed it, or a dynamic task's name and task id (`TaskObservation.key`). Unique across the run, and usually longer than a reader needs; `short_keys` shortens it against the rows actually on screen."""

    name: str | None = None
    solver: str | None = None
    model: str | None = None
    """The key still in pieces, so shortening does not have to parse back out of a string it built. From the manifest row for a task in the definition. A dynamic task has no manifest row, and its name and model are its log's (`LogAttempt.task`, `LogAttempt.model`). `None` for an orphan."""

    state: TaskState = TaskState.MISSING
    identifier: str = ""

    run_match: RunMatch | None = None
    """For a dynamic task's row, whether its log is known to belong to the run (`TaskObservation.run_match`). `None` for any other row."""

    completed: int = 0
    """Samples finished without error."""

    total: int = 0
    """Samples the task comprises."""

    errored: int = 0
    running: int = 0

    queued: int = 0
    """Samples not started yet — the worker's own count where one is answering, and what the counts leave over where none is."""

    headline: float | None = None
    headline_name: str | None = None
    """The metric in the score column, and which metric it is. Declared by the task where it says — see `LogAttempt.headline`."""

    interim: int | None = None
    """How many scored samples `headline` describes while the task runs, or `None` for the final figure.

    An interim figure comes from the worker's completed-only scoring pass — the task's own metrics and reducers over the samples scored so far — and moves as samples land. The final figure replaces it when the log does.
    """

    budget: Budget | None = None
    """The per-sample limit worth showing, and how far into it a typical running sample is. `None` when the task declared no limit anything can be measured against, or when nothing is running to have spent any."""

    connections: tuple[int, int | None] | None = None
    """Model connections in use and the pool's ceiling, for a running task."""

    parked: LiveParked = field(default_factory=LiveParked)
    """Samples of this task waiting on an operator. Empty for anything not running.

    Not a column — a park is a *decision somebody owes*, so it becomes an item rather than a number in a table, and the row is only how it gets here. Carried per task rather than per worker because that is what an operator recognises: a packed worker holding two parked tasks is two decisions.
    """

    stuck: LiveStuck = field(default_factory=LiveStuck)
    """Samples of this task that have stopped moving. Empty for anything not running.

    Like `parked`, not a column — a stuck sample is an escalation ladder somebody has to climb, so it becomes an item, and the row is only how it gets here.
    """

    task_id: str = ""
    """The control channel's id for this task, or empty where no worker answered.

    Here for the stuck item's ladder and nothing else: every `inspect ctl sample` directive takes this selector, so it is what turns *this sample stopped* into a command a reader can run.
    """

    pid: int = 0
    """The worker running this task, or `0` where none is.

    Here for the park and nothing else: an ACP socket is discovered by pid, so this is what turns *somebody is waiting* into an address they can be answered at.
    """

    live: bool = False
    """Whether a worker answered for this row. When false the numbers are the log's last word rather than the present tense."""

    unavailable: str | None = None
    """Why a running worker could not be read — `busy`, `gone`. The row still renders from its log."""

    scanned: TaskCoverage | None = None
    """How many of this row's landed samples every scanner has answered for, or `None` where the run scans nothing.

    A column rather than a note, because the question it answers is per task: a worker that died between logging its samples and scanning them leaves one row short and the rest whole, and a run-wide figure cannot say which.
    """

    @property
    def fraction(self) -> float:
        return self.completed / self.total if self.total else 0.0

    @property
    def counted(self) -> bool:
        """Whether this row's samples are the run's results: the row of a task in the manifest (`TaskObservation.counted`).

        Read off the state, which is `DYNAMIC` or `ORPHANED` for exactly the rows with no manifest task. Such a row is shown in every table, and its samples are left out of every figure about the run as a whole (`Progress`).
        """
        return self.state not in (TaskState.DYNAMIC, TaskState.ORPHANED)

    @property
    def run_dynamic(self) -> bool:
        """Whether this row's samples are the run's dynamic work: the row of a dynamic task whose log is known to belong to the run (`TaskObservation.run_dynamic`).

        These are the rows whose errored samples are classed, so they are the rows the dynamic clause of the totals line and the scoring note's sentence about dynamic tasks are over. Never true of a row that is `counted`: only a dynamic task has a match, and its state is `DYNAMIC` whenever the match says it belongs.
        """
        return belongs_to_run(self.run_match)


def task_progress(
    observed: ObservedTasks,
    fleet: LiveFleet,
    coverage: Mapping[str, TaskCoverage] | None = None,
    classed: Mapping[str, ClassedLog] | None = None,
) -> list[TaskProgress]:
    """One row per task, in manifest order then orphans.

    Args:
        observed: The log directory read against the manifest.
        fleet: What the running workers reported, empty when none are.
        coverage: Per task, how many of its landed samples the scanners reached. Omitted for a run that scans nothing, which is what takes the column off the table.
        classed: Per log whose sample summaries were read whole, what that read kept (`Detection.logs`). An abandoned log never wrote the counts into its header and has no worker to report them, so its row takes them from here.

    Returns:
        A row per observed task.
    """
    return [
        _row(
            task,
            fleet.tasks.get(task.identifier),
            (coverage or {}).get(task.identifier),
            classed or {},
        )
        for task in observed.tasks
    ]


@dataclass(frozen=True)
class TaskResources:
    """One running task: what it has met on the way, and its share of what its worker costs.

    Refusals and retries are the task's own, read off its worker's control socket. Memory and CPU are the *process's*, and a packed worker holds several tasks in one process — so each task is given an even share, which sums to the fleet total and never shows a task more than its process. Exact for the ordinary one-task worker, honest enough at a glance for a packed one, and the per-process figure is still in `ProcessUsage` for anyone who needs it.
    """

    identifier: str
    refusals: int
    http_retries: int
    rss: int
    """Resident memory in bytes, this task's share."""
    cores: float
    """Cores' worth of CPU since the worker started, this task's share."""


@dataclass(frozen=True)
class Live:
    """What only a running process can say, and nothing writes down.

    A block rather than more columns, because none of it is per task in the way the table is: refusals and retries are per task but meaningless once one finishes, and memory and CPU are per *process*, which a packed worker shares between tasks. Summing either down a column would answer a question nobody asked.

    Everything here is **live-only** and every rendering of it says so. Inspect records neither refusals nor HTTP retries in an eval log, so a total built from them describes the tasks running at this instant — and one that *falls* as tasks complete reads as a problem resolving itself when it is only work finishing (agent.md §4.2).
    """

    tasks: int
    """Tasks a worker reports running (`LiveTask.running`), which is the denominator for the tallies below and for nothing else."""

    refusals: int
    http_retries: int

    unavailable: int = 0
    """Running tasks whose worker did not answer.

    Counted and named rather than dropped, for the reason every other omission in this summary is: `0 refusals` over a fleet where nothing answered is a claim about the run, and the reading that produced it made no such claim.
    """

    resources: tuple[TaskResources, ...] = ()
    """Per running task, in fleet order — the `**resources**` table's rows."""

    usage: ProcessUsage = field(default_factory=ProcessUsage)
    """What the live processes are costing the machine, counted once per pid.

    **Measured over every worker Steward believes is alive, not only the ones that answered.** A busy worker is exactly the one whose memory is worth knowing, and its resident set comes from the kernel rather than from the socket it is too busy to serve — so its silence costs the tallies above and must not cost this. It also covers a worker that has not bound a control socket yet, which is the fleet's first seconds, when the figure is climbing fastest.
    """

    @property
    def figures(self) -> str:
        """The block as one line, which both renderings put their own label in front of.

        Here rather than in either renderer, for the reason the item type exists: two hand-written versions of the same figures are two chances to disagree, and the summary is required to say the same thing in a terminal and in a document.
        """
        parts: list[str] = []
        if self.tasks:
            parts += [
                f"{self.tasks} task{'' if self.tasks == 1 else 's'}",
                f"{self.refusals} refusals",
                f"{self.http_retries} HTTP retries",
            ]
        if self.unavailable:
            parts.append(f"{self.unavailable} not answering")
        if self.usage.processes:
            processes = self.usage.processes
            parts.append(
                f"{format_bytes(self.usage.rss)} across {processes} "
                f"process{'' if processes == 1 else 'es'}"
            )
            parts.append(f"{self.usage.cores:.1f} cores, average since start")
        return " · ".join(parts)


LIVE_ONLY = (
    "Live only: refusals and HTTP retries are recorded in no eval log, so these "
    "describe the tasks running right now and fall as tasks finish."
)
"""The caveat that has to travel with the block, in one place so both renderings carry the same one.

Not a nicety. Every figure in the block is about *what is running*, so all of them shrink as a run completes — and a reader watching refusals drop from forty to zero will read a problem resolving itself when what happened is that the work finished (agent.md §4.2).
"""


def live_totals(fleet: LiveFleet, pids: Iterable[int] = ()) -> Live | None:
    """The fleet's live block, or `None` where nothing is running.

    **Two populations, because the two kinds of figure fail independently.** A refusal count comes from a worker's control socket, so a worker that did not answer contributes *no* refusals rather than zero of them — and is counted as unavailable instead. Resident memory comes from the kernel, which answers for a busy worker exactly as readily as for an idle one, so usage is measured over every process Steward believes is alive.

    Conflating the two is what made a fleet of eight busy workers render as *nothing is running* and fall back to a startup projection while eight processes held real memory.

    Args:
        fleet: What the running workers reported.
        pids: Every worker Steward believes is alive, whether or not it answered. Deduplicated downstream, since a packed worker reports a row per task and all of them name one process.

    Returns:
        The block, or `None` when nothing is running to describe.
    """
    listed = list(fleet.tasks.values())
    # a task its worker has finished and still lists is neither running nor
    # unanswered: it has no place in the tallies and takes no share of its
    # process, which the tasks still running in it are what is using
    running = [task for task in listed if task.running]
    usage = process_usage(
        [*pids, *(task.pid for task in listed if task.unavailable is None)]
    )
    if not running and not usage.processes:
        return None
    held: dict[int, int] = {}
    for task in running:
        held[task.pid] = held.get(task.pid, 0) + 1
    return Live(
        tasks=len(running),
        refusals=sum(task.refusals for task in running),
        http_retries=sum(task.http_retries for task in running),
        unavailable=sum(1 for task in listed if task.unavailable is not None),
        resources=tuple(
            TaskResources(
                identifier=task.identifier,
                refusals=task.refusals,
                http_retries=task.http_retries,
                rss=usage.rss_by_pid.get(task.pid, 0) // held[task.pid],
                cores=usage.cores_by_pid.get(task.pid, 0.0) / held[task.pid],
            )
            for task in running
        ),
        usage=usage,
    )


def _row(
    task: TaskObservation,
    live: LiveTask | None,
    scanned: TaskCoverage | None,
    classed: Mapping[str, ClassedLog],
) -> TaskProgress:
    attempt = task.current
    answered = live is not None and live.unavailable is None
    # what is moving, as against what was counted: a task its worker has
    # finished and still lists has its final counts and nothing in flight
    running = live is not None and live.running

    completed, total, errored = _counts(
        task, attempt, live if answered else None, classed
    )
    headline, headline_name, interim = _headline(attempt, live if answered else None)
    name, solver, model = _key_parts(task)
    return TaskProgress(
        scanned=scanned,
        key=task.key,
        name=name,
        solver=solver,
        model=model,
        state=task.state,
        identifier=task.identifier,
        run_match=task.run_match,
        completed=completed,
        total=total,
        errored=errored,
        running=live.samples.in_flight if answered and live is not None else 0,
        queued=_queued(task, live if answered else None, completed, total, errored),
        headline=headline,
        headline_name=headline_name,
        interim=interim,
        budget=_budget(attempt, live if running else None),
        connections=(
            (live.connections.in_use, live.connections.limit)
            if running and live is not None
            else None
        ),
        parked=live.parked if answered and live is not None else LiveParked(),
        stuck=live.stuck if answered and live is not None else LiveStuck(),
        task_id=live.task_id if answered and live is not None else "",
        pid=live.pid if live is not None else 0,
        live=answered,
        unavailable=live.unavailable if live is not None else None,
    )


def _key_parts(task: TaskObservation) -> tuple[str | None, str | None, str | None]:
    """A row's task name, solver and model, which its display key is shortened from (`short_keys`).

    **From the manifest row for a task in the definition.** `display_name or name`, exactly as `compute_display_keys` builds the full key from: a task the manifest calls `Friendly Name` must not shorten to the internal name nothing else in the run ever shows.

    **From its log for a dynamic task**, which has no manifest row. The log header records the name and the model the task ran under, and that model is a fact about the row like any other row's: a dynamic task runs under its creator's model unless it sets its own. So a run whose tasks and dynamic tasks all ran under one model still has one model to name under its tables, and a dynamic task that ran under another is a row that does not share it.

    An orphan's row has none of the three.
    """
    if task.task is not None:
        return (
            task.task.display_name or task.task.name,
            task.task.solver,
            task.task.model,
        )
    if task.dynamic and task.current is not None:
        return task.current.task, None, task.current.model
    return None, None, None


def _counts(
    task: TaskObservation,
    attempt: LogAttempt | None,
    live: LiveTask | None,
    classed: Mapping[str, ClassedLog],
) -> tuple[int, int, int]:
    """Completed, total, and errored samples — from the worker when there is one.

    A running worker's own count is ahead of its log, which is buffered, so it wins wherever it exists. The manifest's `required_samples` is the denominator of last resort, because a task that has never run has no log to ask and its total is still known.

    An abandoned log has neither source: its header was never given its counts and nothing is running it. It is the one unfinished log that is read whole (`classed`), and its counts are the samples that read found, which are the samples its errors were classed from, so the row and the failure table are about the same samples.
    """
    # an orphan has no manifest row and so no required count -- its log is the
    # only thing that knows how big it was
    required = task.required_samples or 0
    if live is not None and live.samples.total:
        return live.samples.completed, live.samples.total, live.samples.errored
    if attempt is not None:
        read = classed.get(attempt.location)
        if attempt.status == "started" and read is not None:
            total = len(read.uuids)
            return total - read.errored, total, read.errored
        return (
            attempt.completed_samples,
            attempt.total_samples or required,
            attempt.errored_samples,
        )
    return 0, required, 0


def _queued(
    task: TaskObservation,
    live: LiveTask | None,
    completed: int,
    total: int,
    errored: int,
) -> int:
    """Samples this task has not started yet.

    **Derived where no worker is answering, rather than left at zero.** A worker reports its own queue and is the better source while there is one, but most of a sweep is not running at any moment — and a table where the queue column appears only for the tasks that happen to have a live worker is a column that comes and goes between one post and the next. What a reader wants from it is the same either way: how much of this is still to come.

    A task nothing will run has no queue. That is a finished task, or a task that is not counted (an orphan or a dynamic task).
    """
    if live is not None:
        return live.samples.queued
    if task.state is TaskState.COMPLETE or not task.counted:
        return 0
    return max(0, total - completed - errored)


def _headline(
    attempt: LogAttempt | None, live: LiveTask | None
) -> tuple[float | None, str | None, int | None]:
    """The score cell: the log's final figure, else the worker's interim one over the samples scored so far.

    **The final figure always wins**, and it is read off the log exactly as before. The interim is resolved from the pass's entries by Inspect's own rule, against the declaration the header carries, so the number a running row shows is the one its finished row will show once the same samples are all there is.
    """
    if attempt is not None and attempt.headline is not None:
        return attempt.headline, attempt.headline_name, None
    if live is None or live.interim is None or not live.interim.entries:
        return None, None, None
    results = EvalResults(
        scores=[
            EvalScore(
                name=entry.name,
                # the pass reports name and scorer apart, so two dict-valued
                # scorers' same-name scores stay distinct — which a headline
                # declaration naming a scorer needs to select one of them
                scorer=entry.scorer,
                reducer=entry.reducer,
                metrics={
                    key: EvalMetric(name=key, value=value)
                    for key, value in entry.metrics.items()
                },
            )
            for entry in live.interim.entries
        ]
    )
    declared = (
        HeadlineMetric.model_validate(attempt.headline_spec)
        if attempt is not None and attempt.headline_spec
        else None
    )
    resolved = resolve_headline_metric(results, declared)
    if resolved is None:
        return None, None, None
    return (
        float(resolved.metric.value),
        f"{resolved.score.name}/{resolved.name}",
        live.interim.scored,
    )


def _budget(attempt: LogAttempt | None, live: LiveTask | None) -> Budget | None:
    """The limit worth showing, of however many the task declared.

    **The first of `ORDER` the task both declared and can be measured against**, which is one column whichever combination it declared.

    **From the header and the worker together.** Turn, message and time ceilings are in the log header, which is where they were launched from and where they stay. The token ceiling comes from the worker where a worker is answering, because that one moves: `inspect ctl config` retunes it mid-run, and a formula limit's ceiling is only meaningful beside the metering rule the worker applies. Cost and working time are declared in the header and reported by nothing, so a task with only those shows no column rather than a ceiling with no progress against it.

    **Only while something is running.** Usage comes from the worker, so a settled task has a limit and no number to put against it — and rendering that as `0/30` would say *used none of thirty*, which is a claim rather than a gap. A finished task's budget is not interesting anyway: whatever it spent, it finished.
    """
    if live is None:
        return None

    limits = dict(attempt.limits) if attempt is not None else {}
    if live.usage.token_limit is not None:
        limits["tokens"] = live.usage.token_limit
    used = {
        "turns": live.usage.turns,
        "messages": live.usage.messages,
        "tokens": live.usage.tokens,
        "time": int(live.usage.seconds),
    }
    for name in ORDER:
        if name in used and (limit := limits.get(name)) is not None:
            return Budget(name=name, used=used[name], limit=limit)
    return None


@dataclass(frozen=True)
class Progress:
    """The whole run, as rows plus the totals a header line wants.

    **The rows are everything shown; the totals are over the run's results.** A row is shown for every task with a log in the directory, and only the rows of the run's own tasks (`counted`) are summed: the samples of a dynamic task are kept with the run and are not its results. A caller that wants a figure about the run reads a total here, and never sums `rows` itself.

    **Every row is in at most one population, and each population is asked for by name.** `counted` is the run's results. `dynamic` is the run's dynamic work, reported apart. `undetermined` is the dynamic tasks' logs that are not known to belong to the run, which are shown and summed nowhere. A row in none of the three is an orphan's, which is leaving the directory.
    """

    rows: list[TaskProgress] = field(default_factory=list[TaskProgress])

    live: Live | None = None
    """The live block, or `None` where nothing is running to have one.

    Absent rather than zeroed, and the distinction is the whole reason for the type: `0 refusals` about a finished campaign is a claim about the run, and there is nothing here that could support it. What takes its place is the capture's startup bound — a ceiling is the useful figure before there is an actual, and the actual is the useful one once there is.
    """

    @property
    def counted(self) -> list[TaskProgress]:
        """The rows of the run's own tasks, which every total below is over."""
        return [row for row in self.rows if row.counted]

    @property
    def dynamic(self) -> list[TaskProgress]:
        """The rows of the run's dynamic work (`TaskProgress.run_dynamic`), which `fleet_totals` and `marks_note` report apart from the run's totals.

        The dynamic tasks whose errored samples are classed, so a figure over these rows and the failure table beside it are about the same samples.
        """
        return [row for row in self.rows if row.run_dynamic]

    @property
    def undetermined(self) -> list[TaskProgress]:
        """The rows of dynamic tasks whose logs are kept only because a log in the directory is unreadable (`RunMatch.UNDETERMINED`).

        Nothing in them is reported as the run's: they are in no total, and `fleet_totals` says how many there are so that the rows on screen and the count beside them can be reconciled.
        """
        return [row for row in self.rows if row.run_match is RunMatch.UNDETERMINED]

    @property
    def completed(self) -> int:
        return sum(row.completed for row in self.counted)

    @property
    def total(self) -> int:
        return sum(row.total for row in self.counted)

    @property
    def running(self) -> int:
        return sum(row.running for row in self.counted)

    @property
    def queued(self) -> int:
        return sum(row.queued for row in self.counted)

    @property
    def errored(self) -> int:
        return sum(row.errored for row in self.counted)

    @property
    def fraction(self) -> float:
        return self.completed / self.total if self.total else 0.0


def fleet_totals(progress: Progress) -> str | None:
    """The run's samples, done, running, queued and errored as one line.

    One source for the terminal's task-table footer (`_tend.table`) and the operator page's fleet line (`_tend.render`), so the two surfaces cannot disagree about where the run stands. `None` where the table has one row, which the line would only restate. Any second row brings the line: a second task of the run, a dynamic task's row, or the row of a task dropped from the definition whose log has not left yet. The totals are still the run's alone, so beside a row that is not one of the run's tasks the line is what says that the row's samples are not in them.

    The totals are over the run's own tasks (`Progress.counted`). Where the run has dynamic tasks, their samples follow as a clause of their own (`plus 3/6 in 1 dynamic task, 2 running, 1 errored`), so the work is still summed for a reader and is not added to the run's figures. The clause is over the run's dynamic work (`Progress.dynamic`): finished, running and abandoned logs alike. A dynamic task's log that is not known to belong to the run is in neither sum, and the line says how many such rows there are and what ends it.
    """
    if len(progress.rows) < 2:
        return None
    dynamic, undetermined = progress.dynamic, progress.undetermined
    parts = [f"{progress.completed}/{progress.total} samples"]
    if progress.total:
        parts.append(f"{round(progress.fraction * 100)}%")
    if progress.running:
        parts.append(f"{progress.running} running")
    if progress.queued:
        parts.append(f"{progress.queued} queued")
    if progress.errored:
        parts.append(f"{progress.errored} errored")
    if dynamic:
        completed = sum(row.completed for row in dynamic)
        total = sum(row.total for row in dynamic)
        moving = [
            f"{count} {name}"
            for count, name in (
                (sum(row.running for row in dynamic), "running"),
                (sum(row.queued for row in dynamic), "queued"),
                (sum(row.errored for row in dynamic), "errored"),
            )
            if count
        ]
        parts.append(
            ", ".join(
                [
                    f"plus {completed}/{total} in {len(dynamic)} dynamic "
                    f"task{'' if len(dynamic) == 1 else 's'}",
                    *moving,
                ]
            )
        )
    if undetermined:
        parts.append(
            f"{len(undetermined)} dynamic "
            f"task{'' if len(undetermined) == 1 else 's'} not counted until "
            f"every log reads"
        )
    return " · ".join(parts)


def display_keys(progress: Progress) -> dict[str, str]:
    """Task identifier to the key an operator reads — the table's own spelling, so a sentence about a task and the row about it agree.

    `cybench@openai/gpt-5`, never `cybench[default]@openai/gpt-5`: the shortening is the table's, and a proposal, a caveat or a `steward rule` token that spelled the task the long way would be naming something the operator has not seen.
    """
    short = short_keys(progress.rows)
    return {
        row.identifier: key for row, key in zip(progress.rows, short.keys, strict=True)
    }


def short_keys(rows: list[TaskProgress]) -> ShortKeys:
    """The display keys for these rows, no longer than they have to be.

    One helper rather than two, because the terminal and the markdown table must not disagree about what a row is called.

    Args:
        rows: The rows about to be rendered, in render order.

    Returns:
        Keys index-aligned with `rows`, and the model they all share if none of them shows it.
    """
    return shorten_keys(
        [
            KeyParts(
                name=row.name if row.name is not None else row.key,
                solver=row.solver,
                model=row.model,
                full=row.key,
            )
            for row in rows
        ]
    )
