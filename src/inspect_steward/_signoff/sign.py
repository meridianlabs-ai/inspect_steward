"""`signoff` — the attestation, and the end of the run.

Steward can compute that no anomaly is open. Only an operator can say **I accept these results**, and conflating those is how a run ends up looking certified because a machine ran out of things to flag (workflow.md §13). So this verb records who, when, the manifest digest it covered, and the exceptions accepted by name — and then stops the run: it curates the superseded attempts out of `logs/` and takes the timer down.

**It runs a real turn rather than a preview, and holds the claim across both.** Three things follow from that and none of them would from a `status`. The artifacts an operator is about to attest to are current at the moment they sign — `status.md`, `anomalies.md`, and any acceptance ruling that landed since the last tend, whose status flip is what makes the logs on disk agree with the decision. The gate judges an executed turn rather than a projection of one. And curation gets the still directory it needs, because the tend that could have spawned a worker into it is the same tend the claim is being held for. This is `launch`'s composition read backwards — capture, gate, commit, tend at one end; tend, gate, curate, sign at the other — and the claim spans it for the same reason.

**It is an attestation, not access control.** What is the operator's is the *decision*, never the keystroke: an agent that notices a run is ready, tells them, and carries out their answer is doing its job, and it records their name in `by` exactly as `rule` does for a ruling it is relaying. So this records the signer rather than gating the caller, and a signature nobody asked for is visible rather than prevented — the bargain a commit author line already makes.

**Signing does not commit the journal**, and that stays the operator's job (workflow.md §18 q4). What this verb owes instead is that at the moment it returns, the record is complete and quiescent — nothing further will be appended without somebody asking for it — so a commit taken any time afterwards captures the same thing. It says so on the way out.
"""

from dataclasses import dataclass, field
from typing import cast

from inspect_ai._util.file import basename

from .._evalset.logkey import log_key
from .._evalset.manifest import ManifestError, read_manifest
from .._evalset.observe import UnreadableLog
from .._notify import (
    NARROW,
    Block,
    Kind,
    Post,
    Table,
    Text,
    channel_apprise,
    establish_channel,
    send_post,
)
from .._scan import finalize_scan, merged_scanners, scan_dir_location, scan_findings
from .._store import Published, StoreError, open_store, store_location
from .._tend import TendError, TendResult, tend
from .._tend.anomalies_md import outcomes_grid
from .._tend.coverage import Coverage
from .._tend.table import plain_table
from .._tend.turn import SCAN_FOLD_RESTORED, scan_coverage
from .._timer import TimerError, disarm, disarm_agent
from .._workspace import (
    ACTION,
    SIGNOFF,
    Claim,
    Directives,
    DirectivesError,
    Held,
    JournalEvent,
    Signature,
    Workspace,
    acquire,
    append_event,
    read_directives,
    read_journal,
    read_signoff,
    resolve_log_store,
)
from .curate import Curated, curate, plan
from .gate import STANDING, UNFINALIZED, UNSIGNED, Blocker, check

PUBLISHED = "published"
"""The `ACTION` a publication is recorded under, and the workspace's provenance record.

Its `written` list is what makes withdrawal answerable: *this project put these logs in this store*. Accumulating, since a publication stands until the log is withdrawn (`WITHDRAWN`). Folded by `_publications`.
"""

WITHDRAWN = "withdrawn"
"""The `ACTION` a withdrawal is recorded under, for the logs a store was seen not to hold any more.

The other half of the provenance record: `PUBLISHED` says a log of this workspace went into a store, and this says it is no longer there. It names two lists, and each is what the store reported for that log (`_store.Withdrawn`): `logs`, which this signoff took out, and `absent`, which the store was found not to hold. Folded together by `_publications`, the two actions are the publication ledger: what this workspace still has in each store. A log the store could not be asked about, or still holds, is in neither list, so it stays on the ledger and the next signoff owes it again.
"""

CURATED = "curated"
"""The `ACTION` one signoff's curation is recorded under (`_journal_curated`)."""

WITHDRAWN_APART = "withdrawn_apart"
"""The field a `CURATED` event carries to say that it records moves only, and that any withdrawal of the logs it names has a `WITHDRAWN` event of its own.

A presence flag, read by `_publications`. A journal can hold `CURATED` events from before withdrawals were journalled: signoff then withdrew the published logs its curation had just moved, in the same pass, and recorded only a withdrawal the store refused (`WITHDRAWALS`). Such an event has no flag and is read as having withdrawn the logs it names. An event with the flag withdrew nothing by itself.
"""

WITHDRAWALS = "withdrawals"
"""The `ACTION` an unpaid withdrawal was recorded under before withdrawals were journalled. Read, never written.

A snapshot per store: the newest event for a store named every log still owed to it, and an empty list was the debt cleared. `_publications` reads these so that a log an unflagged `CURATED` event would count as withdrawn stays on the ledger while its removal was still owed.
"""


class SignoffError(Exception):
    """A signoff could not be completed.

    A message for an operator, never a traceback. A refusal at the gate is **not** one of these — that is an outcome with its blockers attached, and the blockers are the whole point of it.
    """


@dataclass(frozen=True)
class Signoff:
    """What a signoff did, or what it stopped short of doing."""

    turn: TendResult
    """The turn it judged, and the one whose artifacts it signed over."""

    blockers: list[Blocker] = field(default_factory=list[Blocker])
    """Why it refused, all of them. Empty on a signature."""

    signature: Signature | None = None
    """What was recorded, or `None` where the gate refused. The one field that says whether anything happened."""

    curated: Curated | None = None
    """The superseded attempts moved out of `logs/`, or `None` where nothing was signed."""

    disarmed: str | None = None
    """The tend timer's scheduler taken down, or `None` where nothing was armed."""

    disarmed_agent: str | None = None
    """The agent collect's scheduler taken down, or `None` where nothing was scheduled. Separate from `disarmed` because the two are armed and removed independently."""

    warnings: list[str] = field(default_factory=list[str])
    """Things worth telling the signer that are not refusals — a paused run, journal damage, a log that would not read, a move that failed."""

    published: Published | None = None
    """What `--publish` put into the log store, or `None` where nothing was asked for or nothing was signed."""

    withdrawn: int = 0
    """Logs this signoff took back out of a log store because they are no longer results. Counted from what each store reported, and possible on a refusal: a signoff that finds the run already signed still pays a withdrawal an earlier one could not make."""

    unpublished: str | None = None
    """Why a store this workspace configures holds nothing from this signature, or `None`.

    **Not a warning, because nothing went wrong** — publication is a decision, and declining to make one is a legitimate outcome rather than a failure. What it is is the last moment anybody is looking: the timer is coming down and the run will never tend again, so a store sitting configured and unpublished has to say so here or say so nowhere.
    """

    unverified: str | None = None
    """Why a recorded signature could not be checked against what the terminal fold revealed, or `None` where it was.

    **The third outcome, and the two it is not.** A refusal has no signature; a success has one and every act that follows it. This has the signature — it is in the journal, and nothing about a turn that would not run is evidence about the run — and stops short of the acts that assume it was verified: the timer stays armed so the next turn asks the question, and the caller reports the run as unfinished rather than signed.
    """


