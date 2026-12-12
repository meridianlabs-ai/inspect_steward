"""Scan rows read as anomaly instances — the sixth detection signature.

A scanner result is a *reading*, and workflow.md §12.6 is right that no threshold Steward could apply to an arbitrary one would mean anything. But a **boolean** scanner has already done the judging: its author wrote a question with a yes and a no, and `true` is the yes. So this module reads exactly that shape and nothing else — a row whose `value_type` is not `boolean` is passed over, visibly, rather than thresholded into a verdict nobody asked for. Steward's built-in `scoring_integrity` is one of these, and its `label` is what makes the class say which kind of concern it is.

**The row already carries Steward's whole instance identity, which is the reason this is cheap.** Upstream composes a transcript's info from the sample itself (`transcript_info_from_eval_sample`), so `transcript_source_id` is the eval id, `transcript_task_id` the sample id, `transcript_task_repeat` the epoch and `transcript_id` the sample uuid — the four parts of `Instance.ref`, in that order. Nothing has to be read back out of a log to compose one, and a finding therefore costs a narrow columnar projection and no eval-log reads at all.

**A scanner that threw is the seventh signature, off the same projection.** The parquet records a row for a transcript the scanner could not read, carrying the exception rather than a verdict, and that row is composed into an instance of its own kind (`scanerror:`) rather than dropped. Same window, same rulings, same census: *scanning is broken here* is one class spanning five hundred transcripts, and *this transcript breaks the scanner* is a class of one, which is the whole distinction anybody needs and nothing has to compute it.

**One parquet per scanner, and one failing file costs its scanner — visibly.** A directory of them is read scanner by scanner, so a file written by a version whose schema this one does not know takes its own scanner's findings down and leaves the rest of the census intact. But it is *reported*, on `_evalset.instances`' reasoning about a log that will not read: a parquet nobody could open is indistinguishable from a scanner that flagged nothing, and swallowing it would let a run be signed on the assumption that nothing was found. So a read failure becomes an `UnreadableLog` and travels the path that already exists for one — the agent's item, the signoff blocker, and the acknowledgment that turns it into a named caveat.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from upath import UPath

from .._evalset.classify import MESSAGE_CAP, scan_class, scan_error_class
from .._evalset.instances import Instance, sample_ref
from .._evalset.logkey import log_key
from .._evalset.observe import LogAttempt, UnreadableLog
from .summary import read_columns

FINDING_COLUMNS = (
    "transcript_id",
    "transcript_source_id",
    "transcript_source_uri",
    "transcript_task_id",
    "transcript_task_repeat",
    "value",
    "value_type",
    "label",
    "explanation",
    "scan_error",
    "scan_error_traceback",
)
"""The projection a finding needs: the four identity columns, the verdict, the explanation that travels as evidence, and the two error columns that carry a scanner's own failure.

**Of scout's three error columns only two are worth reading.** `scan_error` is `str(ex)` rather than `repr(ex)`, so the message alone will not class; `scan_error_type` is the literal `"refusal"` on every error row regardless of what threw. `scan_error_traceback` is a real `traceback.format_exc()`, which is what `classify.scan_error_class` parses.

Deliberately not `input` / `input_data` / `scan_events` — scout calls those the heavy columns because each can hold an entire transcript history, and the whole affordability of re-reading this every turn is that a columnar projection never touches them.
"""


@dataclass(frozen=True)
class ScanFindings:
    """What one read of a scan directory produced, and what it could not read."""

    instances: list[Instance] = field(default_factory=list[Instance])
    """One instance per flagged row and per errored row, in no particular order — `detect` batches and sorts."""

    unreadable: list[UnreadableLog] = field(default_factory=list[UnreadableLog])
    """Scanners whose rows would not read. Merged into the turn's unreadable set, which is what makes them a blocker rather than a silence."""

    unread: set[str] = field(default_factory=set[str])
    """The names of those scanners. What such a scanner answered for is unknown, which is not the same as nothing: `answered` holds an empty entry for it so that it covers nothing, and this is what lets a count say *could not be read* where it would otherwise say zero (`_tend.coverage.Coverage.unread`)."""

    answered: dict[str, set[str]] = field(default_factory=dict[str, set[str]])
    """Per scanner, the sample uuids it has recorded a row for, whichever log a row names — coverage's numerator (`_tend.coverage`).

    A row's transcript is its sample's uuid, and a retry copies the samples that already finished into its new log under the same uuids, so a row goes on answering for its sample after the log it names is replaced or archived. An **errored** row still counts, because a scanner that threw is its own class — counting it here as well would report one failure twice. One entry per configured scanner, empty for one with no rows or with rows that would not read (`unread` says which of the two).
    """


