"""What `status --json`, `tend --json` and `launch --json` print is the whole of a turn's result, whatever the run has been through.

The three commands print the result object as it stands (`_cli.turn.turn_json`, `_cli.launch._launch_json`), so every field of every record in it is output, and a field JSON cannot write fails the command only in the runs that fill it. Two checks, for the two ways that can go wrong. The types the result is declared with are walked, so a field JSON cannot write fails here on the day it is added, whether or not any test fills it. And the three commands are run on a run that has been through a ruling of every kind, a hand-back, a dynamic task and a scan, which is where a field that is empty in a clean run holds something.
"""

import dataclasses
import json
import types
from collections.abc import Callable, Iterator, Mapping
from enum import Enum
from pathlib import Path
from typing import Any, Literal, Union, get_args, get_origin, get_type_hints

import pytest
from click.testing import CliRunner
from inspect_steward._cli.main import steward
from inspect_steward._evalset.manifest import read_manifest, write_manifest
from inspect_steward._launch.launch import Launch
from inspect_steward._scan import initialize_scan, sync_scan
from inspect_steward._tend.turn import TendResult
from inspect_steward._workspace import Workspace, create_workspace
from pydantic import BaseModel

from ._logs import SynthSample, SynthTask, write_log
from .anomaly.test_scan_items import MATERIAL, SCAN_ID, record
from .launch._fake import fake_capture
from .marks._runner import apply_marks
from .schedule.test_tend import paused, prepared, turn
from .signoff.test_written_marks import excluded_while_alive
from .timer._fake import fake_cron

# --- the declared types ------------------------------------------------------

SCALARS = (str, int, float, bool, type(None))
"""What JSON writes as itself."""

KEYS = (str, int)
"""What a dict may be keyed by: JSON writes a text key as it is and a number as text, and refuses everything else."""

STRINGIFIED = (Enum, Path, BaseModel)
"""The types that are printed through `str`: an enum member, a path, and a manifest record nested in a turn. A type added here is printed that way too, so it is added only where its `str` is what a reader of the output should get."""


def parts(declared: Any, where: str, seen: set[type]) -> Iterator[tuple[str, Any]]:
    """Every dict key type and every type with no parts that a declared type reaches, each with the path of fields that leads to it.

    Args:
        declared: A type as a field declares it.
        where: The path of fields that leads to it.
        seen: The dataclasses already walked, each of which is walked once.

    Yields:
        `("key", type)` for the key type of a dict, and `("value", type)` for a type that is printed whole.
    """
    origin = get_origin(declared)
    if origin in (Union, types.UnionType):
        for option in get_args(declared):
            yield from parts(option, where, seen)
    elif origin is Literal:
        for value in get_args(declared):
            yield f"value {where}", type(value)
    elif isinstance(origin, type) and issubclass(origin, Mapping):
        key, value = get_args(declared)
        yield f"key {where}", key
        yield from parts(value, f"{where}{{}}", seen)
    elif origin is not None:
        for item in get_args(declared):
            if item is not Ellipsis:
                yield from parts(item, f"{where}[]", seen)
    elif dataclasses.is_dataclass(declared) and isinstance(declared, type):
        if declared in seen:
            return
        seen.add(declared)
        hints = get_type_hints(declared)
        for field in dataclasses.fields(declared):
            yield from parts(hints[field.name], f"{where}.{field.name}", seen)
    else:
        yield f"value {where}", declared


def writable(part: str, declared: Any) -> bool:
    """Whether JSON can write one part of a result: a dict key it accepts, or a value it writes as itself or through `str`."""
    if part.startswith("key "):
        return declared in KEYS
    if declared is Any:
        # an open record read from JSON in the first place: a journal event's
        # fields, a log header's own dicts
        return True
    return isinstance(declared, type) and issubclass(declared, (*SCALARS, *STRINGIFIED))


@pytest.mark.parametrize("result", [TendResult, Launch])
def test_every_field_of_a_json_output_is_declared_as_something_json_can_write(
    result: type,
) -> None:
    """A dict keyed by anything but text or a number makes `json.dumps` raise, and only in the runs that fill it. So the declared types are checked, and a field of such a type fails here before any run meets it."""
    refused = sorted(
        f"{part}: {declared}"
        for part, declared in parts(result, result.__name__, set())
        if not writable(part, declared)
    )

    assert refused == []


def test_the_walk_refuses_a_dict_keyed_by_a_pair() -> None:
    """The check above is only worth having if it fails for the fault it is there for."""

    @dataclasses.dataclass
    class Inner:
        counts: dict[tuple[str, str], int]
        call: Callable[[], int]

    @dataclasses.dataclass
    class Outer:
        inner: list[Inner]

    refused = [
        part
        for part, declared in parts(Outer, "Outer", set())
        if not writable(part, declared)
    ]

    assert refused == ["key Outer.inner[].counts", "value Outer.inner[].call[]"]


# --- a run that has been through everything ------------------------------------

EARLY, LATER = "2026-08-23T19:00:00+00:00", "2026-08-23T21:00:00+00:00"
CREATOR = SynthTask("search", samples=2)
FED = SynthTask("rollouts", samples=4, fed=True)
PROBE = SynthTask("probe", samples=4)
ECHO = SynthTask("echo", samples=4)
ADDITION = SynthTask("addition", samples=4)
TASKS = [CREATOR, PROBE, ECHO, ADDITION]


