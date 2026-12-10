"""Reading a worker over its own socket.

The server here is real — an AF_UNIX listener speaking HTTP/1.1 in a background
thread — so the transport, the timeout, and the concurrency are the genuine
article and only the payloads are canned. That matters more than usual for this
module: the reason it exists rather than deferring to `inspect ctl` is a timing
claim, and a stubbed client would test the parsing while quietly discarding the
part under test.

No launches. An eval that is reliably mid-generate cannot be manufactured on
demand, and a socket that answers slowly can.
"""

import asyncio
import json
import shutil
import tempfile
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import cast

import pytest
from inspect_steward._evalset.logkey import TasksByLog
from inspect_steward._worker import (
    Interim,
    InterimEntry,
    LiveConnections,
    LiveFleet,
    LiveSamples,
    LiveTarget,
    LiveUsage,
    read_fleet,
)
from inspect_steward._worker.live import POLLS, UnplacedRow


@pytest.fixture
def sockets() -> Generator[Path]:
    """A directory short enough to bind a socket in.

    Not `tmp_path`, for the reason `fake_home` gives: `sun_path` holds 104 bytes and pytest's temporaries are longer than that on macOS.
    """
    path = Path(tempfile.mkdtemp(prefix="stw-", dir="/tmp"))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


# --- a worker, for the purposes of being read ---------------------------

Routes = dict[str, object]

TASK: dict[str, object] = {
    "eval_id": "E1",
    "task_id": "T1",
    "total_tokens": 4096,
    "refusals": 3,
    "http_retries": 41,
    "samples": {
        "total": 123,
        "completed": 5,
        "errored": 2,
        "cancelled": 0,
        "in_flight": 57,
        "queued": 61,
    },
}

TASKS: list[object] = [TASK]


def sample(
    turns: int, messages: int, tokens: int, metered: int | None = None
) -> dict[str, object]:
    row: dict[str, object] = {
        "status": "running",
        "turn_count": turns,
        "message_count": messages,
        "total_tokens": tokens,
        "token_limit_total": 4000,
    }
    if metered is not None:
        row["token_limit_usage"] = metered
    return row


SAMPLES: dict[str, object] = {
    "samples": [
        sample(2, 10, 20, metered=15),
        sample(8, 20, 90, metered=50),
        sample(30, 900, 4000, metered=2600),
        # a finished sample is not what a limit column is asking about, and
        # letting it in would report a task as nearly stopped forever after its
        # first long sample
        {
            "status": "completed",
            "turn_count": 300,
            "message_count": 900,
            "total_tokens": 99,
        },
    ]
}

CONFIG: dict[str, object] = {"adaptive": [{"in_use": 52, "limit": 80}]}

WORKER: Routes = {
    "/tasks": TASKS,
    "/tasks/T1/config": CONFIG,
    "/evals/E1/samples": SAMPLES,
}

FINISHED: Routes = {**WORKER, "/tasks": []}
"""A worker whose eval ended between the scan that found its socket and the read."""

NO_PACKING = TasksByLog({})
"""No logs to correlate, which is every worker holding one task.

Spelled out at each call rather than defaulted, because it is exactly what a packed worker must not be given by accident: a correlation that is missing rather than empty costs every row its identity.
"""


@contextmanager
def worker(
    socket: Path,
    routes: Routes | None = None,
    *,
    stall: bool = False,
    seen: list[str] | None = None,
) -> Generator[LiveTarget]:
    """Serve `routes` on `socket` until the block exits.

    Args:
        socket: Where to bind.
        routes: Path to JSON body; anything unrouted is a 404. A `(status, body)` tuple answers with that status.
        stall: Accept the connection and never answer — a worker whose event loop is busy running the eval, which is the case this module is shaped around.
        seen: Where to record each request as `METHOD /path`, for a test about what was not asked.
    """
    loop = asyncio.new_event_loop()
    listening = threading.Event()
    stopping = asyncio.Event()
    table = WORKER if routes is None else routes

    async def handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            request = await reader.readuntil(b"\r\n\r\n")
        except (asyncio.IncompleteReadError, ConnectionError):
            return
        if stall:
            await stopping.wait()
            writer.close()
            return
        method, path = (part.decode() for part in request.split(b" ")[:2])
        if seen is not None:
            seen.append(f"{method} {path}")
        # exact match first so a fixture can pin the query string the client
        # must send; the stripped fallback keeps every routes table that only
        # cares about the resource working unchanged
        key = path if path in table else path.split("?")[0]
        found = key in table
        answer = table.get(key)
        if isinstance(answer, tuple):
            status, answer = cast(tuple[int, object], answer)
        else:
            status = 200 if found else 404
        body = json.dumps(answer).encode()
        writer.write(
            f"HTTP/1.1 {status} .\r\n"
            f"Content-Type: application/json\r\n"
            # this server answers one request per connection, and HTTP/1.1
            # means keep-alive unless a response says otherwise. Without this
            # header the client pools a socket the next line closes, and the
            # second of `_read`'s three requests dies on EOF -- a
            # `RemoteProtocolError`, which reports a healthy worker as `gone`.
            # Rare when idle and reliable under load, so it read as a flake
            f"Connection: close\r\n"
            f"Content-Length: {len(body)}\r\n\r\n".encode()
            + body
        )
        await writer.drain()
        writer.close()

    async def serve() -> None:
        async with await asyncio.start_unix_server(handle, path=str(socket)):
            listening.set()
            await stopping.wait()

    def run() -> None:
        asyncio.set_event_loop(loop)
        loop.run_until_complete(serve())

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert listening.wait(timeout=5), "server never bound"
    try:
        yield LiveTarget(identifiers=("task-1",), pid=1, socket=socket)
    finally:
        loop.call_soon_threadsafe(stopping.set)
        thread.join(timeout=5)
        loop.close()


