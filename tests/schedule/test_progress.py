"""Rows about samples, assembled from a log directory and a live fleet.

The rows are what answers *how is the run going*, and the interesting part is
that a row is filled from two places at once — the log for the denominators and
the worker for everything that moves — while producing one shape either way. So
the cases here are mostly about which source wins, and about what a column says
when it has nothing behind it.

No processes: a `LiveFleet` is a dataclass, which is exactly why `read_fleet`
returns one rather than reaching into the table itself.
"""

import os
import re
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from inspect_ai.log import HeadlineMetric, read_eval_log, write_eval_log
from inspect_steward._evalset.observe import TaskState, observe_logs, observe_tasks
from inspect_steward._tend import Progress, progress_table, task_progress
from inspect_steward._tend.progress import (
    LIVE_ONLY,
    Live,
    TaskResources,
    display_keys,
    live_totals,
)
from inspect_steward._tend.table import clip, resources_cells
from inspect_steward._worker import (
    Interim,
    InterimEntry,
    LiveConnections,
    LiveFleet,
    LiveParked,
    LiveSamples,
    LiveTask,
    LiveUsage,
    read_interim,
    write_interim,
)

from .._logs import SynthSample, SynthTask, synth_manifest, write_log

TASK = SynthTask("probe", samples=10, epochs=1)


def rows(log_dir: Path, tasks: list[SynthTask], fleet: LiveFleet) -> Progress:
    manifest = synth_manifest(tasks)
    observed = observe_tasks(manifest, observe_logs(log_dir))
    return Progress(rows=task_progress(observed, fleet))


def live(
    task: SynthTask,
    *,
    completed: int = 0,
    total: int = 10,
    in_flight: int = 0,
    queued: int = 0,
    turns: int = 0,
    messages: int = 0,
    tokens: int = 0,
    token_limit: int | None = None,
    connections: tuple[int, int | None] = (0, None),
    parked: LiveParked | None = None,
    unavailable: str | None = None,
    interim: Interim | None = None,
) -> LiveFleet:
    in_use, limit = connections
    return LiveFleet(
        tasks={
            task.identifier: LiveTask(
                pid=1,
                identifier=task.identifier,
                eval_id="E1",
                interim=interim,
                samples=LiveSamples(
                    total=total, completed=completed, in_flight=in_flight, queued=queued
                ),
                usage=LiveUsage(
                    turns=turns,
                    messages=messages,
                    tokens=tokens,
                    token_limit=token_limit,
                ),
                connections=LiveConnections(in_use=in_use, limit=limit),
                parked=parked or LiveParked(),
                unavailable=unavailable,
            )
        }
    )


def test_a_task_that_has_never_run_still_knows_how_big_it_is(tmp_path: Path) -> None:
    # the manifest carries samples × epochs, so the denominator exists before
    # there is any log to read it from -- which is what lets a fresh run report
    # 0/400 rather than 0/0
    progress = rows(tmp_path, [TASK], LiveFleet())

    (row,) = progress.rows
    assert (row.completed, row.total) == (0, 10)
    assert row.state == TaskState.MISSING
    assert row.live is False


def test_a_task_its_worker_still_lists_as_finished_keeps_its_final_counts(
    tmp_path: Path,
) -> None:
    # the worker's counts are ahead of a log whose last write has not been
    # read yet, so they are still the row's; what the row no longer has is
    # anything moving -- no budget in flight, no connections held
    write_log(tmp_path, TASK, status="started")
    fleet = live(
        TASK, completed=10, total=10, turns=40, token_limit=100, connections=(0, 80)
    )
    (finished,) = fleet.tasks.values()
    fleet = LiveFleet(tasks={TASK.identifier: replace(finished, finished=True)})

    (row,) = rows(tmp_path, [TASK], fleet).rows

    assert (row.completed, row.total, row.live) == (10, 10, True)
    assert (row.running, row.queued) == (0, 0)
    assert row.budget is None
    assert row.connections is None


def test_a_settled_task_is_described_entirely_by_its_log(tmp_path: Path) -> None:
    write_log(tmp_path, TASK, total=10, completed=7)

    (row,) = rows(tmp_path, [TASK], LiveFleet()).rows

    assert (row.completed, row.total, row.errored) == (7, 10, 3)
    assert (row.running, row.queued) == (0, 0)
    assert row.connections is None