def scan_findings(
    scan_dir: str,
    *,
    scanners: tuple[str, ...],
    attempts: Mapping[str, LogAttempt],
) -> ScanFindings:
    """Every flagged sample the scan directory holds, as anomaly instances.

    Args:
        scan_dir: The run's scan directory.
        scanners: The scanner names this run records under, from the committed merge — so a scanner that has recorded nothing yet is absent rather than an error.
        attempts: The run's own log attempts, keyed by log **basename**. A row naming a log this mapping does not hold composes no finding: it belongs to an orphan on its way to the archive or to a dynamic task, and their findings are not this run's. A *superseded* attempt's rows are kept, exactly as `classed_instances` keeps a superseded log's errored samples — the census carries the run's whole history and the narrowing to what is in the results happens once, at the reporting layer (`rulings.affected_refs`).

    Returns:
        The findings, the sample uuids each scanner has answered for, and any scanner whose parquet would not read. Never raises over the store: every read of it is one scanner's, and a failure is that scanner's entry in `ScanFindings.unreadable`.
    """
    root = UPath(scan_dir)
    found = ScanFindings()
    for scanner in scanners:
        parquet = root / f"{scanner}.parquet"
        try:
            # asking whether the file is there is a read of the store like any
            # other, so a store that will not answer costs each scanner its own
            # entry here rather than raising out of the whole read
            rows = read_columns(parquet, FINDING_COLUMNS) if parquet.exists() else None
        except Exception as ex:
            # a file this version cannot project costs its own scanner and
            # never the census -- but it is reported rather than swallowed,
            # because unread and unflagged are not the same answer
            found.unreadable.append(
                UnreadableLog(
                    location=parquet.as_posix(),
                    reason=f"{type(ex).__name__}: {ex}",
                    what=f"{scanner}'s scan results",
                )
            )
            found.unread.add(scanner)
            # and it covers nothing either, for the stronger version of the
            # reason an absent file covers nothing: what this file said is
            # unknown, so nothing in it can be counted as answered
            found.answered[scanner] = set()
            continue
        if rows is None:
            # **an empty answer, not an absent one**, and the difference is the
            # whole of what coverage is for. A scanner in the committed merge
            # with no file at all has answered for nothing, so it covers
            # nothing -- and dropping it from the intersection would let one
            # scanner that ran report the run as fully scanned while another
            # never started. That is the added-scanner gap (exec §13 item 9)
            # and it is exactly what must stay visible
            found.answered[scanner] = set()
            continue
        found.answered[scanner] = {
            uuid for row in rows if (uuid := _text(row["transcript_id"]))
        }
        found.instances.extend(_instances(rows, scanner=scanner, attempts=attempts))
    return found


def _instances(
    rows: list[dict[str, Any]],
    *,
    scanner: str,
    attempts: Mapping[str, LogAttempt],
) -> list[Instance]:
    """One scanner's parquet as instances — what it flagged, and what it could not read.

    **Two signatures off one projection**, because the rows are the same rows and the difference is one column. A row with `scan_error` set is a transcript the scanner never reached a verdict on, which is a failure of the scanning rather than a finding about the sample; a row without one is read for its verdict.
    """
    instances: list[Instance] = []
    for row in rows:
        errored = row["scan_error"] is not None
        if not errored and not flagged(row["value"], row["value_type"]):
            continue
        attempt = attempts.get(log_key(row["transcript_source_uri"]))
        if attempt is None:
            continue
        eval_id = _text(row["transcript_source_id"])
        sample_id = _text(row["transcript_task_id"])
        epoch = row["transcript_task_repeat"]
        epoch = epoch if isinstance(epoch, int) else 0
        uuid = _text(row["transcript_id"])
        if errored:
            class_key = scan_error_class(scanner, row["scan_error_traceback"])
            message = _text(row["scan_error"])
        else:
            class_key = scan_class(
                scanner,
                _text(row["label"]) or None,
                task=attempt.task,
                identifier=attempt.identifier,
            )
            message = _text(row["explanation"])
        instances.append(
            Instance(
                class_key=class_key,
                # the reference `_evalset.instances._instance` composes for
                # the same sample, through the one function that spells it
                ref=sample_ref(eval_id, sample_id, epoch, uuid),
                task=attempt.identifier,
                location=attempt.location,
                message=message[:MESSAGE_CAP],
                attempt_created=attempt.created,
                eval_id=eval_id,
                sample_id=sample_id,
                epoch=epoch,
                uuid=uuid,
            )
        )
    return instances


def flagged(value: Any, value_type: Any) -> bool:
    """Whether one row is a scanner saying yes.

    **Boolean only**, and the narrowness is the design: a number, a string or a resultset is a measurement whose meaning lives with whoever wrote the scanner, and reading one here would be Steward inventing a threshold. Those rows are recorded, readable, and simply not escalated by this path.

    The compaction forces the `value` column to string (the column is mixed-type across files), so a boolean arrives as `"true"` or `"false"`; a native bool is tolerated in case a caller ever folds a buffer file directly, which is `summary._truthy`'s allowance for the same reason.
    """
    if value_type != "boolean":
        return False
    if isinstance(value, bool):
        return value
    return isinstance(value, str) and value.lower() == "true"


def _text(value: Any) -> str:
    """A column read as text, with parquet's nulls flattened to empty."""
    return value if isinstance(value, str) else ""


__all__ = [
    "FINDING_COLUMNS",
    "ScanFindings",
    "flagged",
    "log_key",
    "scan_findings",
]