def signoff(
    workspace: Workspace,
    *,
    by: str,
    note: str | None = None,
    again: bool = False,
    publish: bool = False,
    break_stale: bool = True,
) -> Signoff | Held:
    """Attest that these results are accepted, and end the run.

    Args:
        workspace: The workspace to sign.
        by: Who is signing. Free text — a name on a document, never a role.
        note: What they want said about it, or `None`. Optional by design: the account of every decision is already in the journal, and a required field here collects *results look good* at scale.
        again: Record a second signature over a run whose first one still stands. The only blocker with an override, because it is the only one that is not about the run.
        publish: Put the signed logs into the configured log store, so another project can reuse them without running the task. **Defaults to off and has no configured default that could turn it on**: exporting somebody's results into a shared cache is a decision an operator makes, once, out loud — so what a `_steward.yaml` key would buy here is publication nobody was asked about, which is the one thing this must not do.
        break_stale: Kill a wedged claim holder and take the claim from it.

    Returns:
        What the signoff did, or a `Held` naming the holder that would not give up the claim. A `Signoff` with no `signature` is the gate refusing, which is an answer rather than a failure.

    Raises:
        SignoffError: The turn could not be run, or the timer would not come down.
        ManifestError: What is committed is not a manifest.
    """
    if not by.strip():
        # **caught here rather than left to the record.** `required=True` at the
        # CLI means *present*, not *non-empty*, and `read_signoff` discards a
        # signature with nobody behind it -- so an empty name signed, curated,
        # disarmed the timer, printed a success, and left a run with no
        # attestation at all and nothing left to notice
        raise SignoffError(
            "--by needs the name of whoever accepted these results; a "
            "signature with nobody behind it is not an attestation"
        )
    outcome = acquire(workspace.claim, command="signoff", break_stale=break_stale)
    if isinstance(outcome, Held):
        return outcome

    with outcome as claim:
        return _signoff(
            workspace, claim, by=by, note=note, again=again, publish=publish
        )


