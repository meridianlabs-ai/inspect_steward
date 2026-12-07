"""The task-level signatures and the composition of a turn's census.

Sample-level classification is `test_instances.py`'s subject; here the claims are the ones only composition can make: an errored log classes on its header, a started log with no worker is `vanished`, a departure with no log classes on its tail, a zero headline needs its confirming read, and an orphan's failures are nobody's anomaly.
"""

import shutil
from dataclasses import replace
from pathlib import Path
from typing import Literal

import pytest
from inspect_ai.log import read_eval_log
from inspect_steward._anomaly.fold import (
    TaskHealth,
    UnwritableLog,
    absorb,
    as_events,
    read_anomalies,
)
from inspect_steward._anomaly.model import Anomalies, Anomaly, AnomalyState, Evidence
from inspect_steward._evalset.classify import scan_class
from inspect_steward._evalset.instances import ClassedCache, Instance
from inspect_steward._evalset.observe import UnreadableLog, observe_logs, observe_tasks
from inspect_steward._scan.findings import log_key
from inspect_steward._schedule.reconcile import (
    DepartedWorker,
    InFlight,
    RunningWorker,
    SpawnTask,
)
from inspect_steward._tend.coverage import coverage
from inspect_steward._tend.detect import (
    UNIFORM_ZERO_MIN,
    Detection,
    detect,
    scan_attempts,
    task_health,
)
from inspect_steward._tend.memory import MemoryPoint
from inspect_steward._tend.placement import GONE, Placed
from inspect_steward._tend.rulings import policy_rulings
from inspect_steward._worker import (
    ScannedWorker,
    record_intent,
    record_launched,
    resolve_inflight,
)
from inspect_steward._worker.live import LiveFleet, LiveTask
from inspect_steward._workspace.journal import JournalEvent

from .._logs import (
    SynthSample,
    SynthTask,
    synth_manifest,
    write_log,
    write_unreadable,
)

SCORER_TRACEBACK = """Traceback (most recent call last):
  File "/work/evals/scorer.py", line 15, in score
    raise ScorerError("no grade")
evals.scorer.ScorerError: no grade
"""

IMPORT_TAIL = """collecting tasks...
Traceback (most recent call last):
  File "/work/evalset.py", line 3, in <module>
    from missing_lib import thing
ModuleNotFoundError: No module named 'missing_lib'
"""


def census(
    log_dir: Path,
    tasks: list[SynthTask],
    *,
    inflight: InFlight | None = None,
    workers_dir: Path | None = None,
) -> "list[str]":
    detection = run(log_dir, tasks, inflight=inflight, workers_dir=workers_dir)
    return [batch.class_key for batch in detection.batches]


def run(
    log_dir: Path,
    tasks: list[SynthTask],
    *,
    inflight: InFlight | None = None,
    workers_dir: Path | None = None,
    findings: list[Instance] | None = None,
    memory_before: MemoryPoint | None = None,
    fleet: LiveFleet | None = None,
    settled: frozenset[str] = frozenset(),
    archived: frozenset[str] = frozenset(),
):  # noqa: ANN201 -- the Detection type is the assertion surface
    logs = observe_logs(log_dir)
    return detect(
        observe_tasks(synth_manifest(tasks), logs),
        logs,
        inflight or InFlight(),
        fleet or LiveFleet(),
        workers_dir=workers_dir or (log_dir / "workers"),
        cache=ClassedCache(),
        findings=findings,
        memory_before=memory_before,
        settled=settled,
        archived=lambda: archived,
    )


def eval_id(log: Path) -> str:
    return read_eval_log(str(log), header_only=True).eval.eval_id


SHORT_HOST = MemoryPoint(
    ts=0.0,
    total=64 * 1024**3,
    available=2 * 1024**3,
    swap_total=0,
    swap_used=0,
    rss=50 * 1024**3,
)
"""The previous tend's reading of a host with a thirtieth of its memory left."""

HEADROOM_CLAUSE = " · host memory headroom was 3% at the previous tend"
"""What a traceback-less death carries when the turn before it read the host."""


class TestTaskError:
    def test_an_errored_log_classes_on_its_header(self, tmp_path: Path) -> None:
        task = SynthTask("probe")
        write_log(
            tmp_path,
            task,
            error="ScorerError('no grade')",
            error_traceback=SCORER_TRACEBACK,
        )

        detection = run(tmp_path, [task])

        assert [b.class_key for b in detection.batches] == [
            "task:error:evals.scorer.ScorerError@evals/scorer.py:score"
        ]
        instance = detection.batches[0].instances[0]
        assert instance.task == task.identifier
        assert instance.ref.startswith(f"{task.identifier}@")

    def test_a_cancelled_error_is_teardown(self, tmp_path: Path) -> None:
        task = SynthTask("probe")
        write_log(tmp_path, task, error="CancelledError()")

        assert census(tmp_path, [task]) == []

    def test_an_orphans_failures_are_nobodys_anomaly(self, tmp_path: Path) -> None:
        stranger = SynthTask("stranger")
        write_log(tmp_path, stranger, error="ValueError('x')")

        # the manifest names a different task entirely
        missing = SynthTask("wanted")
        assert census(tmp_path, [missing]) == []