def errored(n: int, function: str) -> SynthSample:
    """A sample that raised in `function`, which is what its class is named after."""
    return SynthSample(
        n,
        error="ValueError('boom')",
        traceback=(
            "Traceback (most recent call last):\n"
            f'  File "/app/evals/tasks.py", line 10, in {function}\n'
            '    raise ValueError("boom")\n'
            "ValueError: boom\n"
        ),
    )


def error_class(function: str) -> str:
    return f"error:ValueError@evals/tasks.py:{function}"


def run(*argv: str) -> Any:
    return CliRunner().invoke(steward, list(argv))


def rule(finding: str, disposition: str, *more: str) -> None:
    ruled = run(
        "rule",
        finding,
        "--disposition",
        disposition,
        "--by",
        "kaia",
        "--reason",
        "decided",
        *more,
    )
    assert ruled.exit_code == 0, ruled.output


@pytest.fixture
def eventful(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Workspace:
    """A paused run that scans, with a ruling of every kind in force, two of them written into the logs or owed, an `exclude` handed back, a proposal standing, and a dynamic task's log its worker left unfinished.

    Paused, so that the `rerun` stays pending and no tend starts a worker.
    """
    create_workspace(tmp_path, git=False)
    workspace, manifest = prepared(tmp_path, TASKS)
    write_manifest(
        manifest.model_copy(update={"scan": MATERIAL, "eval_set_id": SCAN_ID}),
        workspace.manifest,
    )
    initialize_scan(MATERIAL, log_dir=str(workspace.logs), scan_id=SCAN_ID)
    monkeypatch.chdir(workspace.root)
    fake_cron(monkeypatch)
    fake_capture(monkeypatch, read_manifest(workspace.manifest))
    paused(workspace)

    # the creator's first worker died and left its dynamic task's log
    # unfinished, after an `exclude` was ruled on that log's two errors; the
    # creator then finished in a second worker
    write_log(workspace.logs, CREATOR, status="started", run_id="run-1", created=EARLY)
    write_log(
        workspace.logs,
        FED,
        status="started",
        run_id="run-1",
        created=EARLY,
        samples=[errored(1, "rollout"), errored(2, "rollout")]
        + [SynthSample(n, score=1.0) for n in (3, 4)],
    )
    dynamic = excluded_while_alive(workspace, TASKS, FED, errored=2)
    write_log(workspace.logs, CREATOR, run_id="run-2", created=LATER)
    probe = write_log(
        workspace.logs,
        PROBE,
        completed=3,
        samples=[
            errored(1, "zeroed"),
            SynthSample(2, limit="operator", limit_reason="killed", score=0.0),
            SynthSample(3, score=1.0),
            SynthSample(4, score=1.0),
        ],
    )
    record(workspace, str(probe), uuid="flagged", value=True, label="reward_hacking")
    record(workspace, str(probe), uuid="clean", value=False, label=None)
    sync_scan(log_dir=str(workspace.logs), scan_id=SCAN_ID)
    write_log(
        workspace.logs,
        ECHO,
        completed=2,
        samples=[errored(1, "excluded"), errored(2, "rerun")]
        + [SynthSample(n, score=1.0) for n in (3, 4)],
    )
    write_log(workspace.logs, ADDITION, status="started", created=EARLY)
    turn(workspace)

    rule(error_class("excluded"), "exclude")
    rule(error_class("zeroed"), "zero")
    rule(error_class("rerun"), "rerun")
    rule("limit:operator", "score")
    rule("task:vanished", "accept", "--effect", "addition stands unfinished")
    rule("reward_hacking", "dismiss")
    proposed = run("propose", dynamic, "--action", "score", "--reason", "they stand")
    assert proposed.exit_code == 0, proposed.output
    turn(workspace)
    apply_marks(workspace)
    return workspace


def handed_back(window: dict[str, Any]) -> tuple[str, str, bool]:
    """An open window as printed: its class, its state, and whether it holds samples an `exclude` was handed back for."""
    resolution: dict[str, Any] | None = window["resolution"]
    return (
        window["class_key"],
        window["state"],
        resolution is not None and resolution["outcome"] == "unwritable",
    )


@pytest.mark.parametrize(
    "command",
    [("status", "--json"), ("tend", "--json"), ("launch", "--no-timer", "--json")],
    ids=["status", "tend", "launch"],
)
def test_the_json_output_of_a_run_that_has_been_through_everything_is_a_document(
    command: tuple[str, ...], eventful: Workspace
) -> None:
    """Each command exits 0 and prints one JSON document, with the records a clean run leaves empty filled in: the marks of the `exclude` and the `zero`, the open window an `exclude` was handed back into, the proposal on it, the pending `rerun`, the dynamic task's row, and the scan's coverage."""
    printed = run(*command)

    assert printed.exit_code == 0, printed.output
    document = json.loads(printed.output)
    result = document["turn"] if command[0] == "launch" else document
    assert [
        (counts["class_key"], counts["written"], counts["waiting"])
        for counts in result["dispositions"]["marks"]
    ] == [(error_class("excluded"), 1, 0), (error_class("zeroed"), 0, 1)]
    assert sorted(handed_back(window) for window in result["anomalies"]["open"]) == [
        (error_class("rerun"), "ruled", False),
        (f"{error_class('rollout')}:dynamic", "proposed", True),
    ]
    assert sorted(
        window["ruling"]["disposition"] for window in result["anomalies"]["settled"]
    ) == ["accept", "dismiss", "exclude", "score", "zero"]
    assert len(result["anomalies"]["proposals"]) == 1
    assert result["summary"]["states"]["dynamic"] == 1
    assert result["scan"] is not None and result["coverage"]["by_task"]