def _signoff(
    workspace: Workspace,
    claim: Claim,
    *,
    by: str,
    note: str | None,
    again: bool,
    publish: bool,
) -> Signoff:
    """The signoff itself, with the claim in hand for the whole of it."""
    try:
        result = tend(workspace, claim=claim)
    except TendError as ex:
        raise SignoffError(
            f"the run could not be tended, so there is nothing to attest to: {ex}"
        ) from ex
    if not isinstance(result, TendResult):  # pragma: no cover - claim is in hand
        raise SignoffError("the run claim was given up mid-signoff")

    blockers = [
        blocker
        for blocker in check(result, result.signature)
        if not (again and blocker.kind == STANDING)
    ]
    warnings = _warnings(result)
    if blockers:
        if [blocker.kind for blocker in blockers] == [STANDING]:
            # **a withdrawal an earlier signoff could not make is owed by this
            # one, though it signs nothing.** The run is signed and nothing has
            # changed since, so its results are the ones the signature covers
            # and what the ledger holds beyond them is exactly what was owed
            # when that signature was recorded. Taking a replaced log out of a
            # store needs no second signature: it is not a decision about the
            # results (`_withdraw`). Under any other blocker the run is not in
            # a state whose results are settled, and nothing is touched
            return Signoff(
                turn=result,
                blockers=blockers,
                withdrawn=_withdraw(workspace, result, warnings),
                warnings=warnings,
            )
        return Signoff(turn=result, blockers=blockers, warnings=warnings)

    # **the moves come first, so the counts the signature records are facts.**
    # A number written before the act it describes is a number that can be
    # wrong, and this one is going into the record that cannot be rebuilt
    #
    # the plan is drawn over the observation the turn read before it acted, so
    # an orphan's log the turn itself then archived is still listed there and
    # is no longer in the directory to move
    assert result.observed is not None
    already = set(result.archived_from)
    superseded = [log for log in plan(result.observed) if log.location not in already]
    curated = curate(superseded, result.log_dir or str(workspace.logs))
    warnings.extend(curated.failures)
    _journal_curated(workspace, curated)

    # **the terminal half of the scan bracket, here and only here.** Every tend
    # folds with `complete=False`, which deliberately prunes nothing and cleans
    # nothing while a sibling worker might still be recording; this is the one
    # moment the run is quiescent and single-writer, so it is the only moment
    # the prune is honest. It runs *after* curation because the prune keeps a
    # row for as long as its sample is in any log in the directory: the logs
    # curation moved are gone, so the rows that go are those of samples no
    # log left behind still holds. The logs that stay beside the results (a
    # dynamic task's, and a superseded attempt kept with one) keep their rows,
    # which is why the coverage below is counted over the run's results and
    # never over every row (`_scan.summary`, execution.md §4.3)
    #
    # **and it refuses rather than warns**, on `FAILED`'s reasoning and not on
    # `curate`'s: a move that did not happen leaves a tidy-up undone, while a
    # fold that did not happen leaves rows uncompacted — so what the census
    # reported, what the gate judged, and what the signature is about to say
    # was flagged are all over a scan this run has not finished reading. The
    # same goes for folded rows that will not read back to be counted. It is
    # ahead of the `SIGNOFF` event, so nothing is unmade by stopping here
    unfinalized, covered = _finalize_scan(workspace, result)
    if unfinalized:
        return Signoff(
            turn=result, blockers=[unfinalized], curated=curated, warnings=warnings
        )

    # **every caveat, not only the ruled ones.** `anomalies.md` admits an
    # acknowledgment whose subject left a mark on the results exactly as it
    # admits a ruling, so a signature drawn from the accepted windows alone
    # would report "no accepted exceptions" over a run whose own caveat list
    # names a stalled task somebody disposed of. One definition of a caveat,
    # and the signature counts what it counts
    exceptions = sorted({caveat.subject for caveat in result.caveats})
    # **and the coverage shortfall, which is a caveat nobody declared.** Every
    # other exception here was decided by an operator and carries their reasoning;
    # this one is decided by the flag that got past the gate, and it has to
    # reach the record for the same reason the others do -- a signature reading
    # "no accepted exceptions" over a run whose scanners saw none of it is the
    # sentence this whole verb exists to make impossible
    if uncovered := _uncovered_exception(covered):
        exceptions = sorted({*exceptions, uncovered})
    append_event(
        workspace.journal,
        SIGNOFF,
        by=by,
        note=note or "",
        digest=result.manifest_digest or "",
        tasks=result.summary.tasks,
        accepted=len(result.summary.accepted),
        exceptions=exceptions,
        curated=len(curated.moved),
    )
    signature = Signature(
        by=by,
        note=note or "",
        ts=_recorded(workspace),
        digest=result.manifest_digest or "",
        exceptions=tuple(exceptions),
    )

    store = _store_location(workspace)

    # **a second turn, and it is what makes the artifacts true.** The turn
    # above ran before the signature existed, so everything it wrote and
    # propagated -- `status.md`, `anomalies.md`, the observation -- says the run
    # is finished and waiting to be accepted. Nothing would ever correct that:
    # the disarm below is the last act, and a signed run never tends again. So
    # the record is re-rendered and re-synced now that the journal holds the
    # signature, and it posts nothing on its own (`notify._kind` returns None
    # for a signed run), which leaves the terminal message this verb's to send
    signed, ran, stale = _rerender(workspace, claim, result)
    warnings.extend(stale)

    # **and it is the turn that can find out the signature no longer holds.**
    # Everything between the gate and here can put something in front of the
    # run that the gate never saw — the terminal finalize above folds rows for
    # the first time if every earlier fold failed, and what comes out is a
    # window nobody has ruled on, or a parquet nobody can read. Reporting
    # success over either would be the worst of both: a signature in the
    # journal, a hole with no name on it, a disarmed timer, and nothing left to
    # notice. So the gate is asked again, over the state this turn read. The
    # sentence says only what is known here, that the turn after the signature
    # met the blockers listed with it: it does not say which act caused them
    if ran and (revealed := _revealed(signed)):
        return Signoff(
            turn=signed,
            blockers=[
                Blocker(
                    kind=UNSIGNED,
                    summary=(
                        "the signature was recorded, and the turn that ran "
                        "after it found something in front of this run that "
                        "the gate had not seen"
                    ),
                    remedy=(
                        "answer what is named below, then "
                        "`steward signoff --by NAME --again`"
                    ),
                ),
                *revealed,
            ],
            curated=curated,
            unpublished=_withheld(store, publish),
            warnings=warnings,
        )

    # **and where that turn could not run, the timer is what stays behind.**
    # The check above is the only thing that ever looks at what the finalize
    # compacted, so a turn that raised leaves the question open rather than
    # answered — and the one act that makes an open question discoverable is
    # the tend that would ask it again. Taking the timer down here is what
    # would turn *unverified* into *unnoticeable*, so it is not taken down, and
    # the signature stands: it is in the journal, and a turn that would not run
    # is not evidence about the run (`_rerender`)
    if not ran and scanned(result):
        return Signoff(
            turn=signed,
            signature=signature,
            curated=curated,
            unpublished=_withheld(store, publish),
            warnings=warnings,
            unverified=(
                "the scan results were folded and then nothing could re-read "
                "them, so whether anything was flagged is unsettled — the "
                "signature is recorded and the timer is deliberately still "
                "armed, so the next turn asks the question this one could not"
            ),
        )

    # **publication is last of the acts that leave this project, and it is
    # *behind* the two returns above rather than beside the signature.** What a
    # store row claims is that a result may be reused sight-unseen, which is
    # exactly the claim the terminal fold can still overturn: it folds rows for
    # the first time if every earlier fold failed, and what comes out is a
    # window nobody has ruled on. Publishing before that check exported results
    # into a shared cache and *then* told the operator nothing had been signed
    # -- the failure §5.5 exists to prevent, arriving through the one door left
    # open. So nothing reaches the store until the run is signed and verified
    published = _publish(workspace, result, store, publish, warnings)
    withdrawn = _withdraw(workspace, result, warnings)
    unpublished = _unpublished(store, publish, published, warnings)

    # **after the signature, and it raises where a failed move does not.** A
    # move that did not happen leaves a tidy-up undone; a timer that stayed
    # armed leaves a signed run spending money against an explicit instruction,
    # every ten minutes, with nobody expecting it to
    try:
        disarmed = disarm(workspace)
    except (TimerError, OSError) as ex:
        raise SignoffError(
            f"the run was signed, and its timer could not be taken down: {ex} — "
            f"it is still tending, so remove it with `steward timer disarm`"
        ) from ex

    # the agent's own recurring collect comes down too -- a signed run has
    # nothing left for the agent to look at, so a schedule left firing spends
    # its harness's budget every interval against the same explicit instruction
    try:
        disarmed_agent = disarm_agent(workspace)
    except (TimerError, OSError) as ex:
        raise SignoffError(
            f"the run was signed and its timer taken down, but the agent's "
            f"scheduled collect could not be removed: {ex} — it is still "
            f"collecting, so remove it with `steward schedule disarm`"
        ) from ex

    _post(workspace, signed, signature)
    return Signoff(
        turn=signed,
        signature=signature,
        curated=curated,
        published=published,
        withdrawn=withdrawn,
        unpublished=unpublished,
        disarmed=disarmed,
        disarmed_agent=disarmed_agent,
        warnings=warnings,
    )


def _revealed(signed: TendResult) -> list[Blocker]:
    """What the post-signature turn found that the gate never saw.

    **The whole gate rather than the signature's own predicate.** `signed_off` catches a window that opened after the signature and nothing else, and the finalize's other product is a compacted parquet that will not read — which leaves the signature standing, the run reading signed, and an `UNREAD` blocker nobody is ever shown. One reason a run cannot be signed is every reason, here as at the gate itself.

    `STANDING` is dropped because it is this path's success signal rather than a blocker: the run *is* signed and nothing has changed since, which is precisely what was wanted.
    """
    return [
        blocker
        for blocker in check(signed, signed.signature)
        if blocker.kind != STANDING
    ]