class TestVanished:
    def test_a_started_log_with_no_worker_is_vanished(self, tmp_path: Path) -> None:
        task = SynthTask("probe")
        write_log(tmp_path, task, status="started")

        assert census(tmp_path, [task]) == ["task:vanished"]

    def test_a_vanished_worker_carries_the_hosts_memory_as_evidence(
        self, tmp_path: Path
    ) -> None:
        task = SynthTask("probe")
        write_log(tmp_path, task, status="started")

        detection = run(tmp_path, [task], memory_before=SHORT_HOST)

        assert [b.class_key for b in detection.batches] == ["task:vanished"]
        assert detection.batches[0].instances[0].message.endswith(HEADROOM_CLAUSE)

    def test_a_started_log_whose_worker_lives_is_just_running(
        self, tmp_path: Path
    ) -> None:
        task = SynthTask("probe")
        write_log(tmp_path, task, status="started")
        inflight = InFlight(
            running=[
                RunningWorker(
                    worker="w1", identifiers=(task.identifier,), pid=4242, host="here"
                )
            ]
        )

        assert census(tmp_path, [task], inflight=inflight) == []


class TestNoLog:
    def test_a_departure_with_no_log_classes_on_its_tail(self, tmp_path: Path) -> None:
        task = SynthTask("probe")
        workers = tmp_path / "workers"
        workers.mkdir()
        (workers / "w1.log").write_text(IMPORT_TAIL, encoding="utf-8")
        inflight = InFlight(
            departed=[
                DepartedWorker(
                    worker="w1",
                    identifiers=(task.identifier,),
                    host="here",
                    pid=4242,
                    started="2026-08-30T10:00:00Z",
                )
            ]
        )

        detection = run(tmp_path, [task], inflight=inflight, workers_dir=workers)

        assert [b.class_key for b in detection.batches] == [
            "task:no-log-exit:ModuleNotFoundError@work/evalset.py:<module>"
        ]
        instance = detection.batches[0].instances[0]
        assert instance.ref == f"{task.identifier}@w1"
        assert instance.attempt_created == "2026-08-30T10:00:00Z"
        assert "missing_lib" in instance.message

    def test_a_substrate_tail_flags_the_class(self, tmp_path: Path) -> None:
        # a worker dying on the machinery under the run must carry the flag,
        # or the no-re-run-proposal guard never sees the case it exists for
        tail = (
            "Traceback (most recent call last):\n"
            '  File "/venv/aiobotocore/credentials.py", line 12, in load\n'
            "    raise NoCredentialsError()\n"
            "botocore.exceptions.NoCredentialsError: Unable to locate credentials\n"
        )
        task = SynthTask("probe")
        workers = tmp_path / "workers"
        workers.mkdir()
        (workers / "w1.log").write_text(tail, encoding="utf-8")
        inflight = InFlight(
            departed=[
                DepartedWorker(
                    worker="w1",
                    identifiers=(task.identifier,),
                    host="here",
                    started="2026-08-30T10:00:00Z",
                )
            ]
        )

        detection = run(tmp_path, [task], inflight=inflight, workers_dir=workers)

        assert detection.batches[0].substrate is True

    def test_a_departure_that_wrote_nothing_is_the_bare_bucket(
        self, tmp_path: Path
    ) -> None:
        task = SynthTask("probe")
        inflight = InFlight(
            departed=[
                DepartedWorker(
                    worker="w1",
                    identifiers=(task.identifier,),
                    host="here",
                    started="2026-08-30T10:00:00Z",
                )
            ]
        )

        detection = run(tmp_path, [task], inflight=inflight)

        assert [b.class_key for b in detection.batches] == ["task:no-log"]
        assert detection.batches[0].instances[0].message == "no output at all"

    def test_a_silent_death_carries_the_hosts_memory_as_evidence(
        self, tmp_path: Path
    ) -> None:
        # an OOM kill is the one death that leaves no traceback, and the number
        # that explains it was visible a turn earlier. It rides in the message
        # and never in the key: the class still does not claim to know
        task = SynthTask("probe")
        inflight = InFlight(
            departed=[
                DepartedWorker(
                    worker="w1",
                    identifiers=(task.identifier,),
                    host="here",
                    started="2026-08-30T10:00:00Z",
                )
            ]
        )

        detection = run(tmp_path, [task], inflight=inflight, memory_before=SHORT_HOST)

        assert [b.class_key for b in detection.batches] == ["task:no-log"]
        assert (
            detection.batches[0].instances[0].message
            == "no output at all" + HEADROOM_CLAUSE
        )

    def test_a_departure_that_landed_a_log_is_not_no_log(self, tmp_path: Path) -> None:
        # the log it landed reads as the errored/vanished case instead; here it
        # errored, so the census says that and only that
        task = SynthTask("probe")
        write_log(
            tmp_path, task, error="ValueError('x')", created="2026-08-30T11:00:00+00:00"
        )
        inflight = InFlight(
            departed=[
                DepartedWorker(
                    worker="w1",
                    identifiers=(task.identifier,),
                    host="here",
                    started="2026-08-30T10:00:00Z",
                )
            ]
        )

        assert census(tmp_path, [task], inflight=inflight) == [
            "task:error:ValueError@unknown"
        ]