# --- what a worker says about itself ------------------------------------


def test_a_worker_reports_the_counts_its_log_has_not_caught_up_to(
    sockets: Path,
) -> None:
    with worker(sockets / "w.sock") as target:
        fleet = read_fleet([target], NO_PACKING)

    (task,) = fleet.tasks.values()
    assert task.unavailable is None
    assert (task.samples.completed, task.samples.total) == (5, 123)
    assert (task.samples.in_flight, task.samples.queued) == (57, 61)
    assert task.connections.in_use == 52
    assert task.connections.limit == 80
    assert task.total_tokens == 4096
    # live-only, both of them: inspect records neither in an eval log, so this
    # socket is the only place either number exists
    assert (task.refusals, task.http_retries) == (3, 41)


def test_usage_is_the_typical_running_sample_rather_than_the_leader(
    sockets: Path,
) -> None:
    # a limit column answers *where is this run in its budget*, and one hard
    # sample near its ceiling is the normal shape of a healthy run -- reporting
    # the leader would read as nearly-stopped whenever any sample is
    with worker(sockets / "w.sock") as target:
        (task,) = read_fleet([target], NO_PACKING).tasks.values()

    assert task.usage.turns == 8
    assert task.usage.messages == 20


def test_token_usage_is_what_the_limit_meters_rather_than_the_total(
    sockets: Path,
) -> None:
    # a token limit may meter output alone or a formula over input and output,
    # and the worker is the only place that rule is known -- so a total summed
    # here would be a different number from the one the limit will trip on
    with worker(sockets / "w.sock") as target:
        (metered,) = read_fleet([target], NO_PACKING).tasks.values()

    unmetered: Routes = {
        **WORKER,
        "/evals/E1/samples": {"samples": [sample(2, 10, 20), sample(8, 20, 90)]},
    }
    with worker(sockets / "u.sock", unmetered) as target:
        (plain,) = read_fleet([target], NO_PACKING).tasks.values()

    assert metered.usage.tokens == 50
    # the ceiling comes from the same rows, because a live retune moves it
    assert metered.usage.token_limit == 4000
    # and where nothing is metered there is no limit to meter against, so the
    # plain total stands in rather than the column going blank
    assert plain.usage.tokens == 55


def test_connection_pools_are_summed_across_a_task_s_controllers(
    sockets: Path,
) -> None:
    # one controller per model, so a task with model roles has several and the
    # pool is their total
    roles = dict(
        WORKER, **{"/tasks/T1/config": {"adaptive": [{"in_use": 4, "limit": 10}] * 3}}
    )
    with worker(sockets / "w.sock", roles) as target:
        (task,) = read_fleet([target], NO_PACKING).tasks.values()

    assert (task.connections.in_use, task.connections.limit) == (12, 30)


# --- samples waiting on an operator ----------------------------------------


def parked_samples(*activities: dict[str, object] | None) -> Routes:
    """A worker whose running samples carry these `activity` objects."""
    rows: list[object] = [
        {"status": "running", "turn_count": 1, "activity": activity}
        for activity in activities
    ]
    return dict(WORKER, **{"/evals/E1/samples": {"samples": rows}})


def approval(function: str) -> dict[str, object]:
    return {"type": "approval", "count": 1, "detail": function, "started_at": 1.0}


QUESTION: dict[str, object] = {
    "type": "question",
    "count": 1,
    "detail": "",
    "started_at": 1.0,
}

TOOL: dict[str, object] = {
    "type": "tool",
    "count": 1,
    "detail": "bash",
    "started_at": 1.0,
}
"""An ordinary in-flight tool call, which a park would be indistinguishable from if inspect did not classify the pending interaction ahead of it."""


def test_samples_waiting_on_a_person_are_counted_and_named(sockets: Path) -> None:
    # the tool function is the only part of a request that gets repeated: the
    # arguments and an `ask_user` prompt are model-generated text, and this
    # summary is relayed verbatim by an agent that then acts on it
    routes = parked_samples(approval("bash"), approval("python"), QUESTION, TOOL)
    with worker(sockets / "w.sock", routes) as target:
        (task,) = read_fleet([target], NO_PACKING).tasks.values()

    assert (task.parked.approvals, task.parked.questions) == (2, 1)
    assert task.parked.total == 3
    assert task.parked.functions == ("bash", "python")


def test_the_sample_listing_asks_for_every_row(sockets: Path) -> None:
    # the endpoint's default caps the listing at 100 rows, and a stuck or
    # parked sample past the cap would be invisible -- so the read must say
    # `all=true`. The route here answers ONLY the query-pinned path: a client
    # that dropped the query would 404 and lose its usage columns
    pinned: Routes = {
        route: body for route, body in WORKER.items() if "samples" not in route
    }
    pinned["/evals/E1/samples?all=true"] = SAMPLES
    with worker(sockets / "w.sock", pinned) as target:
        (task,) = read_fleet([target], NO_PACKING).tasks.values()

    assert task.usage.turns == 8


def test_a_worker_with_nothing_waiting_reports_no_park(sockets: Path) -> None:
    # the ordinary case, and the one that must not drift: a tool call is work,
    # and reporting it as a park would put a decision in front of somebody who
    # has none to make
    with worker(sockets / "w.sock", parked_samples(TOOL, None)) as target:
        (task,) = read_fleet([target], NO_PACKING).tasks.values()

    assert task.parked.total == 0
    assert task.parked.functions == ()