def _rerender(
    workspace: Workspace, claim: Claim, before: TendResult
) -> tuple[TendResult, bool, list[str]]:
    """One more turn, so the durable record says what was just decided — and the truth about whether it landed.

    Never at the cost of the signature: it has already landed in the journal, which is the record nothing can rebuild, and a turn that will not run leaves the artifacts stale rather than the attestation undone. So a failure here does not raise.

    **But it is said out loud, and reported rather than inferred.** This was swallowed entirely, and the two acts after it — the disarm, and a success message — then left a run whose only durable snapshot said *finished, waiting to be accepted* forever, with no timer to ever correct it and nothing said to the operator who had just signed. A turn that raises is not the only way to end up there: `_write_rendered` swallows an `OSError` by design, so a turn that returns perfectly well proves nothing about the files. Nor does the files' *existence* — a stale `anomalies.md` from an earlier turn is a file, and a caveat list a signature does not match is worse than an absent one. So the turn now says which documents it actually wrote (`TendResult.rendered`), and anything not in that list is named with the command that repairs it.

    **Whether it ran is returned rather than inferred, and the caller cannot do without it.** `before` is the turn that ran *before* the signature existed, so it reads unsigned — and a caller testing the returned turn for the signature would take a second turn that merely failed to run as a signature that was invalidated: it would report `UNSIGNED` over an attestation sitting in the journal, leave the timer armed, and tell the operator nothing was signed. There is no state of the run that distinguishes those two, because the difference is not about the run at all.

    Args:
        workspace: The workspace, whose files this rewrites.
        claim: The claim already in hand, so the turn does not go looking for one.
        before: The turn the gate judged, returned unchanged if this one cannot run.

    Returns:
        The turn that saw the signature — or `before` — whether that turn is the post-signature one, and a warning for every artifact that did not catch up.
    """
    warnings: list[str] = []
    try:
        after = tend(workspace, claim=claim)
    except Exception as ex:
        warnings.append(f"the final turn could not run: {ex}")
        after = None
    ran = isinstance(after, TendResult)
    if not isinstance(after, TendResult):
        # a turn that did not run wrote nothing, and `before`'s own record is of
        # the pre-signature write -- so the check has to be over this turn alone
        rendered, after = set[str](), before
    else:
        rendered = set(after.rendered)
    for path in (workspace.status, workspace.anomalies, workspace.analysis):
        if path.name not in rendered:
            warnings.append(
                f"the signature is recorded, but {path.name} could not be "
                f"rewritten — what is on disk still describes this run as "
                f"unsigned, and `steward tend` is what brings it up to date"
            )
    return after, ran, warnings


def _warnings(result: TendResult) -> list[str]:
    """What the signer should be told and is not being refused over.

    **Journal damage is here rather than in the gate, and it is counted rather than described.** The operator is being asked to attest to a record, so they are told what of it could not be read — and refusing over it would make a damaged line, which nothing can repair mechanically, into a run nobody may ever sign.
    """
    warnings: list[str] = []
    if result.summary.paused:
        warnings.append(
            "this run is paused — signing accepts it as it stands rather than resuming it"
        )
    if damage := len(result.journal_damage):
        warnings.append(
            f"{damage} journal line{'s' if damage != 1 else ''} could not be "
            f"read, so this signature covers a record with holes in it"
        )
    if result.fold_failing:
        # a warning rather than a refusal, on the journal damage's grounds: a
        # store that will not accept a write is not something the signer can
        # repair by ruling on anything. What they are owed is knowing that the
        # scan results this signature covers may be behind the run
        warnings.append(
            f"the scan results have not folded since {result.fold_failing}, so "
            f"any sample flagged after then is not in what you are signing"
        )
    # an unreadable log is **not** here: it is a hole nobody has sized, so the
    # gate refuses over it until somebody names it (`gate.UNREAD`), and once
    # named it is a caveat rather than a warning. Saying it in both places would
    # tell the signer twice about the one thing they have already answered
    return warnings


def _journal_curated(workspace: Workspace, curated: Curated) -> None:
    """Record every log this signoff moved, as one counted action.

    One event rather than one per log, unlike the tend's own archiving: a tend archives an orphan when it meets one, and a reader wants that beside the turn it happened in. Curation is a batch by construction — it is the one moment "superseded" is unambiguous — and *what this signature covered* is one fact, so it is written once with the whole list inside it (workflow.md §13.1, *Signoff reports what it moved*).

    Never raises over an empty pass: a run whose every task ran once has nothing to curate, and a `curated: 0` line in the history is noise about something that did not happen.
    """
    if not curated.moved:
        return
    append_event(
        workspace.journal,
        ACTION,
        action=CURATED,
        logs=[
            {"from": log.location, "to": destination, "task": log.identifier}
            for log, destination in curated.moved
        ],
        **{WITHDRAWN_APART: True},
    )


def _store_location(workspace: Workspace) -> str | None:
    """The log store this workspace configures, or `None`.

    **Re-resolved here rather than read back off the committed manifest**, and the two questions are genuinely different. What a launch recorded is *which store this run read from*, months ago on whatever machine ran it; what publication needs is *where this machine's store is now*, and an operator is standing here to have gotten that wrong in front of. The resolution is the ordinary one — the file, then the variable — minus the flag, because there is no `--log-store` on this verb.

    **Resolved to a location rather than left as the setting**, which matters here more than anywhere: this is the identity a warning names, the journal records, and the publication ledger is keyed on (`_publications`). A relative `log_store` that stayed relative would be a different store to a signoff typed in a subdirectory than to the launch that read it — and a ledger keyed on the setting rather than the place would then take one store's logs for another's.
    """
    directives = _directives(workspace)
    location = resolve_log_store(directives) if directives is not None else None
    return store_location(location, workspace.root) if location is not None else None