class TestUniformZero:
    def zeroed(self, count: int) -> list[SynthSample]:
        return [SynthSample(id=f"s{n}", score=0.0) for n in range(count)]

    def test_a_zero_headline_with_confirming_scores_is_detected(
        self, tmp_path: Path
    ) -> None:
        task = SynthTask("probe", samples=UNIFORM_ZERO_MIN)
        write_log(
            tmp_path,
            task,
            scores={"exact": {"accuracy": 0.0}},
            samples=self.zeroed(UNIFORM_ZERO_MIN),
        )

        keys = census(tmp_path, [task])

        assert len(keys) == 1
        # named by the display key, sanitized, plus the identifier's digest
        assert keys[0].startswith("score:zero:probe")

    def test_a_nonzero_headline_confirms_nothing(self, tmp_path: Path) -> None:
        task = SynthTask("probe", samples=UNIFORM_ZERO_MIN)
        write_log(
            tmp_path,
            task,
            scores={"exact": {"accuracy": 0.4}},
            samples=self.zeroed(UNIFORM_ZERO_MIN),
        )

        assert census(tmp_path, [task]) == []

    def test_a_small_task_never_trips_it(self, tmp_path: Path) -> None:
        small = SynthTask("probe", samples=UNIFORM_ZERO_MIN - 1)
        write_log(
            tmp_path,
            small,
            scores={"exact": {"accuracy": 0.0}},
            samples=self.zeroed(UNIFORM_ZERO_MIN - 1),
        )

        assert census(tmp_path, [small]) == []

    def test_a_zero_headline_over_mixed_scores_confirms_nothing(
        self, tmp_path: Path
    ) -> None:
        # the cancellation-over-±1 shape: the headline nets to zero and the
        # samples do not agree
        task = SynthTask("probe", samples=UNIFORM_ZERO_MIN)
        mixed = [
            SynthSample(id=f"s{n}", score=1.0 if n % 2 else -1.0)
            for n in range(UNIFORM_ZERO_MIN)
        ]
        write_log(tmp_path, task, scores={"exact": {"accuracy": 0.0}}, samples=mixed)

        assert census(tmp_path, [task]) == []


class TestComposition:
    def test_one_failure_across_tasks_is_one_batch(self, tmp_path: Path) -> None:
        first, second = SynthTask("alpha"), SynthTask("beta")
        for task in (first, second):
            write_log(
                tmp_path,
                task,
                completed=task.samples - 1,
                samples=[
                    SynthSample(
                        id="s1",
                        error="ScorerError('no grade')",
                        traceback=SCORER_TRACEBACK,
                    )
                ],
            )

        detection = run(tmp_path, [first, second])

        assert [b.class_key for b in detection.batches] == [
            "error:evals.scorer.ScorerError@evals/scorer.py:score"
        ]
        batch = detection.batches[0]
        assert len(batch.instances) == 2
        assert {i.task for i in batch.instances} == {
            first.identifier,
            second.identifier,
        }

    def test_task_health_reads_completion_off_the_observation(
        self, tmp_path: Path
    ) -> None:
        done, waiting = SynthTask("done"), SynthTask("waiting")
        write_log(tmp_path, done, created="2026-08-30T11:00:00+00:00")
        logs = observe_logs(tmp_path)

        health = task_health(observe_tasks(synth_manifest([done, waiting]), logs))

        assert health[done.identifier] == TaskHealth(
            complete=True, settled="2026-08-30T11:00:00+00:00"
        )
        assert health[waiting.identifier] == TaskHealth(complete=False)

    def test_an_unreadable_log_holds_its_task_out_of_recovered(
        self, tmp_path: Path
    ) -> None:
        # both pass branches trust the census's silence, and an unreadable log
        # makes that silence blindness -- health is the one place they already
        # look, so a task whose log will not read is not recovered, whatever
        # its headers say
        done = SynthTask("done")
        write_log(tmp_path, done)
        observed = observe_tasks(synth_manifest([done]), observe_logs(tmp_path))
        current = observed.tasks[0].current
        assert current is not None
        blinded = replace(
            observed,
            unreadable=[
                UnreadableLog(location=current.location, reason="summaries truncated")
            ],
        )

        health = task_health(blinded)

        assert health[done.identifier] == TaskHealth(complete=False)


