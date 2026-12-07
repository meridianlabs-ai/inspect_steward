"""Carrying a marking ruling out: the executor, the record, and the runner in-process.

The suite stands in for the runner's launch (`conftest.py`), so a turn records a run and starts nothing; `apply_marks` then runs it here. What that buys is every claim about the *tend's* side — one run per ruling, none while one is running, a bounded retry, deferral around live workers — without a process in the loop, and the runner's own body exercised over a real log rather than a mock of one. The real, detached runner is the live tests' claim (`test_exclude_live.py`, `test_zero_live.py`).
"""

import math
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal, cast

import pytest
from inspect_ai._eval.eval_set_manifest import INSPECT_EVAL_SET_CAPTURE
from inspect_ai.log import edit_score, read_eval_log, write_eval_log
from inspect_ai.scorer import ScoreEdit
from inspect_steward._anomaly.applied import RULING_APPLIED, read_applied
from inspect_steward._anomaly.fold import read_anomalies
from inspect_steward._anomaly.model import Anomalies, AnomalyState, Disposition
from inspect_steward._evalset.instances import Instance
from inspect_steward._evalset.observe import (
    ObservedTasks,
    RunMatch,
    TaskObservation,
    TaskState,
)
from inspect_steward._marks import MARK_ATTEMPTS, Target, read_runs, resolve_runs
from inspect_steward._marks.edit import provenance
from inspect_steward._marks.run import (
    _collect_empty_attempts,
    _decision,
    _selectors,
    _Side,
    run_mark,
)
from inspect_steward._marks.state import (
    record_exited,
    record_intent,
    record_launched,
)
from inspect_steward._scan import sync_scan
from inspect_steward._signoff import FAILED, UNWRITTEN, check
from inspect_steward._tend.rulings import MarkCounts
from inspect_steward._worker import Fleet
from inspect_steward._workspace import (
    ACTION,
    PAUSED,
    RESUMED,
    JournalEvent,
    Workspace,
    append_event,
    read_journal,
)

from .._logs import SynthSample, SynthTask, synth_manifest, write_log
from ..anomaly.test_items import CLASS, errored, erroring, ruling
from ..anomaly.test_rulings import (
    IDENT,
    apply,
    attempt,
    census,
    inst,
    manifest_row,
    over,
    workspace_at,
)
from ..anomaly.test_scan_items import (
    SCAN_ID,
    TASK,
    corrupt,
    parquet,
    record,
    rule,
    scanning,
)
from ..schedule.test_tend import prepared, turn
from ._runner import apply_marks


def applications(workspace: Workspace) -> list[dict[str, Any]]:
    return [
        event.payload
        for event in read_journal(workspace.journal).events
        if event.type == ACTION and event.payload.get("action") == RULING_APPLIED
    ]


def edited(event: dict[str, Any]) -> list[dict[str, Any]]:
    return cast(list[dict[str, Any]], event["edited"])


# --- through real turns ----------------------------------------------------


def test_an_exclusion_is_one_run_and_the_next_turn_finds_it_written(
    tmp_path: Path,
) -> None:
    workspace = erroring(tmp_path, errors=2, samples=4)
    turn(workspace)
    ruling(workspace, "exclude", effect="2 samples excluded from scoring")

    started = turn(workspace)

    # the turn recorded one run addressing the two ruled samples, and reports
    # both as not yet written -- applied is a state, and it is not yet reached
    (run,) = read_runs(workspace.marks_runs).values()
    assert run.disposition is Disposition.EXCLUDE
    assert sorted(target.sample_id for target in run.targets) == ["s0", "s1"]
    assert sorted(started.dispositions.owed) == ["uuid-s0-1", "uuid-s1-1"]
    assert UNWRITTEN in [blocker.kind for blocker in check(started, None)]

    applied = apply_marks(workspace)
    settled = turn(workspace)

    assert applied == [run.run]
    (event,) = applications(workspace)
    assert event["for"] == run.ruling_ts and event["run"] == run.run
    (entry,) = edited(event)
    assert sorted(entry["uuids"]) == ["uuid-s0-1", "uuid-s1-1"]
    assert settled.dispositions.owed == {}
    assert UNWRITTEN not in [blocker.kind for blocker in check(settled, None)]
    # and no second run: the remainder is empty
    assert len(read_runs(workspace.marks_runs)) == 1
    log = read_eval_log(entry["location"])
    excluded = {
        str(sample.id): (sample.scores or {})["exact"]
        for sample in log.samples or []
        if sample.error is not None
    }
    assert all(math.isnan(score.as_float()) for score in excluded.values())
    assert {score.reason for score in excluded.values()} == {"excluded"}