def _publish(
    workspace: Workspace,
    result: TendResult,
    location: str | None,
    publish: bool,
    warnings: list[str],
) -> Published | None:
    """Put the signed logs into the store.

    **What is published is the run's results and no other log in the directory** (`ObservedTasks.results`: the current log of each counted task). The observation in hand was read before curation, and it holds logs that are not results. An **orphan** has a current log, `plan` archives every one of its attempts including that one, and a signature does not cover any of them; publishing it would export a result the attestation excludes, from a path that is no longer there. A **dynamic task's** log stays in the directory and is not a result either: a store answers by task identifier, and a dynamic task's identifier belongs to the one eval that ran it. Curation never moves a result, so every log in this set is still where the observation read it.

    **Including the tasks carrying accepted exceptions.** A signature is a signature: two samples accepted as errored is a legitimate result with a caveat, and the caveat lives in this project's `anomalies.md` and travels nowhere. That is a hole, it is accepted knowingly, and the alternative — withholding results an operator explicitly accepted — makes the store lie in the other direction about what a project produced.

    **What actually reached the store is journalled by name, and that record is what `_withdraw` reads.** A count is enough to report a publication and is not enough to undo one: withdrawal has to know *which store holds which log because this project put it there*, and nothing else in the workspace can answer that afterwards. So the event carries `written` — the logs this call itself wrote, which for a directory store excludes any that were already present under their own name and therefore belong to whoever produced them.

    Args:
        workspace: The workspace, for the journal.
        result: The turn that was signed, for the logs it observed.
        location: The store, or `None` where none is configured.
        publish: Whether publication was asked for. **Publication only** — withdrawal is not this flag's to authorise and does not pass through here.
        warnings: Accumulated warnings, appended to in place.

    Returns:
        What was published, or `None` where publication was not asked for or failed.
    """
    if location is None or not publish:
        return None
    assert result.observed is not None
    try:
        store = open_store(location, root=workspace.root)
        published = store.publish([log.location for log in result.observed.results])
    except StoreError as ex:
        warnings.append(f"nothing was published to {location}: {ex}")
        return None
    append_event(
        workspace.journal,
        ACTION,
        action=PUBLISHED,
        store=location,
        kind=published.kind,
        logs=published.count,
        failed=len(published.failed),
        written=sorted(published.written),
    )
    _partial(location, published, warnings)
    return published


def _withdraw(workspace: Workspace, result: TendResult, warnings: list[str]) -> int:
    """Take back out of each store every log this project has there that is not one of the run's results.

    **What is owed is the publication ledger less the run's results, and nothing else decides it.** A store row claims a result may be reused, so a log this workspace published is owed a withdrawal from the moment it stops being a result. The ledger (`_publications`) says what this workspace still has in each store, and the turn says what the results are (`ObservedTasks.results`). Where the log is now, and what moved it, do not enter into it: a superseded attempt this signoff's curation has just archived, one an earlier signoff archived before it was refused, one kept in the directory beside a dynamic task's log, a log a tend archived because its task left the definition, and a log that no longer reads are all owed alike. A log that is a result again is not owed, however long ago its withdrawal was first attempted.

    **A ledger entry and a result are the same log when they have the same file name** (`log_key`), which is what a directory store matches on and what survives the log directory being reached by another path. Comparing whole locations would take every published log for a departed one after a workspace was moved, and withdraw the results themselves.

    **Not `--publish`'s to authorise.** The two acts are not the same permission: publication *exports* this project's results, which is why it is prompted and never automatic; withdrawal removes a row this project itself wrote, for a log it has replaced, and exports nothing. A project that published last month and this month replaces that attempt without the flag would otherwise leave the store serving the log it had just replaced.

    **And it is withdrawn from the store that holds it, which is not the same as the store configured today.** Withdrawing from whatever `log_store` currently says fails in two directions. Repointing a workspace from A to B would leave the row in A untouched forever, because nothing would ever ask A about it again. And a directory store matches on the log's own filename, so a project that **reused** a log from a shared store and later replaced that attempt would move the *producer's* copy into `withdrawn/`, ending reuse of it for everybody, over a log it had never published. So each store on the ledger is asked only about its own entries.

    **What the store reported is journalled (`WITHDRAWN`), log by log, and nothing else is.** A log the store says it took out, and a log a store that is there says it does not hold, both come off the ledger, each under its own name in the event (`_store.Withdrawn`). That record is what makes a withdrawal happen once: without it the log would be withdrawn again at every later signoff, by filename, from a store where that name may by then be another project's copy. **A log the store still holds, or a store that could not be found or opened, is journalled nowhere**: the log is still on the ledger and still not a result, so the next `steward signoff` owes it again and tries again — with or without `--again`, since a signoff that finds the run already signed pays what is owed before it says so (`_signoff`).

    **The journal is the provenance record and it needs no publisher field**, because it is this workspace's journal: anything in it was written here.

    **Withdrawal is skipped where nothing is owed**, which is the common case and not only an optimisation: upstream's removal narrates itself to flow's own console whatever it is told about verbosity, so calling it over an empty list would print another tool's voice through the middle of a signoff that cleared no rows. It also means a store this project has finished with is never reopened, and a signoff owing nothing touches no store at all.

    Args:
        workspace: The workspace, for the ledger and the journal.
        result: The turn that was signed, for the run's results.
        warnings: Accumulated warnings, appended to in place.

    Returns:
        How many logs were taken out of a store.
    """
    assert result.observed is not None
    results = {log_key(log.location) for log in result.observed.results}
    ledger = _publications(read_journal(workspace.journal).events)
    taken = 0
    for store in sorted(ledger):
        owed = sorted(log for log in ledger[store] if log_key(log) not in results)
        if not owed:
            continue
        try:
            outcome = open_store(store, root=workspace.root).withdraw(owed)
        except StoreError as ex:
            warnings.append(
                f"{_logs(len(owed))} that {'is' if len(owed) == 1 else 'are'} "
                f"no longer {'a result' if len(owed) == 1 else 'results'} "
                f"could not be withdrawn from {store}: {ex}. {_STILL_OWED}"
            )
            continue
        if outcome.removed or outcome.absent:
            append_event(
                workspace.journal,
                ACTION,
                action=WITHDRAWN,
                store=store,
                logs=sorted(outcome.removed),
                absent=sorted(outcome.absent),
            )
            taken += len(outcome.removed)
        if outcome.failed:
            location, why = outcome.failed[0]
            more = len(outcome.failed) - 1
            warnings.append(
                f"{len(outcome.failed)} of {_logs(len(owed))} that are no longer "
                f"results could not be withdrawn from {store}: "
                f"{basename(location)} ({why})"
                f"{f' and {more} more' if more else ''}. {_STILL_OWED}"
            )
    return taken


_STILL_OWED = (
    "Until it is done, that store can hand out a result this project has "
    "replaced. What was not withdrawn stays on this workspace's record of "
    "what it has published, and the next `steward signoff` tries again, with "
    "or without `--again`. A store that is not at that path any more has to "
    "be reachable there for that to work: mount it, or link the path to where "
    "the store now is"
)
"""What a warning about a withdrawal that did not happen says after its cause: what it costs, that it is retried and by what, and the one thing a retry cannot do for itself."""


def _logs(count: int) -> str:
    """`1 log` or `N logs`."""
    return f"{count} log{'' if count == 1 else 's'}"