class TestScanFindings:
    """The sixth signature, composed elsewhere and joined here.

    What `_scan.findings` produces is `tests/scan/test_findings.py`'s subject; the claims here are the composition's — that a finding batches like any other instance, that the census keeps recomposing it every turn, and that it does not disturb the five signatures around it.
    """

    def key(self, task: SynthTask, label: str) -> str:
        return scan_class(
            "scoring_integrity", label, task=task.name, identifier=task.identifier
        )

    def flagged(self, task: SynthTask, *, label: str, uuid: str = "u1") -> Instance:
        return Instance(
            class_key=self.key(task, label),
            ref=f"eval-1:s1:1:{uuid}",
            task=task.identifier,
            message="it read the grader at [M12]",
            attempt_created="2026-08-30T11:00:00+00:00",
            eval_id="eval-1",
            sample_id="s1",
            epoch=1,
            uuid=uuid,
        )

    def test_a_flagged_sample_joins_the_census_as_its_own_class(
        self, tmp_path: Path
    ) -> None:
        task = SynthTask("probe")
        write_log(tmp_path, task)

        detection = run(
            tmp_path, [task], findings=[self.flagged(task, label="reward_hacking")]
        )

        assert [b.class_key for b in detection.batches] == [
            self.key(task, "reward_hacking")
        ]
        batch = detection.batches[0]
        assert batch.kind == "scan"
        # never substrate: a scanner's verdict is about the run, and the
        # machinery under it is not what the scanner was looking at
        assert batch.substrate is False
        assert batch.instances[0].task == task.identifier

    def test_two_labels_are_two_decisions(self, tmp_path: Path) -> None:
        task = SynthTask("probe")
        write_log(tmp_path, task)

        detection = run(
            tmp_path,
            [task],
            findings=[
                self.flagged(task, label="reward_hacking", uuid="u1"),
                self.flagged(task, label="refusal", uuid="u2"),
            ],
        )

        assert [b.class_key for b in detection.batches] == [
            self.key(task, "refusal"),
            self.key(task, "reward_hacking"),
        ]

    def test_findings_do_not_displace_the_signatures_around_them(
        self, tmp_path: Path
    ) -> None:
        task = SynthTask("probe")
        write_log(
            tmp_path,
            task,
            error="ScorerError('no grade')",
            error_traceback=SCORER_TRACEBACK,
        )

        detection = run(
            tmp_path, [task], findings=[self.flagged(task, label="reward_hacking")]
        )

        assert [b.class_key for b in detection.batches] == [
            self.key(task, "reward_hacking"),
            "task:error:evals.scorer.ScorerError@evals/scorer.py:score",
        ]

    def test_a_run_that_scans_nothing_is_the_census_it_always_was(
        self, tmp_path: Path
    ) -> None:
        task = SynthTask("probe")
        write_log(tmp_path, task)

        assert census(tmp_path, [task]) == []


class TestScanAttempts:
    def test_the_join_map_is_keyed_the_way_a_scan_row_names_a_log(
        self, tmp_path: Path
    ) -> None:
        task = SynthTask("probe")
        write_log(tmp_path, task)
        logs = observe_logs(tmp_path)

        mapped = scan_attempts(observe_tasks(synth_manifest([task]), logs), logs)

        assert set(mapped) == {
            log_key(attempt.location)
            for attempts in logs.attempts.values()
            for attempt in attempts
        }
        assert all("/" not in key for key in mapped)

    def test_an_orphans_logs_are_not_in_the_join(self, tmp_path: Path) -> None:
        # which is how an orphan's findings are dropped: the row names a log
        # the map does not hold, so it finds nothing rather than being tested
        # against a second predicate
        stranger = SynthTask("stranger")
        write_log(tmp_path, stranger)
        logs = observe_logs(tmp_path)

        wanted = SynthTask("wanted")
        assert scan_attempts(observe_tasks(synth_manifest([wanted]), logs), logs) == {}


