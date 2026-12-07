"""`--publish` — the one act at the end of a run that nothing does by default.

A store row is a claim that a result may be reused sight-unseen, which is the same claim signoff makes, which is why the two are one command rather than two. Nothing is published as logs land: with `fail_on_error=False` a task finishes `status="success"` while carrying errored samples, so a freshly landed log is exactly the provisional thing adjudication exists to examine (execution.md §5.5).

**And nothing is published without being asked.** There is no `_steward.yaml` key that turns this on, because a key that could say `true` is publication nobody was asked about — so the flag is the whole surface, and the readiness item is what makes somebody aware there is a decision waiting.
"""

import shutil
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest
from inspect_ai._util.file import FileSystem
from inspect_steward._evalset.archive import archive_log
from inspect_steward._evalset.manifest import read_manifest, write_manifest
from inspect_steward._signoff import STANDING, UNFINALIZED, UNSETTLED
from inspect_steward._signoff.sign import CURATED, WITHDRAWALS, WITHDRAWN
from inspect_steward._store import DirectoryStore, StoreError, Withdrawn, directory
from inspect_steward._tend.items import SIGNOFF_READY, Item
from inspect_steward._workspace import (
    ACTION,
    SIGNOFF,
    Workspace,
    append_event,
    create_workspace,
    read_journal,
)

from .._logs import SynthTask, write_log
from ..anomaly.test_items import CLASS, erroring
from ..marks._runner import apply_marks
from ..schedule.test_tend import prepared, turn
from .test_signoff import TASK, done, kinds, logs, ruling, run, scanned, sign

OTHER = SynthTask("second", samples=2)


def configured(workspace: Workspace, location: Path) -> None:
    """Point the workspace's `_steward.yaml` at a store."""
    workspace.directives.write_text(f"log_store: {location}\n", encoding="utf-8")


def ready(workspace: Workspace) -> Item:
    """The `signoff_ready` item a turn raises over a finished run."""
    items = [one for one in turn(workspace).items if one.kind == SIGNOFF_READY]
    assert len(items) == 1, items
    return items[0]


def published_event(workspace: Workspace) -> dict[str, Any] | None:
    for event in read_journal(workspace.journal).events:
        if event.type == "action" and event.payload.get("action") == "published":
            return event.payload
    return None


def withdrawn(workspace: Workspace) -> list[list[str]]:
    """The file names each `withdrawn` event in the journal names, oldest first."""
    return [
        [Path(one).name for one in event.payload["logs"]]
        for event in read_journal(workspace.journal).events
        if event.type == "action" and event.payload.get("action") == WITHDRAWN
    ]


def absent(workspace: Workspace) -> list[list[str]]:
    """The file names each `withdrawn` event records as found absent from the store, oldest first."""
    return [
        [Path(one).name for one in event.payload["absent"]]
        for event in read_journal(workspace.journal).events
        if event.type == "action" and event.payload.get("action") == WITHDRAWN
    ]


def served(store: Path) -> list[str]:
    """The file names of the logs a directory store hands out."""
    return sorted(one.name for one in store.iterdir() if one.is_file())


def superseded(workspace: Workspace) -> Path:
    """A second, older attempt of a live task — which curation archives.

    An *orphan* would not do: the turn's own reconcile archives one the moment it meets it, so by signoff there is nothing left for curation to move.
    """
    return write_log(workspace.logs, TASK, created="2020-01-01T00:00:00+00:00")


def published_then_superseded(tmp_path: Path) -> tuple[Workspace, Path, Path]:
    """A workspace that published a log at one signoff and superseded it before the next.

    **The publication has to be a real signoff rather than a call on the store**, which is the whole of what provenance changed. Withdrawal works from what *this workspace's journal says it wrote*, so a log that reached the store some other way — a colleague's publication, or this run reusing it from there — is not this project's to take back out. A fixture that put it there directly was asserting a withdrawal that must no longer happen.

    Returns:
        The workspace, the store, and the log that is now superseded.
    """
    workspace = done(tmp_path, TASK)
    store = tmp_path / "store"
    configured(workspace, store)
    sign(workspace, publish=True)
    published = logs(workspace)[0]
    # newer, so the log just published becomes the one curation archives
    write_log(workspace.logs, TASK, created="2030-01-01T00:00:00+00:00")
    return workspace, store, published