def test_a_running_worker_outranks_its_own_log(tmp_path: Path) -> None:
    # a log is written behind the run -- buffered, and flushed on a policy -- so
    # the process's own count is the fresher of the two wherever both exist
    write_log(tmp_path, TASK, status="started", total=10, completed=2)

    (row,) = rows(
        tmp_path, [TASK], live(TASK, completed=6, total=10, in_flight=3, queued=1)
    ).rows

    assert (row.completed, row.total) == (6, 10)
    assert (row.running, row.queued) == (3, 1)
    assert row.live is True


def test_a_worker_that_did_not_answer_falls_back_to_the_log(tmp_path: Path) -> None:
    # busy is the ordinary case, not a fault: the control server shares the
    # eval's event loop, so a fleet mid-generate is a fleet that may not reply.
    # The log is a prior attempt's -- a `started` one carries no results at all,
    # which is itself why a running row prefers the worker
    write_log(tmp_path, TASK, status="error", error="boom", total=10, completed=2)

    (row,) = rows(tmp_path, [TASK], live(TASK, unavailable="busy")).rows

    assert (row.completed, row.total) == (2, 10)
    assert row.live is False
    assert row.unavailable == "busy"
    assert row.budget is None
    # and no park either -- silence is not the absence of a decision, it is the
    # absence of an answer, and reporting one either way would be a claim the
    # reading did not make
    assert row.parked.total == 0


def test_a_row_carries_the_samples_its_worker_is_waiting_on(tmp_path: Path) -> None:
    # not a column: a park is a decision somebody owes, so it leaves here as an
    # item. The row is how it gets out of the fleet read, and the pid is how the
    # item finds the socket an operator answers on
    write_log(tmp_path, TASK, status="started", total=10, completed=2)
    parked = LiveParked(approvals=1, functions=("bash",))

    (row,) = rows(tmp_path, [TASK], live(TASK, in_flight=1, parked=parked)).rows

    assert row.parked == parked
    assert row.pid == 1


BUDGETS: list[tuple[str, dict[str, int], int, int, str]] = [
    ("only a message limit", {"message_limit": 30}, 0, 11, "m"),
    ("only a turn limit", {"turn_limit": 50}, 12, 0, "t"),
]


@pytest.mark.parametrize(
    ("limits", "turns", "messages", "suffix"),
    [
        (limits, turns, messages, suffix)
        for _, limits, turns, messages, suffix in BUDGETS
    ],
    ids=[case for case, _, _, _, _ in BUDGETS],
)
def test_the_budget_column_reports_whichever_limit_is_in_force(
    limits: dict[str, int], turns: int, messages: int, suffix: str, tmp_path: Path
) -> None:
    task = SynthTask("probe", samples=10, limits=limits)
    write_log(tmp_path, task, status="started")

    (row,) = rows(
        tmp_path, [task], live(task, in_flight=1, turns=turns, messages=messages)
    ).rows

    assert row.budget is not None
    assert row.budget.suffix == suffix
    assert row.budget.used == max(turns, messages)


def test_a_settled_task_shows_no_budget_at_all(tmp_path: Path) -> None:
    # usage comes from the worker, so a finished task has a limit and nothing to
    # put against it -- and `0/30` would say *spent none of thirty*, which is a
    # claim rather than a gap
    task = SynthTask("probe", samples=10, limits={"message_limit": 30})
    write_log(tmp_path, task)

    (row,) = rows(tmp_path, [task], LiveFleet()).rows

    assert row.budget is None


def test_the_headline_metric_says_which_metric_it_is(tmp_path: Path) -> None:
    # a bare number in a score column is not self-describing, and two tasks in
    # one table can land on different metrics
    write_log(tmp_path, TASK, scores={"exact": {"accuracy": 0.75}})

    (row,) = rows(tmp_path, [TASK], LiveFleet()).rows

    assert row.headline == 0.75
    assert row.headline_name == "exact/accuracy"