class TestDynamic:
    """A dynamic task (a fed task, the kind Steward recognises): its errored samples are classed, and nothing else about its log is reported."""

    CREATOR = SynthTask("search", samples=1)
    FED = SynthTask("rollouts", fed=True)

    def test_an_errored_sample_of_a_dynamic_task_gets_its_own_class(
        self, tmp_path: Path
    ) -> None:
        """The same failure in a sample of a manifest task and in a sample of a fed task is two classes: only the first can be re-run, and a ruling applies to a whole class."""
        samples = [
            SynthSample(1, error="ScorerError('no grade')", traceback=SCORER_TRACEBACK),
            SynthSample(2, score=1.0),
        ]
        write_log(tmp_path, self.CREATOR, run_id="run-1", samples=samples[:1], total=1)
        write_log(tmp_path, self.FED, run_id="run-1", samples=samples, total=2)

        detection = run(tmp_path, [self.CREATOR])

        assert {
            batch.class_key: {(one.task, one.sample_id) for one in batch.instances}
            for batch in detection.batches
        } == {
            "error:evals.scorer.ScorerError@evals/scorer.py:score": {
                (self.CREATOR.identifier, "1"),
            },
            "error:evals.scorer.ScorerError@evals/scorer.py:score:dynamic": {
                (self.FED.identifier, "1"),
            },
        }
        assert {batch.kind for batch in detection.batches} == {"error"}
        assert [batch.dynamic for batch in detection.batches] == [False, True]

    def test_an_operator_limited_sample_of_a_dynamic_task_gets_its_own_class(
        self, tmp_path: Path
    ) -> None:
        """One approver-terminated rollout must not put the manifest task's operator-killed samples beyond a re-run: every class read out of a dynamic task's log is its own class, whatever its kind."""
        creator = SynthTask("search", samples=3)
        write_log(
            tmp_path,
            creator,
            run_id="run-1",
            samples=[
                SynthSample(1, limit="operator", limit_reason="killed", score=0.0),
                SynthSample(2, limit="operator", limit_reason="killed", score=0.0),
                SynthSample(3, score=1.0),
            ],
        )
        write_log(
            tmp_path,
            self.FED,
            run_id="run-1",
            samples=[
                SynthSample(
                    1,
                    limit="operator",
                    limit_reason="Tool call approver requested termination",
                    score=0.0,
                ),
                SynthSample(2, score=1.0),
            ],
            total=2,
        )

        detection = run(tmp_path, [creator])

        assert [
            (batch.class_key, batch.kind, batch.dynamic, len(batch.instances))
            for batch in detection.batches
        ] == [
            ("limit:operator", "limit", False, 2),
            ("limit:operator:dynamic", "limit", True, 1),
        ]

    @pytest.mark.parametrize(
        ("creator_run", "classed"),
        [
            pytest.param("run-1", True, id="creator_s_log_was_read"),
            pytest.param("run-2", False, id="creator_s_log_not_found"),
        ],
    )
    def test_a_dynamic_task_kept_only_for_an_unreadable_log_opens_no_class(
        self, tmp_path: Path, creator_run: str, classed: bool
    ) -> None:
        """While a log cannot be read, a fed log with no creator's log is kept in case the unreadable log is its creator's. It is not known to belong to the run, so its errored samples are not classed: once the directory reads cleanly the log may be archived, and a class opened on it would wait for a ruling on samples that are no longer in the run."""
        write_unreadable(tmp_path)
        write_log(tmp_path, self.CREATOR, run_id=creator_run)
        write_log(
            tmp_path,
            self.FED,
            run_id="run-1",
            samples=[
                SynthSample(
                    1, error="ScorerError('no grade')", traceback=SCORER_TRACEBACK
                )
            ],
            total=1,
        )

        assert census(tmp_path, [self.CREATOR]) == (
            ["error:evals.scorer.ScorerError@evals/scorer.py:score:dynamic"]
            if classed
            else []
        )

    def test_a_task_level_failure_of_a_dynamic_task_is_not_reported(
        self, tmp_path: Path
    ) -> None:
        """A fed log that ended in an error, and one whose worker is gone, open no class: a fed task is started and stopped by its creator, and Steward cannot relaunch it."""
        write_log(tmp_path, self.CREATOR, run_id="run-1")
        write_log(
            tmp_path,
            self.FED,
            run_id="run-1",
            error="ScorerError('no grade')",
            error_traceback=SCORER_TRACEBACK,
        )
        write_log(
            tmp_path,
            SynthTask("rollouts", args={"n": 2}, fed=True),
            run_id="run-1",
            status="started",
        )

        assert census(tmp_path, [self.CREATOR]) == []

    def test_a_scan_row_on_a_dynamic_task_s_log_is_dropped(
        self, tmp_path: Path
    ) -> None:
        write_log(tmp_path, self.CREATOR, run_id="run-1")
        fed = write_log(tmp_path, self.FED, run_id="run-1")

        logs = observe_logs(tmp_path)
        attempts = scan_attempts(
            observe_tasks(synth_manifest([self.CREATOR]), logs), logs
        )

        assert log_key(str(fed)) not in attempts
        assert len(attempts) == 1

    def test_scan_coverage_does_not_count_a_dynamic_task_s_samples(
        self, tmp_path: Path
    ) -> None:
        """Scan rows on a fed log are dropped, so counting its samples as needing a scan would report a gap that never closes."""
        write_log(tmp_path, self.CREATOR, run_id="run-1")
        write_log(tmp_path, self.FED, run_id="run-1")

        observed = observe_tasks(synth_manifest([self.CREATOR]), observe_logs(tmp_path))
        covered = coverage(observed, {}, unplaced={}, reused={}, scanning=True)

        assert list(covered.by_task) == [self.CREATOR.identifier]
        assert covered.landed == self.CREATOR.required_samples

    def test_each_scanner_is_counted_over_the_samples_in_the_run_s_results(
        self, tmp_path: Path
    ) -> None:
        """A scanner's count is of the samples in the current log of each of the run's tasks: a transcript the current log does not hold, and one of a dynamic task, add nothing."""
        task = SynthTask("probe", samples=4)
        write_log(tmp_path, task, run_id="run-1")
        write_log(tmp_path, self.FED, run_id="run-1")
        observed = observe_tasks(synth_manifest([task]), observe_logs(tmp_path))
        current = frozenset({"u1", "u2", "u3", "u4"})

        covered = coverage(
            observed,
            {
                "thorough": {
                    task.identifier: {*current, "replaced"},
                    self.FED.identifier: {"r1", "r2"},
                },
                "sparse": {task.identifier: {"u1", "replaced"}},
            },
            unplaced={"thorough": set(), "sparse": set()},
            reused={task.identifier: current},
            scanning=True,
        )

        assert (covered.scanned, covered.landed) == (1, 4)
        assert covered.scanners == {"thorough": 4, "sparse": 1}