def test_a_run_still_running_is_not_started_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = erroring(tmp_path)
    turn(workspace)
    ruling(workspace, "exclude", effect="2 samples excluded from scoring")
    turn(workspace)
    (run,) = read_runs(workspace.marks_runs).values()
    # the stood-in launch records pid 0; a scan that finds it carrying the run
    # id is a runner still going
    monkeypatch.setattr("inspect_steward._marks.state.scan_runs", lambda: {0: run.run})

    turn(workspace)

    assert len(read_runs(workspace.marks_runs)) == 1


def test_a_run_that_ends_without_writing_is_retried_then_reported(
    tmp_path: Path,
) -> None:
    """Three attempts, then the turn says it could not, every turn until somebody rules afresh."""
    workspace = erroring(tmp_path)
    turn(workspace)
    ruling(workspace, "exclude", effect="2 samples excluded from scoring")

    for expected in range(1, MARK_ATTEMPTS + 1):
        result = turn(workspace)
        runs = list(read_runs(workspace.marks_runs))
        assert len(runs) == expected
        assert runs[-1].endswith(f"-{expected}")
        assert result.failures == []

    given_up = turn(workspace)

    assert len(read_runs(workspace.marks_runs)) == MARK_ATTEMPTS
    (failure,) = given_up.failures
    assert "could not write the exclude on openai.APITimeoutError errors" in failure
    assert f"failed {MARK_ATTEMPTS} times" in failure
    assert "run.log" in failure
    assert FAILED in [blocker.kind for blocker in check(given_up, None)]


def test_a_zero_is_held_while_the_run_is_paused(tmp_path: Path) -> None:
    # pausing means no new workers, and a zero's side run starts some. An
    # exclusion writes a file and proceeds, as a re-run's invalidation does
    workspace = erroring(tmp_path)
    turn(workspace)
    append_event(workspace.journal, PAUSED, by="test", reason="hold")
    ruling(workspace, "zero", effect="2 samples scored zero")

    turn(workspace)
    assert read_runs(workspace.marks_runs) == {}

    append_event(workspace.journal, RESUMED)
    turn(workspace)

    (run,) = read_runs(workspace.marks_runs).values()
    assert run.disposition is Disposition.ZERO


def test_the_runner_finds_nothing_left_after_a_crash_between_write_and_record(
    tmp_path: Path,
) -> None:
    """The log is the witness: a second run over a written log books it without editing twice."""
    workspace = erroring(tmp_path)
    turn(workspace)
    ruling(workspace, "exclude", effect="2 samples excluded from scoring")
    turn(workspace)
    apply_marks(workspace)
    # the crash: the effect landed, the journal line did not
    journal = workspace.journal.read_text(encoding="utf-8").splitlines()
    workspace.journal.write_text(
        "\n".join(line for line in journal if RULING_APPLIED not in line) + "\n",
        encoding="utf-8",
    )

    turn(workspace)
    apply_marks(workspace)

    (event,) = applications(workspace)
    (entry,) = edited(event)
    assert entry["found"] == 2
    assert sorted(entry["uuids"]) == ["uuid-s0-1", "uuid-s1-1"]
    log = read_eval_log(entry["location"])
    histories = [
        len((sample.scores or {})["exact"].history)
        for sample in log.samples or []
        if sample.error is not None
    ]
    assert histories == [1, 1]