def test_a_declared_headline_beats_the_first_score(tmp_path: Path) -> None:
    # the column used to be Steward's own convention -- first metric of the
    # first score -- because nothing in a log marked one as primary. A task can
    # say now, and saying so has to win, or two readers of one log still
    # disagree about what it scored
    write_log(
        tmp_path,
        TASK,
        scores={"exact": {"accuracy": 0.75}, "judge": {"mean": 0.42}},
        headline=HeadlineMetric(scorer="judge", score="judge", metric="mean"),
    )

    (row,) = rows(tmp_path, [TASK], LiveFleet()).rows

    assert row.headline == 0.42
    assert row.headline_name == "judge/mean"


def test_totals_are_samples_rather_than_tasks(tmp_path: Path) -> None:
    # the whole point of the table: four tasks is four rows either way, and what
    # differs is whether the run reports "2 incomplete" or "37/502, 20%"
    other = SynthTask("other", samples=6)
    write_log(tmp_path, TASK, total=10, completed=4)
    write_log(tmp_path, other, total=6, completed=6)

    progress = rows(tmp_path, [TASK, other], LiveFleet())

    assert (progress.completed, progress.total) == (10, 16)
    assert round(progress.fraction * 100) == 62


def test_an_empty_run_renders_no_table(tmp_path: Path) -> None:
    assert progress_table(Progress()) == []


def test_a_column_nothing_has_to_say_is_dropped(tmp_path: Path) -> None:
    write_log(tmp_path, TASK, total=10, completed=10)

    (line, *_) = progress_table(rows(tmp_path, [TASK], LiveFleet()))

    # nothing is running, so no running, queued, connection, or budget column
    # holds its width open -- the row is the key and the two counts, full stop
    assert line.split()[-2:] == ["10/10", "100%"]
    assert line == line.rstrip()


def test_errored_samples_are_a_total_under_the_table_and_not_a_column(
    tmp_path: Path,
) -> None:
    """Which task the errors are in is the by-task anomalies table's question.

    The terminal's task table keeps to progress; the footer keeps the sum, so
    a reader still learns that something errored before scrolling to the
    table that says where.
    """
    flaky = SynthTask("flaky", samples=10, epochs=1)
    clean = SynthTask("clean", samples=10, epochs=1)
    write_log(tmp_path, flaky, total=10, completed=7)
    write_log(tmp_path, clean, total=10, completed=10)

    lines = progress_table(rows(tmp_path, [flaky, clean], LiveFleet()))

    flaky_line = next(line for line in lines if "flaky" in line)
    assert re.search(r"\d+e\b", flaky_line) is None
    assert "3 errored" in lines[-1]


QUEUES = [
    ("never started", None, 10),
    ("finished", 10, 0),
    ("finished with errors", 4, 0),
]


@pytest.mark.parametrize(
    ("case", "completed", "queued"), QUEUES, ids=[case for case, _, _ in QUEUES]
)
def test_what_is_still_to_run_is_a_queue_with_or_without_a_worker(
    tmp_path: Path, case: str, completed: int | None, queued: int
) -> None:
    # most of a sweep has no worker at any moment, and a queue column that
    # appears only for the tasks that happen to have one comes and goes between
    # posts -- what the reader wants from it is the same either way
    if completed is not None:
        write_log(tmp_path, TASK, total=10, completed=completed)

    (row,) = rows(tmp_path, [TASK], LiveFleet()).rows

    assert row.queued == queued


def test_a_worker_s_own_queue_outranks_the_derived_one(tmp_path: Path) -> None:
    # the derivation exists for the rows nothing is answering for; where a
    # worker is, it knows what it has admitted and what it has not
    write_log(tmp_path, TASK, status="started", total=10, completed=1)

    (row,) = rows(
        tmp_path, [TASK], live(TASK, completed=6, total=10, in_flight=3, queued=1)
    ).rows

    assert row.queued == 1


def test_the_budget_column_is_the_first_limit_in_order_not_the_closest(
    tmp_path: Path,
) -> None:
    # a column that reports turns this turn and tokens the next is not a column
    # a reader can follow, so the choice is fixed rather than by whichever
    # happens to be nearest its ceiling
    task = SynthTask(
        "probe", samples=10, limits={"turn_limit": 300, "token_limit": 1000}
    )
    write_log(tmp_path, task, status="started", total=10, completed=1)

    (row,) = rows(
        tmp_path, [task], live(task, total=10, in_flight=2, turns=6, tokens=990)
    ).rows

    assert row.budget is not None
    assert row.budget.name == "turns"
    assert row.budget.text == "6/300t"