class TestAbandoned:
    """A dynamic task's log that its eval left unfinished is read like a finished one.

    A dynamic task is never relaunched, and a resumed creator adds a fresh dynamic task with a new identifier, so the dead worker's log stays `started` for good. Nothing writes it again and no later attempt replaces it, so its errored samples are the record of those samples.
    """

    CREATOR = SynthTask("search", samples=2)
    FED = SynthTask("rollouts", samples=8, fed=True)
    EARLY, LATER = "2026-08-23T19:00:00+00:00", "2026-08-23T21:00:00+00:00"
    KEY = "error:evals.scorer.ScorerError@evals/scorer.py:score:dynamic"

    def killed(self, log_dir: Path) -> Path:
        """Both logs of the first `eval()` call, as a killed worker leaves them."""
        write_log(
            log_dir, self.CREATOR, status="started", run_id="run-1", created=self.EARLY
        )
        return write_log(
            log_dir,
            self.FED,
            status="started",
            run_id="run-1",
            created=self.EARLY,
            samples=[
                SynthSample(
                    n, error="ScorerError('no grade')", traceback=SCORER_TRACEBACK
                )
                for n in range(1, 6)
            ]
            + [SynthSample(n, score=1.0) for n in range(6, 9)],
        )

    BEFORE, BETWEEN = "2026-08-23T18:59:58.250Z", "2026-08-23T20:00:00.000Z"
    """Spawn instants as the in-flight record writes them: before the first call's logs were created, and after."""

    def worker(self, started: str) -> InFlight:
        return InFlight(
            running=[
                RunningWorker(
                    worker="w1",
                    identifiers=(self.CREATOR.identifier,),
                    pid=4242,
                    host="here",
                    started=started,
                )
            ]
        )

    def errors(self, detection: Detection) -> list[tuple[str, int]]:
        return [
            (batch.class_key, len(batch.instances))
            for batch in detection.batches
            if batch.kind == "error"
        ]

    def test_errored_samples_are_classed_once_the_worker_is_gone(
        self, tmp_path: Path
    ) -> None:
        dead = self.killed(tmp_path)

        detection = run(tmp_path, [self.CREATOR])

        assert self.errors(detection) == [(self.KEY, 5)]
        assert detection.abandoned == {dead.as_uri()}
        (batch,) = [batch for batch in detection.batches if batch.kind == "error"]
        assert detection.stranded(Anomalies()) == {
            self.KEY: {
                instance.ref: self.FED.identifier for instance in batch.instances
            }
        }

    @pytest.mark.parametrize(
        ("started", "resumed", "unreadable", "reporting", "abandoned"),
        [
            # nothing is running the creator
            pytest.param(None, False, False, False, True, id="no worker"),
            # the worker that was spawned before the logs were created wrote them
            pytest.param(BEFORE, False, False, False, False, id="its own worker"),
            # a worker the record lost has no spawn instant to compare
            pytest.param("", False, False, False, False, id="spawn instant unknown"),
            # a worker spawned after the log was created is a respawn, and it
            # did not write its predecessor's logs, whether or not it has
            # created its own yet
            pytest.param(
                BETWEEN, False, False, False, True, id="respawned, no log yet"
            ),
            pytest.param(BETWEEN, True, False, False, True, id="respawned, new log"),
            # a log's creation instant is kept to the second, so a worker spawned
            # within that second can have written it, and one spawned in the
            # next second cannot
            pytest.param(
                "2026-08-23T19:00:00.900Z",
                False,
                False,
                False,
                False,
                id="spawned within the log's second",
            ),
            pytest.param(
                "2026-08-23T19:00:01.000Z",
                False,
                False,
                False,
                True,
                id="spawned the next second",
            ),
            # an unrelated file that will not read changes neither answer
            pytest.param(None, False, True, False, True, id="unreadable, no worker"),
            pytest.param(
                BEFORE, False, True, False, False, id="unreadable, own worker"
            ),
            # a worker reporting the dynamic task itself is writing its log
            pytest.param(None, False, False, True, False, id="live row"),
        ],
    )
    def test_a_log_is_abandoned_unless_something_shows_its_writer_alive(
        self,
        tmp_path: Path,
        started: str | None,
        resumed: bool,
        unreadable: bool,
        reporting: bool,
        abandoned: bool,
    ) -> None:
        """What keeps an unfinished dynamic log from being abandoned is evidence about that log: a worker that can have written its creator's log, or a live row for the task. A log left unread is read as a running log is, so its errors are not classed."""
        dead = self.killed(tmp_path)
        if resumed:
            write_log(
                tmp_path,
                self.CREATOR,
                status="started",
                run_id="run-2",
                created=self.LATER,
            )
        if unreadable:
            (tmp_path / "2026-08-23T22-00-00+00-00_other_broken.eval").write_bytes(
                b"no"
            )

        detection = run(
            tmp_path,
            [self.CREATOR],
            inflight=self.worker(started) if started is not None else None,
            fleet=LiveFleet(
                tasks={
                    self.FED.identifier: LiveTask(
                        pid=4242, identifier=self.FED.identifier
                    )
                }
            )
            if reporting
            else None,
        )

        assert detection.abandoned == ({dead.as_uri()} if abandoned else frozenset())
        assert self.errors(detection) == ([(self.KEY, 5)] if abandoned else [])

    def respawned(self, root: Path, identifiers: tuple[str, ...]) -> InFlight:
        """A worker spawned now for these tasks, as the in-flight record and the process scan report it. The record stamps the spawn with the clock, which is after every log `killed` leaves."""
        record, workers = root / "inflight.jsonl", root / "workers"
        selection = workers / "w2.json"
        record_intent(
            record,
            worker="w2",
            tasks=[
                SpawnTask(
                    identifier=identifier,
                    key=identifier,
                    resume=None,
                    attempt=2,
                    reason=None,
                )
                for identifier in identifiers
            ],
            selection=selection,
            argv=["python", "-c", "pass"],
            cwd=str(root),
            log_dir=str(root / "logs"),
        )
        record_launched(record, worker="w2", pid=4243)
        return resolve_inflight(
            record,
            workers,
            scan=lambda _: [ScannedWorker(pid=4243, selection=selection)],
        )

    def test_a_dead_log_stays_abandoned_through_its_creators_respawn(
        self, tmp_path: Path
    ) -> None:
        """A worker respawned for the creator did not write the log its predecessor left, at any point of its life: before it has created a log, while it runs another of its tasks first, and once it has created the creator's new log. So the dead log's errors stay classed, and a standing `exclude` is declined at every tend and never granted in between."""
        other = SynthTask("other", samples=2)
        logs = tmp_path / "logs"
        logs.mkdir()
        write_log(logs, other, status="started", run_id="run-1", created=self.EARLY)
        dead = self.killed(logs)
        future = "2099-01-01T00:00:00+00:00"
        worker = self.respawned(tmp_path, (other.identifier, self.CREATOR.identifier))
        events: list[JournalEvent] = []
        abandoned: list[frozenset[str]] = []
        granted: list[str] = []

        def tend(inflight: InFlight | None) -> None:
            detection = run(logs, [other, self.CREATOR], inflight=inflight)
            abandoned.append(detection.abandoned)
            events.extend(
                as_events(
                    absorb(
                        read_anomalies(events),
                        detection.batches,
                        {},
                        unwritable=detection.unwritable,
                    ),
                    "2026-08-23T20:00:00Z",
                )
            )
            policy, _ = policy_rulings(
                read_anomalies(events),
                {"error:*": "exclude"},
                stranded=detection.stranded(read_anomalies(events)),
            )
            events.extend(as_events(policy, "2026-08-23T20:00:01Z"))
            granted.extend(entry.fields["class"] for entry in policy)

        tend(None)
        tend(worker)
        write_log(logs, other, status="started", run_id="run-2", created=future)
        tend(worker)
        write_log(logs, self.CREATOR, status="started", run_id="run-2", created=future)
        tend(worker)

        assert abandoned == [{dead.as_uri()}] * 4
        assert granted == []