def flaky_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the first copy of a publication and let the rest land."""
    real = directory.copy_log
    attempted: list[str] = []

    def flaky(source: str, target: str, fs: FileSystem) -> bool:
        attempted.append(source)
        if len(attempted) == 1:
            raise PermissionError("the store said no")
        return real(source, target, fs)

    monkeypatch.setattr(directory, "copy_log", flaky)


def refuse_withdrawal(monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    """Make withdrawal fail, and hand back the way to let it succeed again.

    **A toggle rather than `monkeypatch.undo()`**, which was the first shape of this and reached much further than it looked. The `monkeypatch` fixture is function-scoped and shared with everything autouse around the test, so undoing "the patch this test made" also undid `no_ambient_settings` — putting the developer's own `STEWARD_NOTIFICATION` back from `.env`, and posting a real Slack message from the signoff that came next.

    Returns:
        A callable that stops the refusal, for a test asserting the retry.
    """
    refusing = [True]
    real = DirectoryStore.withdraw

    def refuse(self: DirectoryStore, locations: Sequence[str]) -> Withdrawn:
        if refusing[0]:
            raise StoreError("the rows would not come out")
        return real(self, locations)

    monkeypatch.setattr(DirectoryStore, "withdraw", refuse)

    def relent() -> None:
        refusing[0] = False

    return relent


class TestPublishingWhatWasSigned:
    def test_the_signed_logs_reach_the_store(self, tmp_path: Path) -> None:
        workspace = done(tmp_path, TASK, OTHER)
        store = tmp_path / "store"
        configured(workspace, store)

        result = sign(workspace, publish=True)

        assert result.signature is not None
        assert result.published is not None
        assert result.published.count == 2
        assert result.published.kind == "copied"

    def test_and_are_findable_by_identifier_afterwards(self, tmp_path: Path) -> None:
        # the round trip the feature exists for: another project's launch asks
        # this question and does not run the task
        workspace = done(tmp_path, TASK)
        store = tmp_path / "store"
        configured(workspace, store)

        sign(workspace, publish=True)

        found = DirectoryStore(str(store)).search({TASK.identifier})
        assert set(found) == {TASK.identifier}

    def test_the_store_and_the_count_are_journaled(self, tmp_path: Path) -> None:
        workspace = done(tmp_path, TASK)
        store = tmp_path / "store"
        configured(workspace, store)

        sign(workspace, publish=True)

        event = published_event(workspace)
        assert event is not None
        assert event["store"] == str(store)
        assert event["logs"] == 1

    def test_a_task_carrying_an_accepted_exception_is_published_too(
        self, tmp_path: Path
    ) -> None:
        # **the sharpest open question, answered the permissive way.** A
        # signature is a signature: two samples accepted as errored is a
        # legitimate result with a caveat, and the caveat lives in this
        # project's `anomalies.md` and travels nowhere. That is a hole, and it
        # is accepted knowingly -- withholding results an operator explicitly
        # accepted would make the store lie in the other direction
        workspace = erroring(tmp_path, errors=2, samples=4)
        turn(workspace)
        store = tmp_path / "store"
        configured(workspace, store)
        ruling(workspace, "exclude", effect="2 samples excluded from scoring")
        turn(workspace)
        apply_marks(workspace)

        result = sign(workspace, publish=True)

        assert result.signature is not None
        assert result.signature.exceptions == (CLASS,)
        assert result.published is not None
        assert result.published.count == 1


class TestOnlyWhatTheSignatureCovers:
    """The publish set is `logs/` *after* curation, which takes two filters rather than none.

    The observation in hand was read before the moves. An orphan is the sharp case: an identifier the definition no longer names has a current log, `plan` archives every one of its attempts including that one, and the signature covers none of them. Publishing straight off the observation exported results the attestation excludes — and where the move had already landed, failed partway through the batch on a path that was no longer there, after copying some of the valid logs.
    """

    def orphaned(self, tmp_path: Path) -> Workspace:
        """A signable run with a log for a task the manifest no longer names."""
        workspace = done(tmp_path, TASK)
        write_log(workspace.logs, SynthTask("departed", samples=2))
        return workspace

    def test_an_orphans_log_is_not_published(self, tmp_path: Path) -> None:
        workspace = self.orphaned(tmp_path)
        store = tmp_path / "store"
        configured(workspace, store)

        result = sign(workspace, publish=True)

        assert result.signature is not None
        assert result.published is not None
        assert result.published.count == 1
        assert [one.name for one in store.iterdir() if one.is_file()] == [
            Path(logs(workspace)[0]).name
        ]

    def test_a_dynamic_task_s_log_is_signed_over_and_not_published(
        self, tmp_path: Path
    ) -> None:
        # a fed log records how its creator's result was produced, so it stays
        # in the log directory and the signature covers it. It is not
        # published: the store holds results looked up by task identifier, and
        # a fed task's identifier is unique to the eval that ran it
        create_workspace(tmp_path, git=False)
        workspace, _ = prepared(tmp_path, [TASK])
        result_log = write_log(workspace.logs, TASK, run_id="r1")
        fed = write_log(
            workspace.logs, SynthTask("rollouts", samples=2, fed=True), run_id="r1"
        )
        store = tmp_path / "store"
        configured(workspace, store)

        result = sign(workspace, publish=True)

        assert result.signature is not None
        assert result.curated is not None and not result.curated.moved
        assert fed.exists()
        assert [one.name for one in store.iterdir() if one.is_file()] == [
            result_log.name
        ]

    def test_a_failed_withdrawal_does_not_erase_a_publication_that_worked(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # **the two used to share one `try`.** A withdrawal that failed after a
        # publication that succeeded returned `None`, wrote no journal event,
        # and told the operator nothing had been published — about a store that
        # was at that moment holding every new log
        workspace, _, _ = published_then_superseded(tmp_path)
        refuse_withdrawal(monkeypatch)

        result = sign(workspace, publish=True, again=True)

        assert result.published is not None
        assert result.published.count == 1
        assert published_event(workspace) is not None
        # and the tidy-up left undone is its own warning, in its own words
        assert any("could not be withdrawn" in one for one in result.warnings)

    def test_and_the_valid_logs_still_reach_the_store(self, tmp_path: Path) -> None:
        # the second half of the same defect: curation moves the orphan first,
        # so publishing from the stale observation hit a path that was no longer
        # there and took the rest of the batch down with it
        workspace = self.orphaned(tmp_path)
        store = tmp_path / "store"
        configured(workspace, store)

        sign(workspace, publish=True)

        assert set(DirectoryStore(str(store)).search({TASK.identifier})) == {
            TASK.identifier
        }


class TestWithdrawalIsNotPublicationsToAuthorise:
    """`--publish` gates putting results *in*. Taking a superseded one *out* is not the same permission.

    They were gated together — the store reached publication as `store if publish else None` — so a signoff that published last month and this month curates that attempt away without the flag left the store handing out the log this project had just replaced, for as long as nobody typed it. Publication exports results and is a decision; withdrawal removes rows this project itself wrote for attempts it has just archived, exports nothing, and is owed whether or not anybody is publishing today.
    """

    def test_a_superseded_log_is_withdrawn_with_no_publish_flag(
        self, tmp_path: Path
    ) -> None:
        workspace, store, old = published_then_superseded(tmp_path)

        result = sign(workspace, again=True)

        assert result.published is None
        assert not (store / old.name).exists()
        assert (store / "withdrawn" / old.name).exists()

    def test_and_the_store_stops_handing_it_out(self, tmp_path: Path) -> None:
        # the consequence the withdrawal exists for, asserted through the query
        # another project's launch actually makes. The replacement is still
        # unpublished, so the identifier goes unanswered rather than answered
        # with the log this project just replaced
        workspace, store, _ = published_then_superseded(tmp_path)

        sign(workspace, again=True)

        assert DirectoryStore(str(store)).search({TASK.identifier}) == {}

    def kept_beside_a_dynamic_log(self, tmp_path: Path) -> tuple[Workspace, Path, Path]:
        """A published log that a retry then superseded, which signoff keeps in `logs/` because a dynamic task's log has its `run_id`.

        Returns:
            The workspace after the signoff that follows the retry, the store, and the superseded log.
        """
        create_workspace(tmp_path, git=False)
        workspace, _ = prepared(tmp_path, [TASK])
        old = write_log(
            workspace.logs, TASK, created="2026-01-01T00:00:00+00:00", run_id="run-1"
        )
        write_log(
            workspace.logs,
            SynthTask("rollouts", samples=2, fed=True),
            created="2026-01-01T00:00:00+00:00",
            run_id="run-1",
        )
        store = tmp_path / "store"
        configured(workspace, store)
        sign(workspace, publish=True)
        write_log(
            workspace.logs, TASK, created="2026-02-01T00:00:00+00:00", run_id="run-2"
        )
        sign(workspace, again=True)
        return workspace, store, old

    def test_a_superseded_log_that_stays_in_the_directory_is_withdrawn_too(
        self, tmp_path: Path
    ) -> None:
        # what is owed is that the log stopped being the task's result, not
        # that curation moved it
        _, store, old = self.kept_beside_a_dynamic_log(tmp_path)

        assert old.exists()
        assert not (store / old.name).exists()
        assert (store / "withdrawn" / old.name).exists()
        assert DirectoryStore(str(store)).search({TASK.identifier}) == {}

    def test_and_it_is_withdrawn_once(self, tmp_path: Path) -> None:
        # the log is beside the results at every later signoff. A directory
        # store matches on the filename, so withdrawing it again would take
        # out a copy another project has since put there under that name
        workspace, store, old = self.kept_beside_a_dynamic_log(tmp_path)
        shutil.copy(old, store / old.name)

        sign(workspace, again=True)

        assert (store / old.name).exists()

    def test_a_signoff_with_nothing_owed_does_not_touch_the_store(
        self, tmp_path: Path
    ) -> None:
        # nothing to put in and nothing to take out, so a signoff nobody asked
        # to publish must not fail over a store it had no business opening
        workspace = done(tmp_path, TASK)
        blocked = tmp_path / "store"
        blocked.write_text("not a directory", encoding="utf-8")
        configured(workspace, blocked)

        result = sign(workspace)

        assert result.signature is not None
        assert result.warnings == []


class TestOnlyWhatThisProjectPublished:
    """A withdrawal has to be tied to the publication that created it, and it was tied to nothing.

    `curated.moved` was withdrawn from whatever `log_store` said today, which failed in both directions at once. A workspace repointed from one store to another left the first store's row standing forever, because nothing would ever ask that store about it again. And a directory store matches on the log's own filename — so a project that **reused** a log from a shared store and later archived that attempt moved the *producer's* copy into `withdrawn/`, ending reuse of it for everybody, over a log it never published.

    So the journal is the authority. It needs no publisher field to be one: it is this workspace's journal, so everything in it was written here — what it could not answer was *which logs*, which is now recorded by name.
    """

    def test_a_log_the_store_already_had_is_not_this_projects_to_withdraw(
        self, tmp_path: Path
    ) -> None:
        # the reuse case, and the reason `written` exists: a log copied *in*
        # from a shared store carries the store's own filename, so publishing it
        # back finds the name taken and skips — published, by its producer
        workspace = done(tmp_path, TASK)
        store = tmp_path / "store"
        configured(workspace, store)
        theirs = logs(workspace)[0]
        store.mkdir()
        shutil.copy(theirs, store / theirs.name)

        sign(workspace, publish=True)
        write_log(workspace.logs, TASK, created="2030-01-01T00:00:00+00:00")
        sign(workspace, again=True)

        assert (store / theirs.name).exists()
        assert not (store / "withdrawn").exists()

    def test_and_the_producers_copy_is_still_reusable(self, tmp_path: Path) -> None:
        # the consequence, through the query another project's launch makes
        workspace = done(tmp_path, TASK)
        store = tmp_path / "store"
        configured(workspace, store)
        theirs = logs(workspace)[0]
        store.mkdir()
        shutil.copy(theirs, store / theirs.name)

        sign(workspace, publish=True)
        write_log(workspace.logs, TASK, created="2030-01-01T00:00:00+00:00")
        sign(workspace, again=True)

        assert set(DirectoryStore(str(store)).search({TASK.identifier})) == {
            TASK.identifier
        }

    def test_a_store_no_longer_configured_still_gets_its_own_row_back(
        self, tmp_path: Path
    ) -> None:
        # the other direction: repointing a workspace used to strand the first
        # store's row permanently, since nothing would ask that store again
        workspace, store, old = published_then_superseded(tmp_path)
        configured(workspace, tmp_path / "elsewhere")

        sign(workspace, again=True)

        assert (store / "withdrawn" / old.name).exists()

    def test_the_publication_is_journaled_by_name(self, tmp_path: Path) -> None:
        # a count reports a publication and cannot undo one -- withdrawal has to
        # know which store holds which log because this project put it there
        workspace = done(tmp_path, TASK)
        configured(workspace, tmp_path / "store")

        sign(workspace, publish=True)

        event = published_event(workspace)
        assert event is not None
        # a `file://` URI, which is the form `curated.moved` reports too — the
        # two are compared directly, so they have to be the one spelling
        assert [Path(one).name for one in event["written"]] == [logs(workspace)[0].name]


class TestAWithdrawalThatDidNotHappen:
    """A withdrawal the store refuses is still owed, and the next signoff finds it without being told.

    Curation has already moved the log to `logs-archive/` by the time withdrawal is attempted, so no later signoff sees it in `logs/`. What is owed is read off the publication ledger: the log is still recorded as published, it is still not a result, and so every later signoff tries again until a `withdrawn` event takes it off the ledger.
    """

    def owed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> tuple[Workspace, Callable[[], None]]:
        """A workspace whose withdrawal was refused, and the way to let the retry succeed."""
        workspace, _, _ = published_then_superseded(tmp_path)
        relent = refuse_withdrawal(monkeypatch)
        sign(workspace, again=True)
        return workspace, relent

    def test_it_is_not_journalled_as_withdrawn(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        workspace, _ = self.owed(tmp_path, monkeypatch)

        assert withdrawn(workspace) == []

    def test_and_the_warning_says_it_will_be_tried_again(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        workspace, _, _ = published_then_superseded(tmp_path)
        refuse_withdrawal(monkeypatch)

        result = sign(workspace, again=True)

        assert any("could not be withdrawn" in one for one in result.warnings)
        assert any("tries again" in one for one in result.warnings)

    def test_the_next_signoff_finishes_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # the log is in `logs-archive/` and out of every later signoff's
        # sight, so the retry can only come from the ledger
        workspace, relent = self.owed(tmp_path, monkeypatch)
        store = tmp_path / "store"
        name = served(store)[0]
        relent()

        result = sign(workspace, again=True)

        assert not (store / name).exists()
        assert (store / "withdrawn" / name).exists()
        assert not any("could not be withdrawn" in one for one in result.warnings)

    def test_and_stops_owing_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # a withdrawal that happened is journalled once, and that is what ends
        # it -- otherwise every later signoff would withdraw it again
        workspace, relent = self.owed(tmp_path, monkeypatch)
        name = served(tmp_path / "store")[0]
        relent()

        sign(workspace, again=True)
        sign(workspace, again=True)

        assert withdrawn(workspace) == [[name]]

    def test_a_signoff_that_owes_nothing_journals_no_withdrawal(
        self, tmp_path: Path
    ) -> None:
        # the ordinary signoff, whose journal an operator reads
        workspace = done(tmp_path, TASK)
        configured(workspace, tmp_path / "store")

        sign(workspace, publish=True)

        assert withdrawn(workspace) == []

    def test_what_is_owed_to_another_store_is_not_this_ones(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # the ledger is keyed on the store, so repointing the workspace does not
        # hand one store's entry to another. The second store deliberately holds
        # a log of the *same name*, which is what a leaked ledger would reach
        # for — withdrawal matches on the filename publication wrote
        workspace, relent = self.owed(tmp_path, monkeypatch)
        relent()
        store = tmp_path / "store"
        name = served(store)[0]
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        shutil.copy(store / name, elsewhere / name)
        configured(workspace, elsewhere)

        sign(workspace, again=True)

        assert (elsewhere / name).exists()
        assert not (elsewhere / "withdrawn").exists()

    def test_a_plain_signoff_over_the_standing_signature_finishes_it_too(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # the run is signed and nothing has changed, so there is nothing to
        # sign. What is owed to the store needs no second signature
        workspace, relent = self.owed(tmp_path, monkeypatch)
        store = tmp_path / "store"
        name = served(store)[0]
        signatures = len(signoffs(workspace))
        relent()

        result = sign(workspace)

        assert kinds(result) == [STANDING]
        assert result.withdrawn == 1
        assert served(store) == []
        assert withdrawn(workspace) == [[name]]
        assert len(signoffs(workspace)) == signatures

    def test_and_the_command_says_that_it_did(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        workspace, relent = self.owed(tmp_path, monkeypatch)
        relent()
        monkeypatch.chdir(workspace.root)

        result = run("signoff", "--by", "kaia")

        assert result.exit_code != 0
        assert "withdrew 1 log that is no longer a result" in result.output

    def test_a_signoff_refused_over_the_run_withdraws_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # a task the definition gained has no log yet, so the run's results
        # are not settled and what is owed against them is not either
        workspace, relent = self.owed(tmp_path, monkeypatch)
        relent()
        prepared(tmp_path, [TASK, OTHER])

        result = sign(workspace)

        assert UNSETTLED in kinds(result)
        assert result.withdrawn == 0
        assert withdrawn(workspace) == []


class TestTheJournalRecordsWhatTheStoreReported:
    """A withdrawal is journalled log by log from what the store was seen to do, and never from its not having raised.

    A directory store that is not where it was holds no file of any name, and so does one where every withdrawal already happened. Only the second may be recorded.
    """

    @pytest.mark.parametrize("state", ["missing", "empty"])
    def test_a_store_that_is_not_there_leaves_the_withdrawal_owed(
        self, tmp_path: Path, state: str
    ) -> None:
        # the store is on a mount that is not mounted today: its directory is
        # gone, or is the empty mount point
        workspace, store, published = published_then_superseded(tmp_path)
        away = Path(shutil.move(store, tmp_path / "unmounted"))
        if state == "empty":
            store.mkdir()

        result = sign(workspace, again=True)

        assert result.signature is not None
        assert withdrawn(workspace) == []
        assert result.withdrawn == 0
        [warning] = [one for one in result.warnings if "withdrawn" in one]
        assert "not a directory with anything in it" in warning
        assert "mount it, or link the path" in warning
        assert not (store / "withdrawn").exists()

        # the mount comes back, and the next signoff finds the log still owed
        if store.exists():
            store.rmdir()
        shutil.move(away, store)
        retried = sign(workspace)

        assert kinds(retried) == [STANDING]
        assert served(store) == []
        assert (store / "withdrawn" / published.name).exists()
        assert withdrawn(workspace) == [[published.name]]

    def both_superseded(self, tmp_path: Path) -> tuple[Workspace, Path, Path, Path]:
        """Two published logs, each superseded by a newer attempt.

        Returns:
            The workspace, the store, and the two superseded logs.
        """
        workspace = done(tmp_path, TASK, OTHER)
        store = tmp_path / "store"
        configured(workspace, store)
        sign(workspace, publish=True)
        first = next(one for one in logs(workspace) if TASK.name in one.name)
        second = next(one for one in logs(workspace) if OTHER.name in one.name)
        write_log(workspace.logs, TASK, created="2030-01-01T00:00:00+00:00")
        write_log(workspace.logs, OTHER, created="2030-01-01T00:00:00+00:00")
        return workspace, store, first, second

    def test_a_withdrawal_that_moved_one_log_and_failed_on_the_next_records_the_one(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        workspace, store, first, second = self.both_superseded(tmp_path)
        real = directory._free  # pyright: ignore[reportPrivateUsage]
        refusing = [True]

        def refuses_one(fs: FileSystem, destination: str, name: str) -> str:
            if refusing and name == second.name:
                raise PermissionError("the store said no")
            return real(fs, destination, name)

        monkeypatch.setattr(directory, "_free", refuses_one)
        result = sign(workspace, again=True)

        assert withdrawn(workspace) == [[first.name]]
        assert served(store) == [second.name]
        [warning] = [one for one in result.warnings if "withdrawn" in one]
        assert warning.startswith("1 of 2 logs")
        assert second.name in warning and "the store said no" in warning

        # and the one that did not move is all the next signoff owes
        refusing.clear()
        retried = sign(workspace)

        assert retried.withdrawn == 1
        assert served(store) == []
        assert withdrawn(workspace) == [[first.name], [second.name]]

    def test_a_log_somebody_took_out_of_the_store_is_recorded_as_absent(
        self, tmp_path: Path
    ) -> None:
        # the store is there, since it holds the other log, and it does not
        # hold this one. Nothing is left to withdraw, and the record says
        # that rather than that this signoff moved it
        workspace, store, first, second = self.both_superseded(tmp_path)
        (store / first.name).unlink()

        result = sign(workspace, again=True)

        assert withdrawn(workspace) == [[second.name]]
        assert absent(workspace) == [[first.name]]
        assert result.withdrawn == 1
        assert not any("withdrawn" in one for one in result.warnings)

    def test_and_is_not_withdrawn_when_another_project_puts_that_name_there(
        self, tmp_path: Path
    ) -> None:
        # off the ledger, so a later signoff does not reach for the name
        workspace, store, first, _ = self.both_superseded(tmp_path)
        kept = (store / first.name).read_bytes()
        (store / first.name).unlink()
        sign(workspace, again=True)
        (store / first.name).write_bytes(kept)

        sign(workspace, again=True)

        assert (store / first.name).exists()
        assert len(withdrawn(workspace)) == 1


def signoffs(workspace: Workspace) -> list[Any]:
    """Every signature the journal holds, oldest first."""
    return [
        event
        for event in read_journal(workspace.journal).events
        if event.type == SIGNOFF
    ]


def reshape(workspace: Workspace, limit: int) -> None:
    """Commit a different sample slice, as a relaunch with another `--limit` does."""
    manifest = read_manifest(workspace.manifest)
    write_manifest(
        manifest.model_copy(update={"options": {**manifest.options, "limit": limit}}),
        workspace.manifest,
    )


def sliced(tmp_path: Path) -> tuple[Workspace, Path, Path, Path]:
    """A published log `a` over one sample slice and an unpublished log `b` over another, both kept in `logs/`.

    A dynamic task's log has the `run_id` of both, so signoff archives neither, and whichever slice the manifest asks for decides which of the two is the task's result.

    Returns:
        The workspace with the manifest asking for `b`'s slice, the store, `a` and `b`.
    """
    create_workspace(tmp_path, git=False)
    workspace, _ = prepared(tmp_path, [TASK], limit=2)
    a = write_log(
        workspace.logs,
        TASK,
        created="2026-01-01T00:00:00+00:00",
        run_id="run-1",
        selection={"limit": 2},
    )
    write_log(
        workspace.logs,
        SynthTask("rollouts", samples=2, fed=True),
        created="2026-01-01T00:00:00+00:00",
        run_id="run-1",
    )
    store = tmp_path / "store"
    configured(workspace, store)
    sign(workspace, publish=True)
    reshape(workspace, 3)
    b = write_log(
        workspace.logs,
        TASK,
        created="2026-02-01T00:00:00+00:00",
        run_id="run-1",
        selection={"limit": 3},
    )
    return workspace, store, a, b


class TestWhatIsOwedIsTheLedgerLessTheResults:
    """A published log is withdrawn once it is not a result, wherever it now is — and never while it is one.

    What a signoff withdraws is what the journal says this workspace has in a store, less the current log of each of the run's tasks. It does not depend on the log still being in `logs/`, on which step archived it, or on a withdrawal having been tried before.
    """

    def test_a_log_whose_withdrawal_failed_and_that_is_the_result_again_stays(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # the store refused the withdrawal while `b` was the result. The slice
        # then went back, so `a` is what the signature covers: publishing it and
        # then acting on the old failure would leave the store with nothing
        workspace, store, a, _ = sliced(tmp_path)
        relent = refuse_withdrawal(monkeypatch)
        refused = sign(workspace)
        relent()
        reshape(workspace, 2)

        result = sign(workspace, publish=True)

        assert any("could not be withdrawn" in one for one in refused.warnings)
        assert result.published is not None and result.published.count == 1
        assert served(store) == [a.name]
        assert withdrawn(workspace) == []
        assert set(DirectoryStore(str(store)).search({TASK.identifier})) == {
            TASK.identifier
        }

    def test_a_log_withdrawn_and_then_the_result_again_is_published_again(
        self, tmp_path: Path
    ) -> None:
        # publish, withdraw, publish again: each signoff leaves the store
        # holding the log that is the result then, and no other
        workspace, store, a, b = sliced(tmp_path)

        sign(workspace, publish=True)
        second = served(store)
        reshape(workspace, 2)
        sign(workspace, publish=True)
        third = served(store)
        sign(workspace, publish=True, again=True)

        assert second == [b.name]
        assert third == [a.name]
        assert served(store) == [a.name]
        assert withdrawn(workspace) == [[a.name], [b.name]]

    def test_a_log_archived_by_a_signoff_that_was_then_refused_is_withdrawn_by_the_next(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # the refused signoff curated and stopped before it reached the store,
        # so the log is in `logs-archive/` when the next one runs
        import importlib

        module = importlib.import_module("inspect_steward._signoff.sign")
        workspace = scanned(tmp_path)
        store = tmp_path / "store"
        configured(workspace, store)
        sign(workspace, publish=True)
        old = logs(workspace)[0]
        write_log(workspace.logs, TASK, created="2030-01-01T00:00:00+00:00")
        real = module.finalize_scan
        failing = [True]

        def once(**kwargs: Any) -> Any:
            if failing:
                failing.clear()
                raise OSError("the store hiccupped")
            return real(**kwargs)

        monkeypatch.setattr(module, "finalize_scan", once)
        refused = sign(workspace, again=True)
        between = served(store)
        result = sign(workspace, again=True)

        assert kinds(refused) == [UNFINALIZED]
        assert not old.exists()
        assert between == [old.name]
        assert result.signature is not None
        assert served(store) == []
        assert withdrawn(workspace) == [[old.name]]

    def test_a_log_a_tend_archived_with_its_task_is_withdrawn(
        self, tmp_path: Path
    ) -> None:
        # a relaunch drops a task whose log is published. A turn archives the
        # log as an orphan's, so the signoff that follows never sees it
        workspace = done(tmp_path, TASK, OTHER)
        store = tmp_path / "store"
        configured(workspace, store)
        sign(workspace, publish=True)
        dropped = next(one for one in logs(workspace) if OTHER.name in one.name)
        prepared(tmp_path, [TASK])
        archived = turn(workspace).archived

        result = sign(workspace)

        assert len(archived) == 1 and not dropped.exists()
        assert result.signature is not None
        assert served(store) == [logs(workspace)[0].name]
        assert (store / "withdrawn" / dropped.name).exists()
        assert DirectoryStore(str(store)).search({OTHER.identifier}) == {}

    def test_a_result_reached_by_another_path_is_not_withdrawn(
        self, tmp_path: Path
    ) -> None:
        # the ledger names a log by the location it was published from. The
        # workspace has moved since, so no result has that location, and the
        # log is the same result under the same file name
        root = tmp_path / "project"
        workspace = done(root, TASK)
        store = tmp_path / "store"
        configured(workspace, store)
        sign(workspace, publish=True)
        name = logs(workspace)[0].name
        moved = Workspace.at(Path(shutil.move(root, tmp_path / "renamed")))

        result = sign(moved, again=True)

        assert result.signature is not None
        assert served(store) == [name]
        assert withdrawn(moved) == []


class TestAJournalFromBeforeWithdrawalsWereJournalled:
    """A journal with `published` and `curated` events and no `withdrawn` ones is read by what signoff did when it was written.

    Signoff then withdrew the published logs its curation had just moved and journalled nothing for a withdrawal that worked; one the store refused was journalled as a snapshot of what was still owed (`withdrawals`). Read as a ledger with no withdrawals in it, such a journal would list every log ever published as still in the store, and the next signoff would withdraw each again by file name, from a store where that name may by then be another project's copy.
    """

    def superseded_long_ago(
        self, tmp_path: Path, *snapshots: bool
    ) -> tuple[Workspace, Path, str]:
        """A workspace whose journal says, in the earlier vocabulary, that a published log was curated.

        Args:
            tmp_path: Where the workspace and the store go.
            *snapshots: One `withdrawals` event each, in order: `True` for a snapshot that names the log as still owed, `False` for the empty one that cleared it.

        Returns:
            The workspace with a newer log as the task's result, the store, and the published log's file name. The log itself is in `logs-archive/`, and the store has not been touched since it was published.
        """
        workspace = done(tmp_path, TASK)
        store = tmp_path / "store"
        configured(workspace, store)
        sign(workspace, publish=True)
        event = published_event(workspace)
        assert event is not None
        [location] = event["written"]
        old = logs(workspace)[0]
        write_log(workspace.logs, TASK, created="2030-01-01T00:00:00+00:00")
        destination = archive_log(str(old), str(workspace.logs))
        append_event(
            workspace.journal,
            ACTION,
            action=CURATED,
            logs=[{"from": location, "to": destination, "task": TASK.identifier}],
        )
        for owed in snapshots:
            append_event(
                workspace.journal,
                ACTION,
                action=WITHDRAWALS,
                store=str(store),
                logs=[location] if owed else [],
            )
        return workspace, store, old.name

    @pytest.mark.parametrize(
        "snapshots",
        [
            pytest.param((), id="a_withdrawal_that_worked_left_no_event"),
            pytest.param((True, False), id="a_refused_withdrawal_that_was_later_paid"),
        ],
    )
    def test_a_log_it_withdrew_is_not_withdrawn_again(
        self, tmp_path: Path, snapshots: tuple[bool, ...]
    ) -> None:
        # the copy under that name in the store is by now somebody else's
        workspace, store, name = self.superseded_long_ago(tmp_path, *snapshots)

        result = sign(workspace, again=True)

        assert result.signature is not None
        assert result.warnings == []
        assert served(store) == [name]
        assert withdrawn(workspace) == []

    def test_a_withdrawal_it_recorded_as_refused_is_finished(
        self, tmp_path: Path
    ) -> None:
        workspace, store, name = self.superseded_long_ago(tmp_path, True)

        sign(workspace, again=True)
        sign(workspace, again=True)

        assert served(store) == []
        assert (store / "withdrawn" / name).exists()
        assert withdrawn(workspace) == [[name]]

    def test_a_withdrawal_it_recorded_as_refused_is_dropped_once_the_log_is_the_result_again(
        self, tmp_path: Path
    ) -> None:
        # the newer attempt is taken away and the archived log put back, as a
        # launch restores it. It is what the signature covers, so it stays
        workspace, store, name = self.superseded_long_ago(tmp_path, True)
        logs(workspace)[0].unlink()
        shutil.move(workspace.logs_archive / name, workspace.logs / name)

        result = sign(workspace, again=True)

        assert result.signature is not None
        assert served(store) == [name]
        assert withdrawn(workspace) == []


class TestNothingLeavesAnUnfinishedRun:
    """The one window between the gate and the return, and why publication sits behind it.

    Every tend's fold can have failed — or never been due — so the terminal finalize can be the first thing to compact a scan row, and it runs *after* the gate passed. A window it uncovers un-signs the signature: the verb returns blockers and reports that nothing was signed. Publishing before that check exported the results into a shared cache anyway, and *then* told the operator the run was not signed — which is the failure execution.md §5.5 exists to prevent, reached through the one door left open.
    """

    def terminal_finding(self, tmp_path: Path) -> Workspace:
        """A run the gate passes and the terminal fold puts a window in front of."""
        from inspect_steward._evalset.manifest import write_manifest
        from inspect_steward._scan import initialize_scan

        from .._logs import SynthSample
        from ..anomaly.test_scan_items import MATERIAL, SCAN_ID, record
        from ..schedule.test_tend import prepared

        create_workspace(tmp_path, git=False)
        workspace, manifest = prepared(tmp_path, [TASK])
        write_manifest(
            manifest.model_copy(update={"scan": MATERIAL, "eval_set_id": SCAN_ID}),
            workspace.manifest,
        )
        initialize_scan(MATERIAL, log_dir=str(workspace.logs), scan_id=SCAN_ID)
        samples = [SynthSample(id=f"s{index}") for index in range(4)]
        log = write_log(workspace.logs, TASK, samples=samples)
        record(
            workspace,
            str(log),
            uuid=samples[0].uuid,
            value=True,
            label="reward_hacking",
        )
        turn(workspace)
        return workspace

    def test_a_window_the_finalize_uncovers_publishes_nothing(
        self, tmp_path: Path
    ) -> None:
        workspace = self.terminal_finding(tmp_path)
        store = tmp_path / "store"
        configured(workspace, store)

        result = sign(workspace, publish=True)

        # the run is not signed, so nothing about it may be reused
        assert result.signature is None
        assert result.published is None
        assert not store.exists()
        assert published_event(workspace) is None

    def test_and_says_why_it_held_them_back(self, tmp_path: Path) -> None:
        workspace = self.terminal_finding(tmp_path)
        configured(workspace, tmp_path / "store")

        result = sign(workspace, publish=True)

        assert result.unpublished is not None
        assert "not finished" in result.unpublished


class TestARelativeStoreIsRelativeToTheWorkspace:
    """A Steward command runs from anywhere at or below the workspace, and only the setting is fixed.

    `log_store` is resolved at launch and again at signoff, so a relative one used to name a different directory to each command depending on where it was typed — publication going to one place and the next run's reuse looking in another, with nothing to say the two had disagreed.
    """

    def test_publication_lands_beside_the_workspace_not_the_caller(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        workspace = done(tmp_path, TASK)
        workspace.directives.write_text("log_store: ./store\n", encoding="utf-8")
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        monkeypatch.chdir(elsewhere)

        result = sign(workspace, publish=True)

        assert result.published is not None
        assert result.published.count == 1
        assert set(DirectoryStore(str(tmp_path / "store")).search({TASK.identifier}))
        assert not (elsewhere / "store").exists()

    def test_and_what_is_reported_is_the_place_rather_than_the_setting(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # the identity a warning names, the journal records, and the withdrawal
        # ledger matches a debt against — one place, spelled one way
        workspace = done(tmp_path, TASK)
        workspace.directives.write_text("log_store: ./store\n", encoding="utf-8")
        monkeypatch.chdir(tmp_path / "logs")

        result = sign(workspace)

        assert result.unpublished is not None
        assert str(tmp_path / "store") in result.unpublished


class TestBeingAskedInTheFirstPlace:
    """The readiness item, which is the whole mechanism by which anybody decides.

    Publication is the one act at the end of a run that nothing does by default and no setting can turn on, so an agent that is not told there is a store is an agent that signs off without mentioning it — and the run never tends again to say so afterwards.
    """

    def test_the_invitation_names_the_store_and_the_flag(self, tmp_path: Path) -> None:
        workspace = done(tmp_path, TASK)
        store = tmp_path / "store"
        configured(workspace, store)

        item = ready(workspace)

        assert str(store) in item.summary
        assert "--publish" in item.summary
        assert "ask whether" in item.summary

    def test_and_says_nothing_where_there_is_no_store(self, tmp_path: Path) -> None:
        # no store, no decision, nothing to ask about
        item = ready(done(tmp_path, TASK))

        assert "--publish" not in item.summary
        assert item.summary.endswith("waiting to be accepted")

    def test_the_run_is_still_what_the_line_is_mostly_about(
        self, tmp_path: Path
    ) -> None:
        # the store clause is appended to the readiness sentence rather than
        # replacing it: the decision owed is still *accept these results*
        workspace = done(tmp_path, TASK)
        configured(workspace, tmp_path / "store")

        assert "waiting to be accepted" in ready(workspace).summary


class TestNotPublishing:
    def test_a_signoff_that_was_not_asked_publishes_nothing(
        self, tmp_path: Path
    ) -> None:
        workspace = done(tmp_path, TASK)
        store = tmp_path / "store"
        configured(workspace, store)

        result = sign(workspace)

        assert result.published is None
        assert not store.exists()

    def test_but_it_says_a_store_is_sitting_there(self, tmp_path: Path) -> None:
        # **the last moment anybody is looking.** The timer comes down and a
        # signed run never tends again, so a store configured and unwritten
        # either says so here or is never mentioned
        workspace = done(tmp_path, TASK)
        store = tmp_path / "store"
        configured(workspace, store)

        result = sign(workspace)

        assert result.unpublished is not None
        assert str(store) in result.unpublished
        assert "--publish" in result.unpublished

    def test_and_says_nothing_where_no_store_is_configured(
        self, tmp_path: Path
    ) -> None:
        result = sign(done(tmp_path, TASK))

        assert result.unpublished is None
        assert result.published is None

    def test_publish_with_nowhere_to_publish_says_so(self, tmp_path: Path) -> None:
        # **it used to succeed in silence.** `--publish` with no store resolved
        # published nothing *and* suppressed the line that would have mentioned
        # a store, on the grounds that the operator had already decided -- so
        # the signoff disarmed and said nothing at all
        workspace = done(tmp_path, TASK)

        result = sign(workspace, publish=True)

        assert result.signature is not None
        assert result.published is None
        assert any("--publish was given" in one for one in result.warnings)
        assert any("log_store" in one for one in result.warnings)

    def test_a_partial_publication_names_what_did_not_land(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # **it raised, and the caller reported *nothing was published* about a
        # store already holding the rest.** The copies are sequential and
        # nothing wraps them, so the count is what the signature covers and the
        # failures are what somebody has to go and look at — neither is
        # recoverable from the other
        workspace = done(tmp_path, TASK, OTHER)
        configured(workspace, tmp_path / "store")
        flaky_copy(monkeypatch)

        result = sign(workspace, publish=True)

        assert result.published is not None
        assert result.published.count == 1
        assert len(result.published.failed) == 1
        assert any("1 of 2 logs reached" in one for one in result.warnings)

    def test_and_journals_the_half_that_did(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # it journalled nothing at all, so what had actually landed in a shared
        # store existed in no record anywhere
        workspace = done(tmp_path, TASK, OTHER)
        configured(workspace, tmp_path / "store")
        flaky_copy(monkeypatch)

        sign(workspace, publish=True)

        event = published_event(workspace)
        assert event is not None
        assert event["logs"] == 1
        assert event["failed"] == 1

    def test_a_store_that_will_not_take_them_leaves_the_signature_standing(
        self, tmp_path: Path
    ) -> None:
        # **curation's rule exactly.** The signature is the operator's act, and a
        # filesystem that would not cooperate must not unmake a decision they
        # already made -- so it warns where a failed move warns, and it happens
        # after the `SIGNOFF` event so there is nothing to unmake
        workspace = done(tmp_path, TASK)
        blocked = tmp_path / "store"
        blocked.write_text("not a directory", encoding="utf-8")
        configured(workspace, blocked)

        result = sign(workspace, publish=True)

        assert result.signature is not None
        assert result.published is None
        assert any("nothing was published" in one for one in result.warnings)