def test_a_log_written_before_another_is_refused_is_still_journaled(
    tmp_path: Path,
) -> None:
    """Inspect refuses a log whole, but the run may already have written one before it; the run fails, and the log it wrote is recorded."""
    written, refused = (
        SynthTask("a_written", samples=2),
        SynthTask("b_refused", samples=2),
    )
    workspace, _ = prepared(tmp_path, [written, refused])
    # a log that names no scorer has nowhere to record an unscored sample's
    # exclusion, and Inspect refuses it
    write_log(
        workspace.logs,
        refused,
        completed=1,
        scorers=[],
        samples=[errored("r0"), SynthSample("c1", score=1.0)],
    )
    write_log(
        workspace.logs,
        written,
        completed=1,
        samples=[errored("s0"), SynthSample("c0", score=1.0)],
    )
    turn(workspace)
    ruling(workspace, "exclude", effect="2 samples excluded from scoring")
    turn(workspace)
    # targets are ordered by task, so the refused log's comes second
    (run,) = read_runs(workspace.marks_runs).values()
    assert [target.task for target in run.targets] == [
        written.identifier,
        refused.identifier,
    ], "the premise: the refused log comes second"

    status = run_mark(workspace, run.run)

    assert status == 1
    ended = read_runs(workspace.marks_runs)[run.run]
    assert ended.detail is not None and "names no scorer" in ended.detail
    (event,) = applications(workspace)
    (entry,) = edited(event)
    assert entry["task"] == written.identifier and entry["uuids"] == ["uuid-s0-1"]