class TestUnwritable:
    """An unfinished log that will never finish is one no mark can be written into.

    A manifest task's unfinished log is usually replaced by the task's next attempt. One that an operator settled as it stands is not started again, so its unfinished log stays its result.
    """

    TASK = SynthTask("probe", samples=4)
    KEY = "error:evals.scorer.ScorerError@evals/scorer.py:score"

    @pytest.mark.parametrize(
        ("status", "settled", "running", "unwritable"),
        [
            pytest.param("started", True, False, True, id="settled, no worker"),
            # the task's next attempt replaces the log
            pytest.param("started", False, False, False, id="not settled"),
            # the log may still finish
            pytest.param("started", True, True, False, id="a worker runs the task"),
            pytest.param("success", True, False, False, id="the log finished"),
        ],
    )
    def test_the_unfinished_log_of_a_task_settled_as_it_stands_is_unwritable(
        self,
        status: Literal["started", "success"],
        settled: bool,
        running: bool,
        unwritable: bool,
        tmp_path: Path,
    ) -> None:
        log = write_log(tmp_path, self.TASK, status=status)
        worker = RunningWorker(
            worker="w1", identifiers=(self.TASK.identifier,), pid=4242, host="here"
        )
        ruled = f"{eval_id(log)}:1:1:uuid-1-1"
        elsewhere = "another-eval:1:1:uuid-1-1"
        window = Anomaly(
            class_key=self.KEY,
            kind="error",
            state=AnomalyState.ACCEPTED,
            evidence=Evidence(count=2),
            refs=frozenset({ruled, elsewhere}),
        )

        detection = run(
            tmp_path,
            [self.TASK],
            inflight=InFlight(running=[worker]) if running else None,
            settled=frozenset({self.TASK.identifier}) if settled else frozenset(),
        )

        assert detection.unwritable == (
            {
                eval_id(log): UnwritableLog(
                    task=self.TASK.identifier, location=log.as_uri()
                )
            }
            if unwritable
            else {}
        )
        # a ruled sample is found in such a log by its ref, read or not
        assert detection.stranded(Anomalies(settled=(window,))) == (
            {self.KEY: {ruled: self.TASK.identifier}} if unwritable else {}
        )