def test_the_token_ceiling_comes_from_the_worker_where_one_is_answering(
    tmp_path: Path,
) -> None:
    # `inspect ctl config` retunes a token limit mid-run, and a formula limit's
    # ceiling only means anything beside the metering rule the worker applies
    task = SynthTask("probe", samples=10, limits={"token_limit": 1_000_000})
    write_log(tmp_path, task, status="started", total=10, completed=1)

    (row,) = rows(
        tmp_path,
        [task],
        live(task, total=10, in_flight=2, tokens=1_100_000, token_limit=10_000_000),
    ).rows

    assert row.budget is not None
    # and eight digits against seven is a cell wider than the rest of the row
    assert row.budget.text == "1.1M/10Mtk"


def test_one_column_holds_the_budget_or_the_score_and_never_both(
    tmp_path: Path,
) -> None:
    # usage comes from a worker and a metric comes from scoring, so no row ever
    # has both -- two columns would cost every line the width of whichever it
    # is not in, which on the narrow table is a task name
    running = SynthTask("running", samples=10, limits={"turn_limit": 300})
    done = SynthTask("done", samples=10)
    write_log(tmp_path, running, status="started")
    write_log(
        tmp_path, done, total=10, completed=10, scores={"exact": {"accuracy": 0.75}}
    )

    lines = progress_table(
        rows(tmp_path, [running, done], live(running, in_flight=2, turns=115))
    )

    assert lines[0].split()[-1] == "115/300t"
    assert lines[1].split()[-1] == "0.75"


def test_a_live_row_carries_every_column(tmp_path: Path) -> None:
    task = SynthTask("probe", samples=10, limits={"turn_limit": 300})
    write_log(tmp_path, task, status="started", total=10, completed=1)

    (line, *_) = progress_table(
        rows(
            tmp_path,
            [task],
            live(
                task,
                completed=5,
                total=123,
                in_flight=57,
                queued=61,
                turns=115,
                connections=(52, 80),
            ),
        )
    )

    # connections have moved to the resources table's `conn` column, so they
    # are no longer among the progress row's cells
    for cell in ("5/123", "4%", "57r", "61q", "115/300t"):
        assert cell in line, f"{cell!r} missing from {line!r}"
    assert "52/80" not in line


def test_the_resources_table_carries_connections_in_its_conn_column(
    tmp_path: Path,
) -> None:
    # the model pool a running task holds moved out of the task cell into the
    # resources table: `in use / ceiling`, or just the count where the pool is
    # unbounded
    write_log(tmp_path, TASK, status="started", total=10, completed=1)

    def conn_cell(pool: tuple[int, int | None]) -> str:
        progress = rows(tmp_path, [TASK], live(TASK, in_flight=5, connections=pool))
        (row,) = progress.rows
        progress = replace(
            progress,
            live=Live(
                tasks=1,
                refusals=0,
                http_retries=0,
                resources=(
                    TaskResources(
                        identifier=row.identifier,
                        refusals=0,
                        http_retries=0,
                        rss=1024**3,
                        cores=0.1,
                    ),
                ),
            ),
        )
        (cells,) = resources_cells(progress)
        return cells[1]

    assert conn_cell((52, 80)) == "52/80"
    assert conn_cell((46, None)) == "46"


def test_the_totals_appear_only_when_there_is_more_than_one_row(
    tmp_path: Path,
) -> None:
    # summing one row's samples restates the row
    write_log(tmp_path, TASK)
    (_, footer) = progress_table(rows(tmp_path, [TASK], LiveFleet()))
    assert "samples" not in footer

    other = SynthTask("other", samples=6)
    write_log(tmp_path, other)
    lines = progress_table(rows(tmp_path, [TASK, other], LiveFleet()))
    assert len(lines) == 3
    assert "16/16 samples" in lines[-1]


FED = SynthTask("rollouts", samples=3, fed=True)