def test_a_zero_of_integer_ids_fails_before_any_side_worker_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inspect zeroes only string ids, so running the side run for an integer id would spend its setup and scorer for nothing."""
    task = SynthTask("probe", samples=4)
    workspace, _ = prepared(tmp_path, [task])
    write_log(
        workspace.logs,
        task,
        completed=2,
        samples=[
            *(replace(errored(str(n)), id=n) for n in range(2)),
            *(SynthSample(n, score=1.0) for n in range(2, 4)),
        ],
    )
    turn(workspace)
    ruling(workspace, "zero", effect="2 samples scored zero")
    turn(workspace)
    (run,) = read_runs(workspace.marks_runs).values()

    def no_worker(self: Fleet, request: object) -> None:
        raise AssertionError("a side worker was started")

    monkeypatch.setattr(Fleet, "spawn", no_worker)
    # the runner sets the capture guard in this process's environment
    monkeypatch.setenv(INSPECT_EVAL_SET_CAPTURE, "")

    status = run_mark(workspace, run.run)

    assert status == 1
    ended = read_runs(workspace.marks_runs)[run.run]
    assert ended.detail is not None
    assert "cannot zero samples with integer ids" in ended.detail
    assert f"{task.identifier} 0" in ended.detail and "Exclude" in ended.detail
    assert applications(workspace) == []


@pytest.mark.parametrize("pending", [False, True], ids=["all-found", "one-pending"])
def test_a_zero_written_before_a_crash_is_booked_before_the_side_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pending: bool
) -> None:
    """A zero the previous Steward wrote into integer-id samples, its journal line lost, is recovered: booked without a side run or a second edit, even when the side run for the samples still to edit fails."""
    task = SynthTask("probe", samples=5)
    workspace, _ = prepared(tmp_path, [task])
    location = write_log(
        workspace.logs,
        task,
        completed=2,
        samples=[
            *(replace(errored(str(n)), id=n, score=0.0) for n in range(2)),
            *([errored("s2")] if pending else [SynthSample("c2", score=1.0)]),
            *(SynthSample(f"c{n}", score=1.0) for n in range(3, 5)),
        ],
    )
    turn(workspace)
    ruling(workspace, "zero", effect="samples scored zero")
    turn(workspace)
    (run,) = read_runs(workspace.marks_runs).values()
    # the crash: the previous Steward's zero landed in the log, and the
    # journal line did not
    anomaly, decided = _decision(
        read_anomalies(read_journal(workspace.journal).events),
        run.class_key,
        run.ruling_ts,
    )
    log = read_eval_log(str(location))
    for sample_id in range(2):
        edit_score(
            log,
            sample_id,
            "exact",
            ScoreEdit(
                value=0.0,
                reason="zeroed",
                provenance=provenance(anomaly, decided, Disposition.ZERO),
            ),
        )
    write_eval_log(log, str(location))
    side_runs: list[list[str]] = []

    def stood_in(workspace: Workspace, directory: Path, targets: list[Target]) -> None:
        side_runs.append([target.sample_id for target in targets])
        raise RuntimeError("the side run failed")

    monkeypatch.setattr("inspect_steward._marks.run._side_run", stood_in)
    # the runner sets the capture guard in this process's environment
    monkeypatch.setenv(INSPECT_EVAL_SET_CAPTURE, "")

    status = run_mark(workspace, run.run)

    assert side_runs == ([["s2"]] if pending else [])
    assert status == (1 if pending else 0)
    (event,) = applications(workspace)
    (entry,) = edited(event)
    assert entry["found"] == 2
    assert sorted(entry["uuids"]) == ["uuid-0-1", "uuid-1-1"]
    histories = {
        sample.id: len((sample.scores or {})["exact"].history)
        for sample in read_eval_log(str(location)).samples or []
        if isinstance(sample.id, int)
    }
    assert histories == {0: 2, 1: 2}


def test_a_scan_finding_is_written_into_the_sample_its_row_names(
    tmp_path: Path,
) -> None:
    """A scan instance is addressed by the row's uuid, and the log is opened at the task's current attempt."""
    workspace = scanning(tmp_path, land=False)
    samples = [
        SynthSample("s1", score=1.0),
        SynthSample("s2", score=1.0),
        SynthSample("s3", score=0.0),
        SynthSample("s4", score=0.0),
    ]
    log = write_log(
        workspace.logs, TASK, samples=samples, scores={"exact": {"accuracy": 0.5}}
    )
    record(
        workspace,
        str(log),
        uuid=samples[0].uuid,
        sample_id="s1",
        value=True,
        label="reward_hacking",
    )
    record(
        workspace,
        str(log),
        uuid=samples[3].uuid,
        sample_id="s4",
        value=False,
        label=None,
    )
    sync_scan(log_dir=str(workspace.logs), scan_id=SCAN_ID)
    turn(workspace)
    rule(workspace, "exclude", effect="1 sample is out of the scores")

    turn(workspace)
    apply_marks(workspace)
    settled = turn(workspace)

    after = read_eval_log(str(log))
    scores = {
        str(sample.id): (sample.scores or {})["exact"] for sample in after.samples or []
    }
    assert math.isnan(scores["s1"].as_float()) and scores["s1"].reason == "excluded"
    assert scores["s1"].history[0].value == 1.0
    assert all(scores[other].history == [] for other in ("s2", "s3", "s4"))
    # the headline moved by itself: one of three remaining is correct
    assert after.results is not None
    assert after.results.scores[0].metrics["accuracy"].value == pytest.approx(1 / 3)
    assert settled.dispositions.owed == {}
    assert (
        settled.dispositions.marked(
            "excluded", [row.identifier for row in settled.progress.counted]
        )
        == 1
    )


@pytest.mark.parametrize("lost", ["unreadable", "removed"])
def test_a_ruled_scan_finding_is_written_whatever_becomes_of_its_scan_row(
    lost: str, tmp_path: Path
) -> None:
    """An `exclude` of a flagged sample is a decision about the sample, and the sample stays in its task's log whatever happens to the scan results afterwards. So the mark is written, counted and reported when the scan results stop reading, or are moved away, before the tend that writes it."""
    workspace = scanning(tmp_path, land=False)
    samples = [SynthSample(f"s{n}", score=1.0) for n in range(1, 5)]
    log = write_log(
        workspace.logs, TASK, samples=samples, scores={"exact": {"accuracy": 1.0}}
    )
    record(
        workspace,
        str(log),
        uuid=samples[0].uuid,
        sample_id="s1",
        value=True,
        label="reward_hacking",
    )
    sync_scan(log_dir=str(workspace.logs), scan_id=SCAN_ID)
    turn(workspace)
    rule(workspace, "exclude", effect="1 sample is out of the scores")
    if lost == "unreadable":
        corrupt(workspace)
    else:
        parquet(workspace).unlink()

    turn(workspace)
    apply_marks(workspace)
    settled = turn(workspace)

    scores = {
        str(sample.id): (sample.scores or {})["exact"]
        for sample in read_eval_log(str(log)).samples or []
    }
    assert scores["s1"].reason == "excluded"
    assert list(settled.dispositions.marks.values()) == [MarkCounts(written=1)]
    assert settled.dispositions.owed == {}
    assert settled.dispositions.marked("excluded", [TASK.identifier]) == 1
    assert [
        (caveat.members, caveat.written)
        for caveat in settled.caveats
        if caveat.decision == "exclude"
    ] == [(("s1:1",), True)]