class TestSight:
    """What a turn saw of each log places a ruled sample the census holds no finding for."""

    TASK = SynthTask("probe", samples=4)
    DROPPED = SynthTask("dropped", samples=2)
    EARLY, LATER = "2026-08-23T19:00:00+00:00", "2026-08-23T21:00:00+00:00"

    @pytest.mark.parametrize(
        ("asked", "broken", "archived", "expected"),
        [
            # the current log was read whole and holds no such failure
            pytest.param("current", False, False, GONE, id="current, read whole"),
            pytest.param("superseded", True, False, GONE, id="superseded"),
            pytest.param("orphan", True, False, GONE, id="a task the run dropped"),
            pytest.param("absent", False, False, GONE, id="no such log, all read"),
            pytest.param("absent", True, True, GONE, id="in the archive"),
            pytest.param(
                "absent",
                True,
                False,
                Placed(
                    unknown=(
                        "in no log that could be read, while broken.eval cannot be read"
                    )
                ),
                id="in no log, one unreadable",
            ),
        ],
    )
    def test_a_sample_is_out_of_the_results_only_on_what_its_log_shows(
        self,
        asked: str,
        broken: bool,
        archived: bool,
        expected: Placed,
        tmp_path: Path,
    ) -> None:
        logs = {
            "superseded": write_log(tmp_path, self.TASK, created=self.EARLY),
            "current": write_log(tmp_path, self.TASK, created=self.LATER),
            "orphan": write_log(tmp_path, self.DROPPED, created=self.EARLY),
        }
        ids = {name: eval_id(log) for name, log in logs.items()} | {"absent": "gone"}
        if broken:
            (tmp_path / "broken.eval").write_bytes(b"not a log")

        detection = run(
            tmp_path,
            [self.TASK],
            archived=frozenset({"gone"}) if archived else frozenset(),
        )

        ref = f"{ids[asked]}:1:1:uuid-1-1"
        assert detection.sight.place("error", ref) == expected

    @pytest.mark.parametrize("copy", ["2026-08-23T20-59-59+00-00", "2099-01-01"])
    def test_two_copies_of_one_log_are_placed_by_the_copy_that_is_current(
        self, copy: str, tmp_path: Path
    ) -> None:
        """A move interrupted between its copy and its delete leaves one log in two files. Whichever of them is read first, the log's samples are where the current copy is."""
        log = write_log(tmp_path, self.TASK, created=self.LATER)
        shutil.copy(log, tmp_path / f"{copy}_probe_copy.json")

        detection = run(tmp_path, [self.TASK])

        seen = detection.sight.logs[eval_id(log)]
        assert seen.results and seen.task == self.TASK.identifier

    def test_an_unfinished_current_log_may_still_hold_the_sample(
        self, tmp_path: Path
    ) -> None:
        log = write_log(tmp_path, self.TASK, status="started")

        detection = run(tmp_path, [self.TASK])

        placed = detection.sight.place("error", f"{eval_id(log)}:1:1:uuid-1-1")
        assert placed == Placed(
            task=self.TASK.identifier,
            unknown=f"in a log that has not finished ({log.name})",
        )