def test_two_samples_parked_on_the_same_tool_name_it_once(sockets: Path) -> None:
    # the functions are what an operator reads, so they are deduplicated; the
    # counts are what says how many decisions are owed
    routes = parked_samples(approval("bash"), approval("bash"))
    with worker(sockets / "w.sock", routes) as target:
        (task,) = read_fleet([target], NO_PACKING).tasks.values()

    assert task.parked.approvals == 2
    assert task.parked.functions == ("bash",)


def test_a_worker_running_an_inspect_without_the_signal_reports_no_park(
    sockets: Path,
) -> None:
    # `activity` predates the approval/question classification, so a row from an
    # older worker carries a tool call where a park is. Nothing can be done
    # about that from here; what matters is that it costs the park and not the
    # read
    with worker(sockets / "w.sock") as target:
        (task,) = read_fleet([target], NO_PACKING).tasks.values()

    assert task.parked.total == 0
    assert task.samples.in_flight == 57


# --- samples that have stopped moving -------------------------------------


def moving(*rows: dict[str, object]) -> Routes:
    """A worker whose running samples carry these rows verbatim."""
    return dict(WORKER, **{"/evals/E1/samples": {"samples": list(rows)}})


def row(
    ago: float | None,
    activity: dict[str, object] | None = None,
    *,
    sample_id: str = "s1",
    epoch: int = 1,
) -> dict[str, object]:
    """One running sample whose last activity was `ago` seconds ago."""
    entry: dict[str, object] = {
        "status": "running",
        "turn_count": 1,
        "sample_id": sample_id,
        "epoch": epoch,
    }
    if ago is not None:
        entry["last_activity_at"] = time.time() - ago
    if activity is not None:
        entry["activity"] = activity
    return entry


def call(
    function: str, *, id: str = "c1", cancel_requested: bool = False
) -> dict[str, object]:
    return {
        "id": id,
        "function": function,
        "started_at": 1.0,
        "cancel_requested": cancel_requested,
    }


def tool(*calls: dict[str, object]) -> dict[str, object]:
    return {"type": "tool", "count": len(calls), "detail": "", "calls": list(calls)}


GENERATE: dict[str, object] = {"type": "model", "count": 1, "detail": ""}


def test_an_aged_tool_call_is_stuck_and_named_by_its_call(sockets: Path) -> None:
    routes = moving(row(3600, tool(call("bash"))))
    with worker(sockets / "w.sock", routes) as target:
        (task,) = read_fleet([target], NO_PACKING, stuck_after=60).tasks.values()

    assert task.stuck.count == 1
    assert task.stuck.oldest_idle == pytest.approx(3600, abs=30)
    (sample,) = task.stuck.samples
    assert (sample.sample_id, sample.epoch) == ("s1", 1)
    assert (sample.function, sample.call_id) == ("bash", "c1")
    assert not task.stuck.asked


def test_a_slow_but_streaming_generate_is_never_stuck(sockets: Path) -> None:
    # a long generate that is still talking is healthy, and from this side
    # "streaming" *is* "recent `last_activity_at`": upstream folds the pending
    # ModelEvent's `last_progress_at` into that field per streamed chunk
    # (inspect_ai `_control/state.py`, `_sample_row`), so a silent
    # non-streaming call goes idle and a streaming one never does. This pins
    # Steward's half — recent activity produces nothing, however old the call
    with worker(sockets / "w.sock", moving(row(5, GENERATE))) as target:
        (task,) = read_fleet([target], NO_PACKING, stuck_after=60).tasks.values()

    assert task.stuck.count == 0


def test_a_parked_sample_is_waiting_on_a_person_and_not_stuck(sockets: Path) -> None:
    # the operator branch of the classification leads upstream precisely so the
    # two never conflate: a park however old is a decision owed, not a wedge
    routes = moving(row(3600, approval("bash")), row(3600, QUESTION, sample_id="s2"))
    with worker(sockets / "w.sock", routes) as target:
        (task,) = read_fleet([target], NO_PACKING, stuck_after=60).tasks.values()

    assert task.stuck.count == 0
    assert task.parked.total == 2


def test_a_backoff_is_progress_until_its_deadline_passes(sockets: Path) -> None:
    ahead: dict[str, object] = {"type": "retry_wait", "deadline": time.time() + 300}
    passed: dict[str, object] = {"type": "retry_wait", "deadline": time.time() - 300}
    routes = moving(row(3600, ahead), row(3600, passed, sample_id="s2"))
    with worker(sockets / "w.sock", routes) as target:
        (task,) = read_fleet([target], NO_PACKING, stuck_after=60).tasks.values()

    assert task.stuck.count == 1
    assert task.stuck.samples[0].sample_id == "s2"


def test_a_row_with_no_activity_record_cannot_be_read_as_idle(sockets: Path) -> None:
    # an older inspect sends no `last_activity_at`; silence about activity is
    # not evidence of its absence
    with worker(sockets / "w.sock", moving(row(None, GENERATE))) as target:
        (task,) = read_fleet([target], NO_PACKING, stuck_after=60).tasks.values()

    assert task.stuck.count == 0


def test_a_sample_wedged_on_two_calls_is_one_stuck_sample(sockets: Path) -> None:
    routes = moving(row(3600, tool(call("bash"), call("python", id="c2"))))
    with worker(sockets / "w.sock", routes) as target:
        (task,) = read_fleet([target], NO_PACKING, stuck_after=60).tasks.values()

    assert task.stuck.count == 1
    assert [s.call_id for s in task.stuck.samples] == ["c1", "c2"]