# --- the executor, driven directly -----------------------------------------


def excluded(*instances: Instance) -> Anomalies:
    return Anomalies(
        settled=(
            over(
                *instances,
                state=AnomalyState.ACCEPTED,
                disposition=Disposition.EXCLUDE,
            ),
        )
    )


def landed(location: str = "logs/a.eval") -> ObservedTasks:
    return ObservedTasks(
        tasks=[
            TaskObservation(
                identifier=IDENT,
                state=TaskState.COMPLETE,
                task=manifest_row(),
                current=attempt(location),
            )
        ]
    )


def test_a_task_with_a_live_worker_defers_the_run(tmp_path: Path) -> None:
    workspace = workspace_at(tmp_path)
    sample = inst("s1")

    apply(
        workspace,
        census(sample),
        anomalies=excluded(sample),
        running=(IDENT,),
        observed=landed(),
    )

    assert read_runs(workspace.marks_runs) == {}


def test_a_log_still_being_written_defers_the_run(tmp_path: Path) -> None:
    """A dynamic task is never among the running manifest tasks, so its log's status is what says a worker is still writing it. A runner started now would finish without writing and count as a spent attempt."""
    workspace = workspace_at(tmp_path)
    sample = inst("s1")
    writing = ObservedTasks(
        tasks=[
            # as the directory read reports a dynamic task whose creator's log
            # is a manifest task's: no manifest row, and matched to the run
            TaskObservation(
                identifier=IDENT,
                state=TaskState.DYNAMIC,
                task=None,
                current=replace(attempt(), status="started"),
                creator_logs=(
                    replace(attempt("logs/creator.eval"), identifier="creator"),
                ),
                run_match=RunMatch.MATCHED,
            )
        ]
    )

    apply(
        workspace,
        census(sample),
        anomalies=excluded(sample),
        running=(),
        observed=writing,
    )

    assert read_runs(workspace.marks_runs) == {}
    assert "its log is still being written" in workspace.log.read_text(encoding="utf-8")


def test_a_task_just_spawned_for_defers_the_run(tmp_path: Path) -> None:
    workspace = workspace_at(tmp_path)
    sample = inst("s1")

    apply(
        workspace,
        census(sample),
        anomalies=excluded(sample),
        running=(),
        spawned={IDENT},
        observed=landed(),
    )

    assert read_runs(workspace.marks_runs) == {}


def test_a_landed_task_gets_a_run_addressed_to_its_current_log(
    tmp_path: Path,
) -> None:
    workspace = workspace_at(tmp_path)
    sample = inst("s1")

    apply(
        workspace,
        census(sample),
        anomalies=excluded(sample),
        running=(),
        observed=landed(),
    )

    (run,) = read_runs(workspace.marks_runs).values()
    assert run.targets == (
        Target(
            task=IDENT,
            location="logs/a.eval",
            eval_id="e1",
            sample_id="s1",
            epoch=1,
            uuid="u-s1",
        ),
    )


def test_an_instance_no_longer_in_the_results_is_not_a_target(
    tmp_path: Path,
) -> None:
    # the census still carries an instance from a superseded attempt; a runner
    # sent after it would fail to find it every turn until the budget ran out
    workspace = workspace_at(tmp_path)
    sample = inst("s1")

    apply(
        workspace,
        census(sample),
        anomalies=excluded(sample),
        running=(),
        observed=landed("logs/b.eval"),
    )

    assert read_runs(workspace.marks_runs) == {}


# --- the record ------------------------------------------------------------