def _publications(events: list[JournalEvent]) -> dict[str, set[str]]:
    """The publication ledger: which logs this workspace has in which store, folded over every signoff.

    **Accumulating rather than newest-wins.** Publications and withdrawals are *events*, replayed in file order: a log published two signoffs ago is still in the store two signoffs later, until a `WITHDRAWN` event names it (as taken out, or as found absent), and a later publication of the same log puts it back. Reading only the newest event would forget every log but the last batch, and forgetting a publication means declining to withdraw it.

    **A journal from before withdrawals were journalled is read by what signoff did then.** It withdrew the published logs its curation had just moved and recorded nothing for a withdrawal that worked, so a `CURATED` event without the `WITHDRAWN_APART` flag takes the logs it moved off every store's ledger. A withdrawal the store refused was recorded as a snapshot of what that store was still owed (`WITHDRAWALS`), so each snapshot puts its logs back on that store's ledger and takes off those of the snapshot before it that it no longer names. Reading such a journal without this would list as published every log that signoff had long since withdrawn, and withdraw each again by file name. What it cannot recover is a signoff of that time that curated and then stopped before it reached the store: its event reads the same as one that withdrew, so a log left in a store that way stays there.

    Args:
        events: Events in file order, as `read_journal` returns them.

    Returns:
        Store location to the logs this workspace wrote there and has not withdrawn, by the location they had in `logs/` when they were published — which is what withdrawal names them by. A store this workspace never published to is absent.
    """
    ledger: dict[str, set[str]] = {}
    unpaid: dict[str, set[str]] = {}
    for event in events:
        if event.type != ACTION:
            continue
        payload = event.payload
        action = payload.get("action")
        if action == CURATED:
            if WITHDRAWN_APART not in payload:
                moved = _moved(payload.get("logs"))
                for store, published in ledger.items():
                    ledger[store] = {
                        log for log in published if log_key(log) not in moved
                    }
            continue
        if action not in (PUBLISHED, WITHDRAWN, WITHDRAWALS):
            continue
        store = payload.get("store")
        logs: object = payload.get("written" if action == PUBLISHED else "logs")
        if not isinstance(store, str) or not isinstance(logs, list):
            # a payload this version does not understand is data, not damage
            continue
        named = _strings(cast(list[object], logs))
        published = ledger.setdefault(store, set())
        if action == PUBLISHED:
            published.update(named)
        elif action == WITHDRAWN:
            published.difference_update(named)
            published.difference_update(_strings(payload.get("absent")))
        else:
            published.difference_update(unpaid.get(store, set()))
            published.update(named)
            unpaid[store] = named
    return ledger


def _strings(logs: object) -> set[str]:
    """The strings in a journalled list, or nothing where the field is not a list (an event written before the field existed, or one this version does not understand)."""
    if not isinstance(logs, list):
        return set()
    return {one for one in cast(list[object], logs) if isinstance(one, str)}


def _moved(logs: object) -> set[str]:
    """The logs a `CURATED` event says its signoff moved out of `logs/`, by file name (`log_key`)."""
    if not isinstance(logs, list):
        # a payload this version does not understand is data, not damage
        return set()
    moved: set[str] = set()
    for one in cast(list[object], logs):
        if isinstance(one, dict):
            location = cast(dict[str, object], one).get("from")
            if isinstance(location, str):
                moved.add(log_key(location))
    return moved


def _partial(location: str, published: Published, warnings: list[str]) -> None:
    """Say so where a publication landed some of its logs and not the rest.

    **The store copies one log at a time and nothing wraps them**, so a batch that stops partway has already put logs somewhere a reader will find them. That used to raise, which meant the caller reported *nothing was published* about a store holding all but the last few — a failure announced as its exact opposite, with no record of what had landed. The count is now what the signature covers and this is the other half of it.
    """
    if not published.failed:
        return
    total = published.count + len(published.failed)
    names = ", ".join(basename(one) for one in published.failed[:3])
    more = f" and {len(published.failed) - 3} more" if len(published.failed) > 3 else ""
    warnings.append(
        f"{published.count} of {total} logs reached {location} — {names}{more} "
        f"did not, and are in this workspace only. Sign again with --publish "
        f"--again once the store will take them"
    )


def _unpublished(
    location: str | None,
    publish: bool,
    published: Published | None,
    warnings: list[str],
) -> str | None:
    """Why a store holds nothing from this signature, when something might have.

    Two different silences, and only one of them is fine.

    **Nobody asked**, which is the ordinary outcome and not a failure: publication is a decision, and declining to make one is an answer. It still gets a line, because this is the last moment anybody is looking — the timer comes down immediately below and a signed run never tends again, so a configured store sitting unwritten says so here or is never mentioned again.

    **Somebody asked and there was nowhere to put it**, which is a failure and used to be silent: `--publish` with no store resolved returned no publication *and* suppressed the line above, on the grounds that the operator had already decided. So a signoff typed with `--publish` succeeded, disarmed, and published nothing, with nothing said. It warns now — and names the likeliest cause, which is a run launched under a one-off `--log-store` that `_steward.yaml` never recorded, since this verb re-resolves the location and has no flag of its own to be told again with.

    Args:
        location: The resolved store, or `None`.
        publish: Whether publication was asked for.
        published: What publication did, or `None` where it did not happen.
        warnings: Accumulated warnings, appended to in place.

    Returns:
        The line for a signoff nobody asked to publish, or `None`.
    """
    if not publish:
        if location is None:
            return None
        return (
            f"a log store is configured at {location} and nothing was published "
            f"to it — publication is a decision, and this signoff was not asked "
            f"to make one. `steward signoff --by NAME --publish --again` records it"
        )
    if location is None:
        warnings.append(
            "--publish was given and no log store is configured, so nothing was "
            "published — set `log_store` in _steward.yaml or STEWARD_LOG_STORE "
            "and sign again with --publish --again. A `--log-store` passed to "
            "one launch is not recorded for this verb to find"
        )
    elif published is None:
        # the store failed and `_publish` has already said so; a second line
        # here would report one failure twice in two different voices
        return None
    return None


def _withheld(location: str | None, publish: bool) -> str | None:
    """Why an unfinished signoff published nothing, whatever it was asked for.

    Both early returns above leave a run that is *not* finished — one with a window the finalize revealed, one with a scan nothing could re-read — and neither is a state to export results from. Saying so is worth a line, because `--publish` was typed and did nothing, and the remedy is the same command that answers the blocker.
    """
    if location is None:
        return None
    if not publish:
        return (
            f"a log store is configured at {location} and nothing was published "
            f"to it — this run is not finished"
        )
    return (
        f"nothing was published to {location}: this run is not finished, and a "
        f"store row claims a result may be reused sight-unseen. Sign again with "
        f"--publish once what is named above is answered"
    )