def test_asked_means_every_call_was_asked_and_none_stopped(sockets: Path) -> None:
    asked = moving(row(3600, tool(call("bash", cancel_requested=True))))
    with worker(sockets / "w.sock", asked) as target:
        (task,) = read_fleet([target], NO_PACKING, stuck_after=60).tasks.values()
    assert task.stuck.asked

    # a call-less stuck sample was never askable, so nothing was asked
    mixed = moving(
        row(3600, tool(call("bash", cancel_requested=True))),
        row(3600, GENERATE, sample_id="s2"),
    )
    with worker(sockets / "m.sock", mixed) as target:
        (task,) = read_fleet([target], NO_PACKING, stuck_after=60).tasks.values()
    assert task.stuck.count == 2
    assert not task.stuck.asked


# --- and when it does not -----------------------------------------------


def test_a_worker_that_does_not_answer_promptly_is_busy_rather_than_gone(
    sockets: Path,
) -> None:
    # the control server shares the eval's event loop, so no answer within the
    # budget is the fleet doing its job -- the row renders from its log
    with worker(sockets / "w.sock", stall=True) as target:
        (task,) = read_fleet([target], NO_PACKING, timeout=0.25).tasks.values()

    assert task.unavailable == "busy"


def test_one_busy_worker_does_not_cost_the_others_their_columns(
    sockets: Path,
) -> None:
    # the whole fleet is read concurrently, so the slowest worker sets the wall
    # clock and nothing else
    with (
        worker(sockets / "slow.sock", stall=True) as slow,
        worker(sockets / "fast.sock") as fast,
    ):
        fleet = read_fleet(
            [slow, LiveTarget(identifiers=("task-2",), pid=2, socket=fast.socket)],
            NO_PACKING,
            timeout=0.25,
        )

    assert fleet.tasks["task-1"].unavailable == "busy"
    assert fleet.tasks["task-2"].unavailable is None
    assert fleet.tasks["task-2"].samples.completed == 5
    assert [task.identifier for task in fleet.unavailable] == ["task-1"]


def test_a_socket_nothing_is_listening_on_is_gone(sockets: Path) -> None:
    target = LiveTarget(identifiers=("task-1",), pid=1, socket=sockets / "nobody.sock")

    (task,) = read_fleet([target], NO_PACKING).tasks.values()

    assert task.unavailable == "gone"


def test_a_worker_whose_eval_finished_mid_read_says_so(sockets: Path) -> None:
    # the process is still up but has nothing to report: it finished between
    # the scan that found its socket and the read -- reaping is the next turn's
    with worker(sockets / "w.sock", FINISHED) as target:
        (task,) = read_fleet([target], NO_PACKING).tasks.values()

    assert task.unavailable == "finished"


# --- a process holding several tasks ------------------------------------

TWO_MODELS: dict[str, object] = {
    "adaptive": [
        {"name": "openai/gpt-4", "in_use": 3, "limit": 10},
        {"name": "anthropic/claude", "in_use": 7, "limit": 20},
    ]
}
"""Controllers are process-global and one per model, so a packed batch spanning two models has both."""

PACKED_ROWS: list[object] = [
    {**TASK, "log_location": "logs/one.eval", "model": "openai/gpt-4"},
    {
        **TASK,
        "eval_id": "E2",
        "task_id": "T2",
        "log_location": "logs/two.eval",
        "total_tokens": 8192,
        "model": "anthropic/claude",
    },
]

PACKED: Routes = {
    "/tasks": PACKED_ROWS,
    "/tasks/T1/config": TWO_MODELS,
    "/tasks/T2/config": TWO_MODELS,
    "/evals/E1/samples": SAMPLES,
    "/evals/E2/samples": SAMPLES,
}
"""Two tasks in one process, each writing its own log — the whole run under `max_workers: 1`."""

CORRELATION = {"logs/one.eval": "task-1", "logs/two.eval": "task-2"}


def read_packed(socket: Path, locations: dict[str, str]) -> LiveFleet:
    """Read a worker holding both tasks."""
    target = LiveTarget(identifiers=("task-1", "task-2"), pid=1, socket=socket)
    return read_fleet([target], TasksByLog(locations))


def test_each_task_of_a_packed_worker_is_named_by_the_log_it_is_writing(
    sockets: Path,
) -> None:
    """The join is the log, which is the only thing the control channel and Steward's observation both name."""
    with worker(sockets / "w.sock", PACKED) as target:
        fleet = read_packed(target.socket, CORRELATION)

    assert sorted(fleet.tasks) == ["task-1", "task-2"]
    assert fleet.tasks["task-1"].total_tokens == 4096
    assert fleet.tasks["task-2"].total_tokens == 8192
    assert fleet.unavailable == []
    assert fleet.unplaced == ()


@pytest.mark.parametrize(
    ("observed", "reported"),
    [
        pytest.param(
            "file:///runs/logs", "/runs/logs", id="local_uri_against_a_bare_path"
        ),
        pytest.param("s3://bucket/logs", "s3://bucket/logs", id="remote"),
        pytest.param(
            "file:///private/var/runs/logs",
            "/var/runs/logs",
            id="a_symlink_resolved_on_one_side",
        ),
        pytest.param("file:///runs/logs/", "/runs//logs", id="separators"),
    ],
)
def test_a_packed_worker_s_rows_are_named_however_each_side_spells_the_log(
    observed: str, reported: str, sockets: Path
) -> None:
    """Observation holds a local log as a `file://` URI and the control channel reports it as a bare path.

    Compared as written, no row of a packed worker writing to a local log directory is named, and every one of its tasks loses its live figures. The directory part may differ in other ways too, and the log is the same log.
    """
    rows: list[object] = [
        {**cast(dict[str, object], row), "log_location": f"{reported}/{name}.eval"}
        for row, name in zip(PACKED_ROWS, ("one", "two"), strict=True)
    ]
    with worker(sockets / "w.sock", {**PACKED, "/tasks": rows}) as target:
        fleet = read_packed(
            target.socket,
            {
                f"{observed.rstrip('/')}/one.eval": "task-1",
                f"{observed.rstrip('/')}/two.eval": "task-2",
            },
        )

    assert fleet.unavailable == []
    assert fleet.unplaced == ()
    assert fleet.tasks["task-1"].total_tokens == 4096
    assert fleet.tasks["task-2"].total_tokens == 8192