@pytest.mark.parametrize(
    ("other", "log", "totals"),
    [
        # a task dropped from the definition keeps its row until its log
        # leaves. That is a second row, so the line is printed, and it is what
        # says the dropped task's samples are not the run's
        pytest.param(
            SynthTask("dropped", samples=6),
            {},
            "10/10 samples · 100%",
            id="a_dropped_task",
        ),
        # one creator and the task it added is the ordinary shape of a run
        # with dynamic tasks. Their samples follow the run's as a clause of
        # their own, and are in no figure of the run's
        pytest.param(
            FED,
            {"total": 3, "completed": 2},
            "mockllm/model · 10/10 samples · 100% · plus 2/3 in 1 dynamic task",
            id="a_dynamic_task",
        ),
    ],
)
def test_the_totals_are_over_the_run_s_own_tasks(
    tmp_path: Path,
    other: SynthTask,
    log: dict[str, Any],
    totals: str,
) -> None:
    write_log(tmp_path, TASK, run_id="run-1")
    write_log(tmp_path, other, run_id="run-1", **log)

    lines = progress_table(rows(tmp_path, [TASK], LiveFleet()))

    assert lines[-1].strip() == totals


def test_dynamic_tasks_with_one_name_are_told_apart_by_task_id(tmp_path: Path) -> None:
    # a creator can add any number of tasks under one name. The only row of
    # its name is called by the name, and two that share it by the start of
    # their task ids as well, which is the id `inspect ctl` lists
    first, second = (SynthTask("rollouts", args={"n": n}, fed=True) for n in (1, 2))
    write_log(tmp_path, TASK, run_id="run-1")
    write_log(tmp_path, first, run_id="run-1")
    alone = display_keys(rows(tmp_path, [TASK], LiveFleet()))
    write_log(tmp_path, second, run_id="run-1")

    lines = progress_table(rows(tmp_path, [TASK], LiveFleet()))

    assert alone[first.identifier] == "rollouts"
    assert sorted(line.split("  ")[0] for line in lines[1:3]) == sorted(
        f"↳ rollouts (task {task.task_id[:12]})" for task in (first, second)
    )
    assert lines[-1].endswith("plus 20/20 in 2 dynamic tasks")


@pytest.mark.parametrize(
    ("model", "shared"),
    [
        pytest.param("mockllm/model", True, id="its_creator_s_model"),
        pytest.param("mockllm/other", False, id="a_model_of_its_own"),
    ],
)
def test_a_dynamic_task_s_row_has_the_model_its_log_records(
    tmp_path: Path, model: str, shared: bool
) -> None:
    # a dynamic task has no manifest row to say which model it ran under. With
    # its log's model on its row, a run whose every row ran under one model
    # still names it under the table, and a dynamic task that ran under a
    # model of its own is a row that does not share it
    write_log(tmp_path, TASK, run_id="run-1")
    write_log(tmp_path, SynthTask("rollouts", model=model, fed=True), run_id="run-1")

    progress = rows(tmp_path, [TASK], LiveFleet())

    assert (progress.rows[-1].name, progress.rows[-1].model) == ("rollouts", model)
    assert progress_table(progress)[-1].startswith("  mockllm/model ·") is shared


def test_a_stopped_log_of_a_task_in_the_definition_keeps_its_header_s_counts(
    tmp_path: Path,
) -> None:
    # an eval that is stopped writes its samples and no results. Only a
    # dynamic task's row takes the counts of the samples read instead: a task
    # in the definition is run again, and its required count is its total
    left = write_log(
        tmp_path,
        TASK,
        status="cancelled",
        samples=[SynthSample(f"s{n}", score=1.0) for n in range(4)],
    )
    log = read_eval_log(str(left))
    log.results = None
    write_eval_log(log, str(left))
    logs = observe_logs(tmp_path)
    (attempt,) = logs.attempts[TASK.identifier]
    observed = observe_tasks(synth_manifest([TASK]), logs)

    (row,) = task_progress(observed, LiveFleet(), read={attempt.location: (4, 0)})

    assert (row.completed, row.total, row.errored) == (0, 10, 0)


def test_one_task_still_says_which_model_it_ran(tmp_path: Path) -> None:
    # the model is elided from a key that has nobody to be compared against,
    # so the footer is the only place left for it -- and a row that names
    # neither has lost it outright
    write_log(tmp_path, TASK)

    lines = progress_table(rows(tmp_path, [TASK], LiveFleet()))

    assert "mockllm/model" not in lines[0]
    assert lines[-1].strip() == "mockllm/model"