def _recorded(workspace: Workspace) -> str:
    """When the signature landed, read back from the journal rather than minted here.

    The event's own `ts` is the record; a second clock reading would be a second answer, and the one an operator quotes should be the one in the file.
    """
    try:
        signature = read_signoff(read_journal(workspace.journal).events)
    except OSError:
        return ""
    return signature.ts if signature is not None else ""


def _directives(workspace: Workspace) -> Directives | None:
    """What `_steward.yaml` says, or `None` where it will not parse.

    Both answers are useful to `establish_channel`, and neither is worth raising over on a path whose whole job is announcing something that already happened.
    """
    try:
        return read_directives(workspace.directives)
    except (DirectivesError, OSError):
        return None


def _post(workspace: Workspace, result: TendResult, signature: Signature) -> None:
    """Say that the run was accepted, once, terminally.

    **Sent by the verb rather than by a tend**, because signoff disarms the timer: a run that has just been signed never tends again, so a turn-driven post would be a message nothing is left to send. Never raises — a channel that would not take the news must not unmake a signature that already happened.
    """
    try:
        if establish_channel(workspace, _directives(workspace)) is None:
            return
        if (instance := channel_apprise()) is None:
            return
        exceptions = (
            f"{len(signature.exceptions)} accepted exception"
            f"{'s' if len(signature.exceptions) != 1 else ''}"
            if signature.exceptions
            else "no exceptions"
        )
        # the note, then what was signed over by task — at the one phone width
        # every post now reads at
        blocks: list[Block] = []
        if signature.note:
            blocks.append(Text((signature.note,)))
        header, rows = outcomes_grid(
            result.dispositions.outcomes, result.progress, width=NARROW
        )
        if rows:
            blocks.append(Table(tuple(plain_table(header, rows)), heading="anomalies"))
        send_post(
            instance,
            Post(
                kind=Kind.SIGNED_OFF,
                glyph=result.verdict.value,
                workspace=workspace.root.name,
                title=f"signed off by {signature.by} ({exceptions})",
                blocks=tuple(blocks),
            ),
            workspace.log,
        )
    except Exception:
        return


def _finalize_scan(
    workspace: Workspace, result: TendResult
) -> tuple[Blocker | None, Coverage | None]:
    """Compact the last of the scan rows and mark the scan complete, or refuse — then count what the scanners reached.

    **A finalize that succeeded closes the fold episode, and it has to.** The episode keeps a mid-run `sync(complete=False)` running every turn until one works (`_tend.turn._findings`), which is exactly right until this call lands — after it, the buffer has been cleaned and the summary rebuilt from the rows, and one more mid-run fold would overwrite that summary with `complete=false` and the counts of a buffer that is no longer there. `_rerender`'s turn is the one that would do it, so the edge is journalled here rather than after it. A finalize that *failed* deliberately leaves the episode open: nothing was cleaned, the rows are still owed, and the next turn should go on trying.

    **What the finalize could not do is a refusal and not a warning.** It was a warning on `_rerender`'s reasoning — a filesystem that will not cooperate must not unmake a decision an operator made — and that reasoning does not reach this call, which happens *before* the `SIGNOFF` event and so unmakes nothing by stopping. What it costs is not tidiness: rows that were never compacted are rows the census never read, so a signature taken over them says *nothing was flagged* about samples nothing has looked at. The refusal says which results file is in the way where one is (`_unfolded`), because running it again only helps where the failure was the store's.

    **The *incompleteness* the finalize reports is deliberately not read here**, and the reason is that its two halves already have better homes than a second predicate over a summary file. A scanner that **errored** is a `scanerror:` window, refused by `OPEN_WINDOW` until it is ruled — read off the compacted rows both this verb and the tend share, so the gate and the census cannot come to disagree. A transcript nothing **reached** is a coverage shortfall (`_tend.coverage`), reported on the table and in the note under it and deliberately **not** refused: what would close it is scout's resume over the scan directory, which Steward has no verb for, so a blocker over a scanner added at a re-launch would wedge the run permanently — the same trap the acknowledgeable `scan_incomplete` item was retired for. The operator signing is told the number and decides.

    **Coverage is counted again after the finalize, by the turn's own count** (`_tend.turn.scan_coverage`). The turn's figure was taken before the finalize folded the last buffered rows, so it can be behind. The finalize's own summary is no substitute: it counts every transcript with a row in the scan directory, and rows stay for as long as their sample is in any log in the directory — the samples of a dynamic task, and of a superseded attempt kept with one, are there and are not the run's results. So the count is the one a turn makes: of the sample uuids in the current log of each counted task, how many each scanner answered for, whichever log a row names. Curation has just moved superseded attempts out of the directory, and an earlier signoff may have moved others; a sample a retry reused from one of them is counted all the same, because the count is keyed on the sample and not on the log its row names.

    **A scanner's file that will not read back is a refusal too, unless the gate has already judged that hole.** How many samples that scanner reviewed is then unknown, and the signature must not record a number for it. The turn the gate judged lists every file it could not read (`ObservedTasks.unreadable`), and the gate passed only because each was acknowledged by name; such a file is signed over, and the signature says its results could not be read (`_uncovered_exception`). A file that read for that turn and will not read now is a hole nobody has seen, so nothing is signed. The count is ahead of the `SIGNOFF` event, so stopping unmakes nothing: curation and the finalize are idempotent, and the count does not depend on the logs curation moved, so the signoff run again either counts what this one could not or meets the file at the gate, by name.

    Args:
        workspace: The workspace, whose journal carries the episode's edges.
        result: The turn the signature is being taken over.

    Returns:
        The blocker where the finalize failed or its rows would not read back, and the coverage where both worked. Neither where this run does not scan.
    """
    material = result.scan
    if not scanned(result) or material is None:
        return None, None
    assert result.log_dir is not None and result.scan_id is not None
    assert result.observed is not None
    scan_dir = scan_dir_location(
        log_dir=result.log_dir, scan_id=result.scan_id, scans=material.scans
    )
    scanners = tuple(sorted(merged_scanners(material)))
    try:
        finalize_scan(
            log_dir=result.log_dir, scan_id=result.scan_id, scans=material.scans
        )
    except Exception as ex:
        # everything under this call is the store's or upstream's, so whatever
        # it raises is a fold that did not happen
        return _unfolded(ex, scan_dir, scanners), None
    if result.fold_failing is not None:
        _journal(workspace, SCAN_FOLD_RESTORED, target=scan_dir)
    covered, unread = scan_coverage(result.observed, scan_dir, scanners)
    judged = {log.location for log in result.observed.unreadable}
    if revealed := [log for log in unread if log.location not in judged]:
        one = len(revealed) == 1
        return Blocker(
            kind=UNFINALIZED,
            summary=(
                f"the scan results were folded and "
                f"{_named(revealed)} could not be read back, so how much of "
                f"this run {'that scanner' if one else 'those scanners'} "
                f"reviewed is not known and nothing has been signed"
            ),
            remedy=(
                "run `steward signoff` again — nothing that was done has to be "
                "undone. A file that still will not read is then refused by "
                "name, with what answers it"
            ),
        ), None
    return None, covered