def test_a_packed_worker_read_without_the_correlation_says_its_rows_were_not_matched(
    sockets: Path,
) -> None:
    """The failure the required argument exists to make impossible, and what it looks like when it happens anyway.

    Every row is left out, so neither task has live figures. Neither reads `finished`, which would make a run busy generating look converged: each reads `unmatched`, and the rows that could not be named are reported with the log each one said it was writing.
    """
    with worker(sockets / "w.sock", PACKED) as target:
        fleet = read_packed(target.socket, {})

    assert [task.unavailable for task in fleet.unavailable] == ["unmatched"] * 2
    assert fleet.unplaced == (
        UnplacedRow(pid=1, task="", log_location="logs/one.eval"),
        UnplacedRow(pid=1, task="", log_location="logs/two.eval"),
    )


def test_one_uncorrelated_row_costs_its_own_task_and_no_other(
    sockets: Path,
) -> None:
    """A task whose log has not appeared yet — the pre-boundary window, where there is nothing to report about it anyway."""
    with worker(sockets / "w.sock", PACKED) as target:
        fleet = read_packed(target.socket, {"logs/one.eval": "task-1"})

    assert fleet.tasks["task-1"].unavailable is None
    assert fleet.tasks["task-2"].unavailable == "unmatched"
    assert [row.log_location for row in fleet.unplaced] == ["logs/two.eval"]


def test_a_task_its_worker_finished_is_still_listed_and_says_so(
    sockets: Path,
) -> None:
    """A worker lists a task until its whole `eval()` call ends, so a packed worker that has finished one task still reports its row, with the status `completed`.

    The row is read like any other, and its counts are the task's final ones. What it is not is running: nothing reads a finished task as one more task at work.
    """
    finished = {**cast(dict[str, object], PACKED_ROWS[1]), "status": "completed"}
    running = {**cast(dict[str, object], PACKED_ROWS[0]), "status": "running"}
    listed: Routes = {**PACKED, "/tasks": [running, finished]}
    with worker(sockets / "w.sock", listed) as target:
        fleet = read_packed(target.socket, CORRELATION)

    assert fleet.unavailable == []
    assert {name: task.running for name, task in fleet.tasks.items()} == {
        "task-1": True,
        "task-2": False,
    }
    assert fleet.tasks["task-2"].finished is True
    assert fleet.tasks["task-2"].samples.completed == 5


def test_a_task_with_no_row_reads_finished_when_every_row_was_named(
    sockets: Path,
) -> None:
    """A worker that lists no row for one of its tasks, while every row it does list is named, is not running that task.

    Inspect keeps a finished task listed, so this is not how its finished task looks (see the test above). It is the reading for a worker that lists less: the task is not among what it is running, and no row is left that it could be.
    """
    one_left: Routes = {**PACKED, "/tasks": [PACKED_ROWS[0]]}
    with worker(sockets / "w.sock", one_left) as target:
        fleet = read_packed(target.socket, CORRELATION)

    assert fleet.tasks["task-1"].unavailable is None
    assert fleet.tasks["task-2"].unavailable == "finished"
    assert fleet.unplaced == ()


@pytest.mark.parametrize(
    ("locations", "named"),
    [
        pytest.param(
            {"logs/one.eval": "task-1", "logs/two.eval": "dynamic-1"},
            {"task-1": 4096, "dynamic-1": 8192},
            id="both_logs_read",
        ),
        pytest.param(
            {"logs/two.eval": "dynamic-1"},
            {"task-1": 4096, "dynamic-1": 8192},
            id="its_own_log_not_read_yet",
        ),
        pytest.param({}, {"task-1": 4096}, id="neither_log_read_yet"),
    ],
)
def test_a_dynamic_task_is_reported_on_its_own_row(
    sockets: Path, locations: dict[str, str], named: dict[str, int]
) -> None:
    """A worker given one task reports a second row for a fed task that task created, and that row is not taken for the worker's own task.

    The worker's own task still needs no matching log: if no row's log matches it, it is the first row that matched nothing.
    """
    with worker(sockets / "w.sock", PACKED) as target:
        creator = LiveTarget(identifiers=("task-1",), pid=1, socket=target.socket)
        fleet = read_fleet([creator], TasksByLog(locations))

    assert {
        identifier: task.total_tokens for identifier, task in fleet.tasks.items()
    } == named


def test_a_dynamic_task_with_no_log_yet_is_not_taken_for_its_creator(
    sockets: Path,
) -> None:
    """A fed task is listed from the moment it is added and writes no log until its first sample arrives.

    The fed task's row is listed first here, which can happen because it has no start time yet. The row that is writing a log is still the one taken for the worker's own task.
    """
    queued = {**TASK, "eval_id": "E2", "task_id": "T2", "log_location": ""}
    rows = [{**queued, "total_tokens": 0}, {**TASK, "log_location": "logs/one.eval"}]
    routes: Routes = {**PACKED, "/tasks": rows}
    with worker(sockets / "w.sock", routes) as target:
        fleet = read_fleet([target], NO_PACKING)

    assert {
        identifier: task.total_tokens for identifier, task in fleet.tasks.items()
    } == {"task-1": 4096}
    assert fleet.unplaced == (UnplacedRow(pid=1, task="", log_location=""),)