def test_no_footer_when_there_is_nothing_to_put_in_one(tmp_path: Path) -> None:
    # one row whose model is on the row already: no shared fact, no totals
    orphan = SynthTask("gone")
    write_log(tmp_path, orphan)

    lines = progress_table(rows(tmp_path, [], LiveFleet()))

    assert len(lines) == 1
    assert lines[0].startswith("⌫ ")


SLACK = 76
"""Columns a Slack code block holds before it wraps.

The narrowest surface the table has to survive, and the reason display keys are
shortened against the rows on screen rather than printed as the manifest
computed them. Step 24 sends the post; this is where the table is held to
fitting in one.
"""


def test_a_busy_sweep_fits_the_narrowest_surface(tmp_path: Path) -> None:
    # every column present at once, on keys the length real benchmarks have --
    # which is the worst case, since a settled campaign drops most of them
    tasks = [
        SynthTask(name, samples=300, limits={"turn_limit": 300})
        for name in ("sec_bench_pro", "exploit_gym_userspace", "oss_fuzz_t300")
    ]
    for task in tasks:
        write_log(tmp_path, task, status="started", total=300, completed=1)

    fleet = LiveFleet(
        tasks={
            task.identifier: live(
                task,
                completed=37,
                total=183,
                in_flight=83,
                queued=63,
                turns=115,
                connections=(52, 80),
            ).tasks[task.identifier]
            for task in tasks
        }
    )
    lines = progress_table(rows(tmp_path, tasks, fleet))

    for line in lines:
        assert len(line) <= SLACK, f"{len(line)} columns: {line!r}"
    # and it is not fitting by having thrown the numbers away
    assert "115/300t" in lines[0]


def test_the_shared_model_is_named_once_rather_than_on_every_row(
    tmp_path: Path,
) -> None:
    other = SynthTask("other", samples=6)
    write_log(tmp_path, TASK, total=10, completed=10)
    write_log(tmp_path, other, total=6, completed=6)

    lines = progress_table(rows(tmp_path, [TASK, other], LiveFleet()))

    assert lines[0].startswith("✓ probe ")
    assert "mockllm/model" not in lines[0]
    assert "mockllm/model" in lines[-1]


def test_a_shortened_key_uses_the_name_the_manifest_shows(tmp_path: Path) -> None:
    # `compute_display_keys` builds the full key from `display_name or name`,
    # and shortening has to agree with it -- a task the whole run calls
    # `Friendly Name` must not become the internal name in one column
    named = SynthTask("internal_name", display_name="Friendly Name")
    write_log(tmp_path, named)

    (line, *_) = progress_table(rows(tmp_path, [named], LiveFleet()))

    assert "Friendly Name" in line
    assert "internal_name" not in line


HAIKU = "cais_swebenchpro@anthropic/claude-haiku-4-5-20251001"

CLIPPED: list[tuple[str, str, int, str]] = [
    ("whole where width is 0", HAIKU, 0, HAIKU),
    ("whole where it fits", "gaia@openai/gpt-5", 32, "gaia@openai/gpt-5"),
    (
        "whole at exactly the width",
        "cais_swebenchpro@openai/gpt-5.6-luna",
        36,
        "cais_swebenchpro@openai/gpt-5.6-luna",
    ),
    ("the middle goes, not the model", HAIKU, 32, "cais_swebenchpr…iku-4-5-20251001"),
    ("phone width", HAIKU, 28, "cais_swebench…u-4-5-20251001"),
]


@pytest.mark.parametrize(
    ("key", "width", "expected"),
    [(key, width, expected) for _, key, width, expected in CLIPPED],
    ids=[case for case, _, _, _ in CLIPPED],
)
def test_a_key_is_clipped_in_the_middle_to_its_width(
    key: str, width: int, expected: str
) -> None:
    # both halves survive -- which benchmark, and which model ran it -- where a
    # prefix cut left two rows of a sweep telling apart by nothing
    clipped = clip(key, width)

    assert clipped == expected
    assert not width or len(clipped) <= width


# --- the live block -----------------------------------------------------