def _unfolded(ex: Exception, scan_dir: str, scanners: tuple[str, ...]) -> Blocker:
    """The refusal for a terminal fold that failed, with the remedy that fits what is in the way.

    **Two causes, and running it again answers only one of them.** A store that would not answer or take the write is answered by trying again. A scanner's results file that will not read is not: the fold merges the buffer into that file, so it fails the same way every time, including for a file whose acknowledgment got it past the gate. So the scanners' files are read here, and one that will not read is named with the two acts that do answer it. Moving the file out is a real answer and an honest one: the fold then writes a new file from whatever rows are still in the buffer, and the count says how many samples that scanner answered for, which is none where the buffer had been drained.

    Args:
        ex: What the fold raised.
        scan_dir: The run's scan directory.
        scanners: The scanner names this run records under.
    """
    summary = (
        f"the last of the scan results could not be folded "
        f"({type(ex).__name__}: {ex}), so what was flagged is not settled and "
        f"nothing has been signed"
    )
    unread = scan_findings(scan_dir, scanners=scanners, attempts={}).unreadable
    if not unread:
        return Blocker(
            kind=UNFINALIZED,
            summary=summary,
            remedy=(
                f"run `steward signoff` again once {scan_dir} can be read and "
                f"written — the fold is safe to repeat. One that keeps failing "
                f"while the store answers is a defect to report rather than a "
                f"state to sign over"
            ),
        )
    one = len(unread) == 1
    return Blocker(
        kind=UNFINALIZED,
        summary=f"{summary}; {_named(unread)} will not read",
        remedy=(
            f"if the same file is named when `steward signoff` is run again, "
            f"restore {'it' if one else 'them'} or move {'it' if one else 'them'} "
            f"out of {scan_dir} — a scanner whose results file is gone is "
            f"counted only for the scan rows not yet folded into it, which "
            f"may be none, and the signature records how many it reviewed"
        ),
    )


def _named(unread: list[UnreadableLog]) -> str:
    """The files a read could not open, each with its reason, as one clause."""
    return ", ".join(
        f"{basename(log.location)} ({log.what}: {log.reason})" for log in unread
    )


def _uncovered_exception(covered: Coverage | None) -> str | None:
    """How much of this run the scanners actually reviewed, as one line in the signature.

    **A caveat nobody declared.** Every other exception a signature names was decided by an operator and carries their reasoning; this one is a fact about the evidence, and leaving it out would let a signature read *no accepted exceptions* over a completed run whose census covered none of it. That is the same failure as an unread log, arriving where nobody had put a predicate.

    **Not a refusal, deliberately, and `gate` is where that argument lives** — briefly: nothing in Steward closes a coverage gap, several perfectly correct configurations produce one, and a flag every signoff has to carry is the same as no gate. So the operator signing is told the number and the number is recorded. That is the *explicit, durable* half; the decision is the signature itself.

    **Per scanner**, because *which* scanner fell short is what somebody would go and look at: `Coverage.scanned` counts a sample only once every scanner has answered for it, so one scanner that was filtered away from a task reads there as nothing scanned at all. A task whose coverage could not be checked is said apart, as it is under the task table (`_tend.render.coverage_note`), because its samples are in neither number. A scanner whose results would not read is said apart too and given no number: what it reviewed is unknown, and *reviewed 0* would be a statement about rows nobody read.

    Args:
        covered: The run's coverage as counted after the terminal finalize (`_finalize_scan`), or `None` where this run does not scan.

    Returns:
        One line naming every scanner whose results could not be read, every scanner that reviewed less than the run landed, and how many tasks could not be checked, or `None` where every scanner reached everything.
    """
    if covered is None:
        return None
    parts: list[str] = []
    if covered.unread:
        parts.append(f"the results of {', '.join(covered.unread)} could not be read")
    short = sorted(
        (name, reviewed)
        for name, reviewed in covered.scanners.items()
        if reviewed < covered.landed
    )
    if short:
        said = ", ".join(f"{name} reviewed {reviewed}" for name, reviewed in short)
        parts.append(f"of {covered.landed} transcripts, {said}")
    if unverified := len(covered.unverified):
        parts.append(
            f"could not be checked for {unverified} "
            f"task{'' if unverified == 1 else 's'} whose current log would not read"
        )
    return f"scan coverage: {'; '.join(parts)}" if parts else None


def scanned(result: TendResult) -> bool:
    """Whether this run has scan results for the terminal fold to act on.

    The one condition, read in both places that need it: what the finalize does, and what a turn that could not run leaves unverified.
    """
    return (
        result.scan is not None
        and result.log_dir is not None
        and result.scan_id is not None
    )


def _journal(workspace: Workspace, action: str, *, target: str) -> None:
    """Journal an episode edge, and never at the cost of the signature (`_tend.turn._mark`)."""
    try:
        append_event(workspace.journal, ACTION, action=action, target=target)
    except OSError:
        return


def committed_manifest(workspace: Workspace) -> None:
    """Refuse early where there is nothing to sign.

    A workspace nobody launched has no manifest, and a `tend` over it raises a message about scheduling — true, and the wrong sentence for somebody who typed `signoff`.

    Raises:
        SignoffError: Nothing has been launched here.
        ManifestError: What is committed is not a manifest.
    """
    try:
        read_manifest(workspace.manifest)
    except FileNotFoundError as ex:
        raise SignoffError(
            "nothing has been launched in this workspace, so there are no "
            "results to accept"
        ) from ex
    except ManifestError:
        raise
    except OSError as ex:
        raise SignoffError(f"the committed manifest could not be read: {ex}") from ex


__all__ = ["Signoff", "SignoffError", "committed_manifest", "signoff"]