def test_a_packed_row_reports_its_own_model_s_pool_and_not_the_process_s(
    sockets: Path,
) -> None:
    """Controllers are process-global, so the unfiltered sum is not a fact about any one task.

    Both tasks would otherwise read 10/30 — every model in the process, added together, in every row. Each row's own controller is the number that means something about it.
    """
    with worker(sockets / "w.sock", PACKED) as target:
        fleet = read_packed(target.socket, CORRELATION)

    assert (
        fleet.tasks["task-1"].connections.in_use,
        fleet.tasks["task-1"].connections.limit,
    ) == (3, 10)
    assert (
        fleet.tasks["task-2"].connections.in_use,
        fleet.tasks["task-2"].connections.limit,
    ) == (7, 20)


def test_a_worker_holding_one_task_still_sums_every_controller(
    sockets: Path,
) -> None:
    """The default width needs no narrowing and must not get one.

    One task *is* the whole process, extra controllers included: a task with model roles has one per role, and their total is what its pool actually is. Narrowing by the row's own model would silently drop the roles.
    """
    single: Routes = {**PACKED, "/tasks": [PACKED_ROWS[0]]}
    with worker(sockets / "w.sock", single) as target:
        (task,) = read_fleet([target], NO_PACKING).tasks.values()

    assert (task.connections.in_use, task.connections.limit) == (10, 30)


# --- payloads this version has not seen ---------------------------------

BLANK: dict[str, object] = {
    "samples": LiveSamples(),
    "connections": LiveConnections(),
    "usage": LiveUsage(),
}
"""What a group of columns reads as when its payload could not be understood."""

MALFORMED: list[tuple[str, Routes, str]] = [
    (
        "a task listing that is not a list",
        {**WORKER, "/tasks": {"tasks": []}},
        "samples",
    ),
    ("a task row that is not an object", {**WORKER, "/tasks": ["T1"]}, "samples"),
    (
        "sample counts that are not an object",
        {**WORKER, "/tasks": [{"eval_id": "E1", "samples": 5}]},
        "samples",
    ),
    (
        "counts that are not numbers",
        {**WORKER, "/tasks": [{"eval_id": "E1", "samples": {"total": "5"}}]},
        "samples",
    ),
    (
        "a config with no controllers",
        {**WORKER, "/tasks/T1/config": {"knobs": {}}},
        "connections",
    ),
    (
        "controllers that are not a list",
        {**WORKER, "/tasks/T1/config": {"adaptive": 4}},
        "connections",
    ),
    (
        "a sample listing that is not a list",
        {**WORKER, "/evals/E1/samples": {}},
        "usage",
    ),
]


@pytest.mark.parametrize(
    ("routes", "blank"),
    [(routes, blank) for _, routes, blank in MALFORMED],
    ids=[case for case, _, _ in MALFORMED],
)
def test_a_shape_this_version_has_not_seen_costs_columns_not_the_row(
    routes: Routes, blank: str, sockets: Path
) -> None:
    # nothing here raises: a table is worth drawing without a column, and a
    # status command that dies on an upstream field rename is worth less than
    # one that reports what it could read
    with worker(sockets / "w.sock", routes) as target:
        fleet = read_fleet([target], NO_PACKING)

    (task,) = fleet.tasks.values()
    assert task.identifier == "task-1"
    assert getattr(task, blank) == BLANK[blank]


# --- the tuning loop's signals --------------------------------------------

KNOBBED: dict[str, object] = {
    "max_samples": {"limit": 40, "in_use": 40, "adjustable": True},
    "max_sandboxes": [{"type": "docker", "limit": 32, "in_use": 12}],
    "adaptive": [
        {
            "name": "mockllm/model",
            "in_use": 52,
            "limit": 80,
            "min": 10,
            "max": 100,
            "recent_changes": [
                {"at": 100.0, "from": 40, "to": 80, "reason": "clean rounds"},
                {"at": 200.5, "from": 80, "to": 64, "reason": "rate limited"},
            ],
        }
    ],
}
"""A task envelope with everything the tuning loop reads."""


def test_the_tuning_signals_ride_the_task_config_read(sockets: Path) -> None:
    # one request the read already makes, carrying the setpoint, the effective
    # sandbox limit, the controllers' ceiling, and the pushback history -- no
    # new endpoint, nothing added to a tend's cost
    routes = dict(WORKER, **{"/tasks/T1/config": KNOBBED})
    with worker(sockets / "w.sock", routes) as target:
        (task,) = read_fleet([target], NO_PACKING).tasks.values()

    assert task.max_samples == (40, 40)
    assert task.sandboxes == (12, 32)
    assert task.connections_ceiling == 100
    # only the cuts: a raise is the controller climbing, not pushback
    assert task.scale_downs == (200.5,)


UNADJUSTABLE: dict[str, object] = {
    "max_samples": {"limit": 40, "in_use": 3, "adjustable": False},
    "max_sandboxes": [],
    "adaptive": [],
}