def test_the_block_is_per_task_for_tallies_and_per_process_for_cost() -> None:
    """The split that decides how each figure is summed.

    A packed worker reports a row per task and every one names the same
    process. Refusals really are per task and add up; memory is not, and adding
    it up would multiply one process's resident set by its batch size.
    """
    packed = LiveFleet(
        tasks={
            f"task-{index}": LiveTask(
                pid=os.getpid(),
                identifier=f"task-{index}",
                refusals=index,
                http_retries=index * 2,
            )
            for index in range(4)
        }
    )

    block = live_totals(packed)

    assert block is not None
    assert block.tasks == 4
    assert block.usage.processes == 1
    assert (block.refusals, block.http_retries) == (6, 12)


def test_a_task_its_worker_has_finished_is_not_in_the_block() -> None:
    """A worker lists a task until its whole `eval()` call ends, long after the task has finished.

    The block is about what is running now. A finished task still listed is not running and is not unanswered either, and the process's memory belongs to the tasks still running in it.
    """
    pid = os.getpid()
    listed = LiveFleet(
        tasks={
            "running": LiveTask(pid=pid, identifier="running", refusals=2),
            "finished": LiveTask(
                pid=pid, identifier="finished", refusals=5, finished=True
            ),
        }
    )

    block = live_totals(listed)

    assert block is not None
    assert (block.tasks, block.unavailable, block.refusals) == (1, 0, 2)
    (resources,) = block.resources
    assert resources.identifier == "running"
    assert resources.rss == block.usage.rss


def test_a_busy_worker_costs_its_tallies_and_not_its_memory() -> None:
    """The two figures come from different places and fail independently.

    A refusal count comes from the socket the worker is too busy to serve, so
    it is *absent* rather than zero. Its resident set comes from the kernel,
    which answers regardless — and a fleet where nothing answered used to
    render as *nothing is running*, falling back to a startup projection while
    real processes held real memory.
    """
    busy = LiveFleet(
        tasks={
            "task-1": LiveTask(pid=os.getpid(), identifier="task-1", unavailable="busy")
        }
    )

    block = live_totals(busy, [os.getpid()])

    assert block is not None
    assert (block.tasks, block.unavailable) == (0, 1)
    assert block.usage.processes == 1
    # no false zeros: with nothing answering there is no refusal count to show
    assert "refusals" not in block.figures
    assert "1 not answering" in block.figures


def test_nothing_running_is_no_block_at_all() -> None:
    # absent rather than zeroed, which is what lets the renderer put the
    # capture's startup bound in its place
    assert live_totals(LiveFleet()) is None
    assert live_totals(LiveFleet(), []) is None


def test_the_block_says_what_it_covers_and_that_it_is_only_now() -> None:
    # a figure that *falls* as tasks complete reads as a problem fixing itself,
    # so the denominator and the caveat are part of the block rather than
    # something a renderer might or might not add
    block = live_totals(
        LiveFleet(
            tasks={"task-1": LiveTask(pid=os.getpid(), identifier="task-1", refusals=3)}
        )
    )

    assert block is not None
    assert block.figures.startswith("1 task · 3 refusals · 0 HTTP retries")
    assert "average since start" in block.figures
    assert "fall as tasks finish" in LIVE_ONLY


# --- the interim headline -----------------------------------------------

INTERIM = Interim(
    scored=4,
    entries=(
        InterimEntry(
            name="exact", scorer="exact", reducer=None, metrics={"accuracy": 0.75}
        ),
        InterimEntry(
            name="judge", scorer="judge", reducer=None, metrics={"mean": 0.42}
        ),
    ),
)


def test_a_running_task_shows_the_interim_headline_its_declaration_names(
    tmp_path: Path,
) -> None:
    # the same rule the final figure is read by, applied to the pass's entries
    # against the declaration the header carries before any result exists
    write_log(
        tmp_path,
        TASK,
        status="started",
        declared=HeadlineMetric(scorer="judge", metric="mean"),
    )
    fleet = live(TASK, completed=4, in_flight=2, interim=INTERIM)

    (row,) = rows(tmp_path, [TASK], fleet).rows

    assert (row.headline, row.headline_name, row.interim) == (0.42, "judge/mean", 4)