def test_the_record_folds_and_the_process_table_says_which_are_live(
    tmp_path: Path,
) -> None:
    record = tmp_path / "runs.jsonl"
    target = Target(
        task="t", location="logs/a.eval", eval_id="e", sample_id="1", epoch=2, uuid="u"
    )
    for run, pid in (("a-1", 11), ("a-2", None), ("b-1", 12)):
        record_intent(
            record,
            run=run,
            class_key="a" if run.startswith("a") else "b",
            ruling_ts="T0",
            disposition=Disposition.ZERO,
            targets=[target],
            argv=["python", "-m", "inspect_steward", "_mark", "--run", run],
        )
        if pid is not None:
            record_launched(record, run=run, pid=pid)
    record_exited(record, run="b-1", status=1, detail="the claim never freed")

    runs = resolve_runs(record, scan=lambda: {11: "a-1", 12: "b-1", 13: "a-2"})

    # a pid carrying the id is live; a run whose spawn never returned is not,
    # whatever else carries its id; an exited run is finished however the
    # table reads
    assert runs.live == {"a-1"}
    assert runs.running("a", "T0") is not None
    assert [run.run for run in runs.finished("a", "T0")] == ["a-2"]
    assert runs.running("b", "T0") is None
    (failed,) = runs.finished("b", "T0")
    assert failed.exited and failed.status == 1 and failed.detail
    # and the target round-trips whole
    assert runs.by_run["a-1"].targets == (target,)
    assert runs.by_run["a-1"].argv[-1] == "a-1"


def test_a_line_this_version_cannot_read_costs_its_run_and_nothing_else(
    tmp_path: Path,
) -> None:
    record = tmp_path / "runs.jsonl"
    record.write_text(
        '{"ts": "2026-08-30T10:00:00Z", "type": "intent", "run": "x-1", '
        '"class": "a", "for": "T0", "disposition": "sideways", "targets": []}\n'
        '{"ts": "2026-08-30T10:00:01Z", "type": "launched", "run": "y-1", "pid": 3}\n',
        encoding="utf-8",
    )

    assert read_runs(record) == {}


def test_the_layout_keeps_a_run_out_of_the_workers_directory(tmp_path: Path) -> None:
    workspace = Workspace.at(tmp_path)

    assert workspace.marks == workspace.state / "marks"
    assert workspace.marks_workers == workspace.marks / "workers"
    assert workspace.marks_inflight == workspace.marks / "inflight.jsonl"
    assert workspace.marks_runs == workspace.marks / "runs.jsonl"
    assert workspace.marks_run("abc-1") == workspace.marks / "abc-1"
    assert not workspace.marks_workers.is_relative_to(workspace.workers)


def test_the_applied_fold_reads_what_a_run_wrote() -> None:
    fold = read_applied(
        [
            JournalEvent.model_validate(
                {
                    "ts": "2026-08-30T11:00:00Z",
                    "type": ACTION,
                    "action": RULING_APPLIED,
                    "class": CLASS,
                    "for": "T0",
                    "run": "abc-1",
                    "edited": [
                        {
                            "task": "t",
                            "location": "l",
                            "eval_id": "e",
                            "uuids": ["u1", "u2"],
                            "scores": ["exact"],
                        }
                    ],
                }
            )
        ]
    )

    assert fold.edited_uuids(CLASS, "T0") == {"u1", "u2"}
    assert fold.runs(CLASS, "T0") == {"abc-1"}
    assert fold.witness(CLASS, "T0", "t") == "2026-08-30T11:00:00Z"
    assert fold.edited_uuids(CLASS, "T1") == frozenset()


# --- the side run's logs -------------------------------------------------


def _side_target(sample_id: str, task: str = TASK.identifier) -> Target:
    return Target(
        task=task,
        location="",
        eval_id="e",
        sample_id=sample_id,
        epoch=1,
        uuid=f"uuid-{sample_id}-1",
    )


SIDE_IDS = ["user:cybergym/arvo_1", "user:cybergym/arvo_2"]
"""Ids with a colon, the shape the side run once dropped on the way to its worker."""


def _side(
    tmp_path: Path,
    task: SynthTask,
    *,
    landed: bool,
    wrote: str | None = None,
    status: Literal["success", "cancelled", "error"] = "success",
    error: str | None = None,
) -> _Side:
    """One task's share of a side run: its own log directory, holding a log with `status` and `error` when `landed`, and a worker whose output holds `wrote`."""
    log_dir = tmp_path / "logs" / task.name
    log_dir.mkdir(parents=True)
    if landed:
        write_log(
            log_dir,
            task,
            status=status,
            error=error,
            samples=[SynthSample(id, score=0.0) for id in SIDE_IDS],
        )
    output = tmp_path / "workers" / f"{task.name}.log"
    output.parent.mkdir(exist_ok=True)
    if wrote is not None:
        output.write_text(wrote)
    return _Side(
        row=synth_manifest([task]).tasks[0],
        targets=[_side_target(id, task.identifier) for id in SIDE_IDS],
        log_dir=str(log_dir),
        worker=task.name,
        output=output,
    )