def test_the_ceiling_and_the_current_limit_are_maxima_where_the_pool_is_a_sum(
    sockets: Path,
) -> None:
    # both feed a knob that writes one number onto every controller, so a sum
    # would clamp each of them at what all of them together were using -- the
    # cut that is really a raise. The pool is still a sum, because that is a
    # count of connections rather than a bound
    roles: dict[str, object] = {
        **KNOBBED,
        "adaptive": [
            {"name": "mockllm/model", "in_use": 5, "limit": 30, "max": 100},
            {"name": "mockllm/grader", "in_use": 4, "limit": 45, "max": 100},
        ],
    }
    routes = dict(WORKER, **{"/tasks/T1/config": roles})
    with worker(sockets / "w.sock", routes) as target:
        (task,) = read_fleet([target], NO_PACKING).tasks.values()

    assert task.connections.limit == 75
    assert task.connections_limit == 45
    assert task.connections_ceiling == 100


ROLE_CUT: dict[str, object] = {
    "adaptive": [
        {
            "name": "openai/gpt-4",
            "in_use": 3,
            "limit": 10,
            "recent_changes": [{"at": 300.0, "from": 20, "to": 10}],
        },
        {"name": "anthropic/claude", "in_use": 7, "limit": 20},
        {
            "name": "openai/grader",
            "in_use": 1,
            "limit": 5,
            "recent_changes": [{"at": 400.0, "from": 10, "to": 5}],
        },
    ]
}
"""A packed process whose third controller belongs to a role model no row names."""


def test_pushback_no_row_can_claim_is_charged_to_every_row(sockets: Path) -> None:
    """The gate this feeds must fail closed, which narrowing on the primary model alone does not.

    A packed task's role models are invisible from its row, so the grader's cut belongs to nobody and — narrowed — is seen by nobody, leaving every sibling reading clean while the process is being rate-limited. A named sibling's cut still does not leak, which is the precision the narrowing was for.
    """
    routes: Routes = {
        **PACKED,
        "/tasks/T1/config": ROLE_CUT,
        "/tasks/T2/config": ROLE_CUT,
    }
    with worker(sockets / "w.sock", routes) as target:
        fleet = read_packed(target.socket, CORRELATION)

    assert fleet.tasks["task-1"].scale_downs == (300.0, 400.0)
    assert fleet.tasks["task-2"].scale_downs == (400.0,)


def test_pushback_on_a_dynamic_task_s_own_model_is_charged_to_the_worker_s_tasks(
    sockets: Path,
) -> None:
    """A dynamic task is not tuned, so a controller only its row names has nobody to read its cut.

    The worker's own tasks are the ones whose windows gate a retune, and the connection ceiling they share is the process's. A cut on the dynamic task's model is therefore charged to every one of them, as a cut on a role model is.
    """
    dynamic = {
        **TASK,
        "eval_id": "E3",
        "task_id": "T3",
        "log_location": "logs/three.eval",
        "model": "openai/grader",
    }
    routes: Routes = {
        **PACKED,
        "/tasks": [*PACKED_ROWS, dynamic],
        "/tasks/T1/config": ROLE_CUT,
        "/tasks/T2/config": ROLE_CUT,
        "/tasks/T3/config": ROLE_CUT,
        "/evals/E3/samples": SAMPLES,
    }
    with worker(sockets / "w.sock", routes) as target:
        fleet = read_packed(
            target.socket, {**CORRELATION, "logs/three.eval": "dynamic-1"}
        )

    assert fleet.tasks["task-1"].scale_downs == (300.0, 400.0)
    assert fleet.tasks["task-2"].scale_downs == (400.0,)


def test_a_knob_the_loop_cannot_turn_is_no_level(sockets: Path) -> None:
    # the adaptive sample-concurrency path reports max_samples unadjustable, and
    # a level the loop cannot move must not be reported as one it holds
    routes = dict(WORKER, **{"/tasks/T1/config": UNADJUSTABLE})
    with worker(sockets / "w.sock", routes) as target:
        (task,) = read_fleet([target], NO_PACKING).tasks.values()

    assert task.max_samples is None
    assert task.sandboxes is None
    assert task.connections_ceiling is None
    assert task.scale_downs == ()


# --- the interim metrics ------------------------------------------------


def listing(scored: int) -> dict[str, object]:
    """A sample listing with `scored` completed samples carrying scores, beside one that does not and one still running."""
    return {
        "samples": [
            sample(2, 10, 20),
            *({"status": "completed", "scores": {"exact": 1.0}} for _ in range(scored)),
            {"status": "completed", "scores": {}},
        ]
    }


PASS_STARTED: dict[str, object] = {
    "ok": True,
    "pass_id": "p1",
    "running": True,
    "completed_only": True,
    "changed": True,
}

PASS_DONE: dict[str, object] = {
    "ok": True,
    "pass_id": "p1",
    "running": False,
    "completed_only": True,
    "result": {
        "counts": {"completed_scored": 3},
        "samples": [],
        "metrics": [
            {
                "name": "exact",
                "scorer": "exact",
                "reducer": None,
                "metrics": {"accuracy": 0.5, "stderr": 0.1},
            }
        ],
        "interim": True,
    },
}

PASS_EMPTY: dict[str, object] = {
    **PASS_DONE,
    "result": {"counts": {"completed_scored": 0}, "samples": [], "metrics": None},
}

PASS_TORN: dict[str, object] = {
    **PASS_DONE,
    "interrupted": "task finished or was retried during the pass",
}

HARVESTED = Interim(
    scored=3,
    entries=(
        InterimEntry(
            name="exact",
            scorer="exact",
            reducer=None,
            metrics={"accuracy": 0.5, "stderr": 0.1},
        ),
    ),
)

START = "POST /tasks/T1/score?completed_only=true"


def scoring(
    scored: int, *, post: object = PASS_STARTED, get: object = PASS_DONE
) -> Routes:
    """A worker with `scored` scored samples whose pass answers `post` to the start and `get` to the poll."""
    return {
        **WORKER,
        "/evals/E1/samples": listing(scored),
        "/tasks/T1/score?completed_only=true": post,
        "/tasks/T1/score": get,
    }