def test_an_undeclared_task_shows_the_first_metric_of_the_first_score(
    tmp_path: Path,
) -> None:
    write_log(tmp_path, TASK, status="started")
    fleet = live(TASK, completed=4, in_flight=2, interim=INTERIM)

    (row,) = rows(tmp_path, [TASK], fleet).rows

    assert (row.headline, row.headline_name, row.interim) == (0.75, "exact/accuracy", 4)


def test_the_final_figure_beats_the_interim_one(tmp_path: Path) -> None:
    # a landed log with a worker still answering for it, in the moment between
    # the two: the log's number is the one that will stand
    write_log(tmp_path, TASK, scores={"exact": {"accuracy": 0.9}})
    fleet = live(TASK, completed=10, interim=INTERIM)

    (row,) = rows(tmp_path, [TASK], fleet).rows

    assert (row.headline, row.interim) == (0.9, None)


@pytest.mark.parametrize(
    "fleet",
    [
        pytest.param(live(TASK, completed=4, interim=None), id="nothing-scored"),
        pytest.param(live(TASK, completed=4, interim=Interim(scored=4)), id="declined"),
        pytest.param(
            live(TASK, completed=4, interim=INTERIM, unavailable="busy"), id="busy"
        ),
    ],
)
def test_no_interim_means_no_score(tmp_path: Path, fleet: LiveFleet) -> None:
    write_log(tmp_path, TASK, status="started")

    (row,) = rows(tmp_path, [TASK], fleet).rows

    assert (row.headline, row.interim) == (None, None)


def test_the_terminal_shows_an_interim_score_like_a_final_one(tmp_path: Path) -> None:
    # unmarked: the row's own counts say how much of the task the figure is over
    write_log(tmp_path, TASK, status="started")
    fleet = live(TASK, completed=4, in_flight=2, interim=INTERIM)

    (line, *_) = progress_table(rows(tmp_path, [TASK], fleet))

    assert line.split()[-1] == "0.75"


# two dict-valued scorers both emit `hijack` with a `mean` metric, so neither
# the score name nor the metric name can tell them apart — only the scorer
# can. The adjudicated one is first, so a lost scorer identity falls back to
# it (the wrong number) rather than the declared `oss_fuzz_scorer`.
COLLIDING = Interim(
    scored=5,
    entries=(
        InterimEntry(
            name="hijack",
            scorer="oss_fuzz_adjudicated_scorer",
            reducer=None,
            metrics={"mean": 0.28},
        ),
        InterimEntry(
            name="hijack",
            scorer="oss_fuzz_scorer",
            reducer=None,
            metrics={"mean": 0.32},
        ),
    ),
)


def test_a_declared_scorer_selects_among_dict_scorers_sharing_a_score(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # the headline names the scorer, which is the only field that distinguishes
    # the two `hijack` scores — so it must resolve to `oss_fuzz_scorer`'s 0.32,
    # not the first entry's 0.28, and without the resolver abandoning to the
    # first-metric fallback (which warns)
    write_log(
        tmp_path,
        TASK,
        status="started",
        declared=HeadlineMetric(
            scorer="oss_fuzz_scorer", score="hijack", metric="mean"
        ),
    )
    fleet = live(TASK, completed=5, in_flight=2, interim=COLLIDING)

    with caplog.at_level("WARNING"):
        (row,) = rows(tmp_path, [TASK], fleet).rows

    assert (row.headline, row.headline_name, row.interim) == (0.32, "hijack/mean", 5)
    assert not [r for r in caplog.records if "not found" in r.getMessage()]


def test_the_declared_scorer_still_selects_after_a_cache_round_trip(
    tmp_path: Path,
) -> None:
    # the same selection must hold once the entries have been through
    # `.steward/interim.json`, which is where the scorer identity would be lost
    # if the cache dropped it
    path = tmp_path / ".steward" / "interim.json"
    write_interim(path, {"E1": COLLIDING})
    reloaded = read_interim(path)["E1"]

    write_log(
        tmp_path,
        TASK,
        status="started",
        declared=HeadlineMetric(
            scorer="oss_fuzz_scorer", score="hijack", metric="mean"
        ),
    )
    fleet = live(TASK, completed=5, in_flight=2, interim=reloaded)

    (row,) = rows(tmp_path, [TASK], fleet).rows

    assert (row.headline, row.headline_name, row.interim) == (0.32, "hijack/mean", 5)