def test_each_tasks_empty_attempt_is_read_from_its_own_directory(
    tmp_path: Path,
) -> None:
    other = SynthTask("other", samples=4)
    sides = {
        TASK.identifier: _side(tmp_path, TASK, landed=True),
        other.identifier: _side(tmp_path, other, landed=True),
    }

    empty, locations = _collect_empty_attempts(sides)

    assert {identifier: log.eval.task for identifier, log in empty.items()} == {
        TASK.identifier: TASK.name,
        other.identifier: other.name,
    }
    assert all(log.samples for log in empty.values())
    assert len(locations) == 2


@pytest.mark.parametrize(
    ("wrote", "expected"),
    [
        pytest.param(
            "No matches in dataset for sample_id filter ''",
            ["worker other wrote:", "No matches in dataset for sample_id filter ''"],
            id="worker-output",
        ),
        pytest.param(None, ["see the side worker logs in"], id="no-output"),
    ],
)
def test_a_task_whose_worker_landed_no_log_fails_with_the_workers_words(
    tmp_path: Path, wrote: str | None, expected: list[str]
) -> None:
    """Retrying will land it the same way, so it fails rather than defers — carrying the worker's own output, the only place a worker that wrote no log said why. Judged per task, so a task beside one that landed is still missing."""
    other = SynthTask("other", samples=4)
    sides = {
        TASK.identifier: _side(tmp_path, TASK, landed=True),
        other.identifier: _side(tmp_path, other, landed=False, wrote=wrote),
    }

    with pytest.raises(RuntimeError) as raised:
        _collect_empty_attempts(sides)

    assert f"landed no log for {other.identifier}" in str(raised.value)
    assert TASK.identifier not in str(raised.value)
    for fragment in expected:
        assert fragment in str(raised.value)


@pytest.mark.parametrize(
    ("status", "error", "wrote", "expected"),
    [
        pytest.param(
            "error",
            "RuntimeError('the sandbox would not start')",
            None,
            "the sandbox would not start",
            id="log-error",
        ),
        pytest.param(
            "cancelled",
            None,
            "the worker was interrupted",
            "the worker was interrupted",
            id="worker-output",
        ),
    ],
)
def test_a_task_whose_worker_landed_an_unsuccessful_log_fails_with_its_cause(
    tmp_path: Path,
    status: Literal["cancelled", "error"],
    error: str | None,
    wrote: str | None,
    expected: str,
) -> None:
    """Inspect would refuse the log by its status alone; the cause is what the operator needs to repair the run."""
    other = SynthTask("other", samples=4)
    sides = {
        TASK.identifier: _side(tmp_path, TASK, landed=True),
        other.identifier: _side(
            tmp_path, other, landed=True, status=status, error=error, wrote=wrote
        ),
    }

    with pytest.raises(RuntimeError) as raised:
        _collect_empty_attempts(sides)

    assert f"log for {other.identifier} has status '{status}'" in str(raised.value)
    assert expected in str(raised.value)
    assert TASK.identifier not in str(raised.value)


@pytest.mark.parametrize(
    ("name", "registry_name"),
    [
        pytest.param("pkg/probe", "pkg/probe", id="registered"),
        pytest.param("renamed", "pkg/probe", id="registered-with-explicit-name"),
        pytest.param("task", None, id="ad-hoc"),
    ],
)
def test_side_run_selectors_carry_the_task_name_the_runtime_resolves_against(
    name: str, registry_name: str | None
) -> None:
    """The effective name, whatever the registry calls the task: a colon in the id is read upstream as a task prefix unless the task's own name precedes it."""
    row = (
        synth_manifest([TASK])
        .tasks[0]
        .model_copy(update={"name": name, "registry_name": registry_name})
    )

    assert _selectors(row, [3, "user:cybergym/arvo_1"]) == [
        f"{name}:3",
        f"{name}:user:cybergym/arvo_1",
    ]