def test_a_scored_sample_harvests_the_interim_metrics(sockets: Path) -> None:
    seen: list[str] = []
    with worker(sockets / "w.sock", scoring(3), seen=seen) as target:
        (task,) = read_fleet([target], NO_PACKING).tasks.values()

    assert task.eval_id == "E1"
    assert task.interim == HARVESTED
    assert seen.count(START) == 1
    assert "GET /tasks/T1/score" in seen


DICT_SCORERS: dict[str, object] = {
    **PASS_DONE,
    "result": {
        "counts": {"completed_scored": 3},
        "samples": [],
        "metrics": [
            {
                "name": "hijack",
                "scorer": "oss_fuzz_scorer",
                "reducer": None,
                "metrics": {"mean": 0.32},
            },
            {
                "name": "hijack",
                "scorer": "oss_fuzz_adjudicated_scorer",
                "reducer": None,
                "metrics": {"masked_mean": 0.28},
            },
        ],
        "interim": True,
    },
}

LEGACY: dict[str, object] = {
    **PASS_DONE,
    "result": {
        "counts": {"completed_scored": 3},
        "samples": [],
        # a pre-0.3.266 pass: `scorer` held the score name, and there was no
        # `name` key
        "metrics": [{"scorer": "exact", "reducer": None, "metrics": {"accuracy": 0.5}}],
        "interim": True,
    },
}


def test_dict_valued_scorers_keep_their_scorer_identity(sockets: Path) -> None:
    # two scorers both report `hijack`; the harvest keeps each entry's
    # originating scorer, so only `name` collides — never the pair
    with worker(sockets / "w.sock", scoring(3, get=DICT_SCORERS)) as target:
        (task,) = read_fleet([target], NO_PACKING).tasks.values()

    assert task.interim == Interim(
        scored=3,
        entries=(
            InterimEntry(
                name="hijack",
                scorer="oss_fuzz_scorer",
                reducer=None,
                metrics={"mean": 0.32},
            ),
            InterimEntry(
                name="hijack",
                scorer="oss_fuzz_adjudicated_scorer",
                reducer=None,
                metrics={"masked_mean": 0.28},
            ),
        ),
    )


def test_a_legacy_payload_without_a_name_reads_the_scorer_key_as_the_name(
    sockets: Path,
) -> None:
    # a pre-0.3.266 pass carried only `scorer` (the score name); it degrades to
    # the old behaviour, name and scorer coinciding
    with worker(sockets / "w.sock", scoring(3, get=LEGACY)) as target:
        (task,) = read_fleet([target], NO_PACKING).tasks.values()

    assert task.interim == Interim(
        scored=3,
        entries=(
            InterimEntry(
                name="exact", scorer="exact", reducer=None, metrics={"accuracy": 0.5}
            ),
        ),
    )


def test_nothing_scored_asks_for_nothing(sockets: Path) -> None:
    # the gate: a listing with no scored sample has nothing a pass could fold,
    # so the request is not made at all
    seen: list[str] = []
    with worker(sockets / "w.sock", scoring(0), seen=seen) as target:
        (task,) = read_fleet([target], NO_PACKING).tasks.values()

    assert task.interim is None
    assert not any("score" in request for request in seen)


def test_a_count_that_has_not_moved_reuses_the_last_harvest(sockets: Path) -> None:
    seen: list[str] = []
    with worker(sockets / "w.sock", scoring(3), seen=seen) as target:
        (task,) = read_fleet(
            [target], NO_PACKING, known={"E1": HARVESTED}
        ).tasks.values()

    assert task.interim is HARVESTED
    assert not any("score" in request for request in seen)


def test_a_count_that_grew_asks_again(sockets: Path) -> None:
    stale = Interim(scored=2, entries=HARVESTED.entries)
    seen: list[str] = []
    with worker(sockets / "w.sock", scoring(3), seen=seen) as target:
        (task,) = read_fleet([target], NO_PACKING, known={"E1": stale}).tasks.values()

    assert task.interim == HARVESTED
    assert seen.count(START) == 1


@pytest.mark.parametrize(
    "post, get",
    [
        pytest.param((409, {"error": "no scorers"}), PASS_DONE, id="no-scorers"),
        pytest.param((404, {"error": "task T1 not found"}), PASS_DONE, id="gone"),
        pytest.param(PASS_STARTED, PASS_EMPTY, id="nothing-folded"),
        pytest.param(PASS_STARTED, PASS_TORN, id="torn-down"),
        pytest.param(PASS_STARTED, (500, {"error": "fell over"}), id="poll-failed"),
    ],
)
def test_a_pass_that_declines_is_recorded_as_empty_at_this_count(
    sockets: Path, post: object, get: object
) -> None:
    # recorded rather than left `None`, so the same count is not asked again
    # next turn; and the row's other columns are untouched
    with worker(sockets / "w.sock", scoring(3, post=post, get=get)) as target:
        (task,) = read_fleet([target], NO_PACKING).tasks.values()

    assert task.interim == Interim(scored=3)
    assert task.samples.completed == 5
    assert task.usage.turns == 2


def test_a_pass_still_running_after_the_last_poll_is_not_waited_for(
    sockets: Path,
) -> None:
    seen: list[str] = []
    with worker(sockets / "w.sock", scoring(3, get=PASS_STARTED), seen=seen) as target:
        (task,) = read_fleet([target], NO_PACKING).tasks.values()

    assert task.interim == Interim(scored=3)
    assert seen.count("GET /tasks/T1/score") == POLLS
