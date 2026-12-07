"""The tend's half of the bracket: the fold, and the durable summary it derives.

Workers record into scout's buffer and never touch the scan directory (`bracket.py`), so the rows a worker has written are invisible to everything until somebody compacts them. That somebody is the run's single writer, and it acts twice: **`sync_scan` every turn** — the mid-run fold that makes this tend's rows readable, which is what lets a landed task's findings be looked at while the sweep is still running — and **`finalize_scan` once**, at signoff, which folds the last of them, cleans the buffer, and marks the scan complete.

The two differ in one argument. `complete=False` is two separate refusals: the buffer is not cleaned, so a still-running worker's `is_recorded` keeps answering; and the scan is not marked complete, so a crash leaves it resumable. `complete=True` is the opposite of both, and is only ever honest when nothing is running.

**Neither fold deletes a row.** A row is a scanner's answer about one sample, keyed by the sample's uuid, and it is kept for as long as the scan directory is. The logs move — a signoff archives a superseded attempt, a tend archives the log of a task the definition dropped, a launch restores either — and a sample's row has to be there whichever side of that its log is on: a log that comes back from the archive is complete, so nothing would ever scan it again. Narrowing the rows to the run's results is the reader's work and never the directory's: findings are composed only for rows naming a log of one of the run's tasks (`findings.py`), and coverage counts only the sample uuids the current logs hold (`_tend.coverage`). Upstream's own finalize also filters every scanner's rows down to the samples of the logs in the log directory, which is right for an `eval_set()` that deletes the logs it replaces and wrong for a run that archives them; `finalize_scan` therefore runs upstream's steps without that one.

**A mid-run fold re-compacts the whole buffer**, since nothing is cleaned until the terminal one — so its cost grows with the run rather than with the turn. Measured (the caller logs the elapsed time) and deliberately not engineered around: the alternative is Steward tracking which rows it has already folded, which is scout's bookkeeping reimplemented one directory away.

## The durable summary

Scout's buffer accumulates `_summary.json` per process, and its persistence is last-writer-wins across the record-only workers that share one buffer — so the file undercounts every worker's share but one, and upstream's finalize *copies* that winning file into the scan directory. The rows themselves are never wrong (one parquet per scanner and transcript, each written by exactly one worker), which means the summary is a materialized view being maintained as an accumulator. Steward is the scan's single writer and, today, the only consumer of these directories — so the fix lives here: after the terminal finalize, the summary is **rebuilt from the compacted rows** and written over the copied one.

Rebuilding is also more truthful than accumulation could ever be: a transcript re-recorded after an error counts once, where the accumulator counted every attempt. The summary describes the scan directory — every row it holds, including those of samples whose log has since been archived — and is not a count of the run's results, which is coverage's question (`_tend.coverage`).

Only the cheap columns are read. The compacted parquet carries the full scanner input beside each verdict — `input` and `input_data` hold entire transcript histories — and parquet's columnar layout means a projection over the six summary columns never touches them, locally or over ranged remote reads.

Not rebuilt: `validation` and `metrics`. The online dispatch records neither (`scan_eval_sample` passes `metrics=None`, and validation rides scout's batch path), so in Steward's path there is nothing to lose — but a summary rebuilt here would drop them if they ever appeared, which is why the omission is stated rather than silent.
"""

import json
from collections.abc import Iterable
from typing import Any, cast

import pyarrow.fs as pafs  # pyright: ignore[reportMissingTypeStubs]
import pyarrow.parquet as pq  # pyright: ignore[reportMissingTypeStubs]
from inspect_ai._eval.task.scan import (
    _snapshot_from_compacted,  # pyright: ignore[reportPrivateUsage]
    _write_snapshot_to_scan_spec,  # pyright: ignore[reportPrivateUsage]
)
from inspect_ai._util._async import run_coroutine
from inspect_ai.model import ModelUsage

# scout's summary internals are a wire format Steward rebuilds, deliberately
# not public API (the same posture as the capture and overrides models); the
# constants and the truthiness helper are imported rather than copied
# so the two ends cannot drift
from inspect_scout import Summary
from inspect_scout._recorder.buffer import SCAN_SUMMARY, RecorderBuffer
from inspect_scout._recorder.file import SCAN_JSON, FileRecorder
from inspect_scout._recorder.summary import ScannerSummary
from inspect_scout._validation.validate import is_positive_value
from upath import UPath

from .bracket import scan_dir_location

DEFAULT_SCAN_FOLD_INTERVAL = 60 * 60
"""Seconds between mid-run folds when a fleet is writing, absent an operator override.

The fold's cost grows with the run, so it is paid on a cadence rather than every tend — the whole point is to fold *less often* than the ten-minute tend, so an interval at the tend's own cadence would fold every turn and save nothing. An hour is six tends: it cuts the fold's S3 rewrites roughly six-fold, and the buffer it drains on the same beat (`buffer_files`/`drain_buffer`) is bounded to about an hour of rows rather than the whole run. The trade is readability latency — a landed arm's findings surface within one interval, and the last interval's tail is folded by the terminal finalize at signoff — which an operator shortens with `scan_fold_interval` where the disk is tight (`_tend.turn._findings`)."""

SUMMARY_COLUMNS = (
    "transcript_id",
    "value",
    "value_type",
    "scan_error",
    "scan_total_tokens",
    "scan_model_usage",
)
"""The projection the rebuild reads — everything a `ScannerSummary` derives from, and none of the columns that carry transcript histories."""


def sync_scan(*, log_dir: str, scan_id: str, scans: str | None = None) -> None:
    """Fold what the workers have buffered into the compacted rows, mid-run.

    The tend's per-turn half of the bracket. Upstream's `FileRecorder.sync` is a static method written to be called while scanning is in flight — compaction runs off the event loop, and the merged output is published by rename locally or by an atomic PUT remotely, so a concurrent reader sees the previous parquet or this one and never a partial. `complete=False` leaves the buffer and the complete flag alone (see the module docstring).

    Idempotent: a fold with nothing new merges the compacted output with an empty buffer and rewrites the same rows.

    The `_summary.json` this leaves in the buffer is scout's last-writer-wins accumulator and is **not authoritative mid-run** (see the module docstring) — Steward's own coverage reads the rows, not this file, and `finalize_scan` rewrites it from the rows terminally.

    Args:
        log_dir: The run's log directory.
        scan_id: The scan id (the run's eval set id).
        scans: The definition's scans redirect (`Manifest.scan.scans`), or `None` for the default under `log_dir`.
    """
    run_coroutine(
        FileRecorder.sync(
            scan_dir_location(log_dir=log_dir, scan_id=scan_id, scans=scans),
            complete=False,
        )
    )


def buffer_files(
    *, log_dir: str, scan_id: str, scans: str | None = None
) -> list[UPath]:
    """Snapshot the scan buffer's per-transcript parquet files.

    Scout's online recorder writes one file per transcript per scanner into a local buffer (`scanner=<name>/<transcript_id>.parquet`). Resolved through scout's own `RecorderBuffer.buffer_dir` so the location — `$SCOUT_SCANBUFFER_DIR` or the data dir, hashed by scan location — is exactly the one scout writes to, never a path reconstructed here.

    Taken **before** a fold so the caller can drain precisely what the fold compacts: a file present now is folded by a `sync_scan` that starts after this returns (its glob is a superset of this one), while a file a worker writes during or after the fold is not in this list and survives to the next fold.

    Never raises: a buffer that will not list costs the drain, not the turn.

    Returns:
        Every buffer file currently present, sorted, or an empty list where the buffer directory is absent or unreadable.
    """
    try:
        root = RecorderBuffer.buffer_dir(
            scan_dir_location(log_dir=log_dir, scan_id=scan_id, scans=scans)
        )
        if not root.exists():
            return []
        return sorted(root.glob("scanner=*/*.parquet"), key=lambda p: p.as_posix())
    except OSError:
        return []


def drain_buffer(files: Iterable[UPath]) -> int:
    """Delete buffer files whose rows a fold has just compacted, freeing local disk as the run goes.

    Safe because the compacted output is authoritative once written. Scout's compaction keeps a prior compacted row when the buffer file for that transcript is gone (its `extra_inputs` union), so a drained-but-folded transcript is never dropped from the results; and inspect-ai's online resume-skip reads the compacted `transcript_id`s, not only the buffer, so a resumed worker does not re-scan it. Verified against inspect-ai 0.3.263 / inspect-scout 0.5.1 — a future online path that made resume buffer-only would turn this into a re-scan rather than a correctness fault.

    Leaves the buffer's `_summary.json` and errors files alone — `finalize_scan` rebuilds the summary from the rows.

    Never raises: a file that will not unlink costs its own row, not the turn.

    Args:
        files: The buffer files to remove, as `buffer_files` snapshotted them before the fold.

    Returns:
        How many files were removed.
    """
    removed = 0
    for path in files:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            continue
        removed += 1
    return removed


def finalize_scan(*, log_dir: str, scan_id: str, scans: str | None = None) -> Summary:
    """The terminal act of the bracket: the last fold, the transcripts snapshot, then the summary derived from the rows.

    Upstream's `scan_finalize` with one step left out and one added. Kept: the fold marked complete where no scanner errored (errors leave the scan resumable), which also cleans the buffer, and the snapshot of the recorded transcripts written into `_scan.json`, which is what scout's own resume reads. Left out: upstream's removal of every row whose sample is in no log in the log directory (see the module docstring) — so this reads no log at all, and a log that will not read cannot stop it. Added: the summary upstream leaves is a copy of the buffer's last-writer-wins file, and this rewrites it from the rows, so what a reader finds beside the compacted results is exact.

    Idempotent: a re-run folds nothing new and derives the same summary from the same rows.

    Args:
        log_dir: The run's log directory.
        scan_id: The scan id (the run's eval set id).
        scans: The definition's scans redirect (`Manifest.scan.scans`), or `None` for the default under `log_dir`.

    Returns:
        The rebuilt summary, as written to the scan directory.
    """
    scan_dir = scan_dir_location(log_dir=log_dir, scan_id=scan_id, scans=scans)
    run_coroutine(_terminal_fold(scan_dir, log_dir))
    summary = rebuild_summary(scan_dir)
    _write_atomic(
        UPath(scan_dir) / SCAN_SUMMARY,
        summary.model_dump_json(indent=2).encode("utf-8"),
    )
    return summary


async def _terminal_fold(scan_dir: str, log_dir: str) -> None:
    """Fold the buffer for the last time and snapshot the transcripts the rows are about.

    The steps of upstream's `scan_finalize` in upstream's order, through upstream's own functions, without its row removal. The scanner errors are read before the fold because they live in the buffer, which a complete fold cleans.
    """
    status = await FileRecorder.status(scan_dir)
    await FileRecorder.sync(scan_dir, complete=not status.errors)
    root = UPath(scan_dir)
    snapshot = _snapshot_from_compacted(root, log_dir=log_dir)
    if snapshot is not None:
        _write_snapshot_to_scan_spec(root, snapshot)


def rebuild_summary(scan_dir: str) -> Summary:
    """A scan directory's summary, derived from its compacted rows.

    Scanner names come from `_scan.json` — the file the bracket owns — so a scanner that recorded nothing yet still appears, with zero counts, rather than vanishing from the report. The `complete` flag is preserved from the summary the finalize just wrote: completeness is the finalize's verdict (errors leave a scan resumable), and this rebuild replaces the counts, not the verdict.
    """
    root = UPath(scan_dir)
    with (root / SCAN_JSON).open("r") as f:
        names = sorted(json.load(f).get("scanners", {}))

    complete = False
    summary_file = root / SCAN_SUMMARY
    if summary_file.exists():
        with summary_file.open("r") as f:
            complete = bool(json.load(f).get("complete", False))

    return Summary(
        complete=complete,
        scanners={name: _folded(root / f"{name}.parquet") for name in names},
    )


def _folded(parquet: UPath) -> ScannerSummary:
    """One scanner's summary from its compacted parquet, absent meaning nothing recorded."""
    if not parquet.exists():
        return ScannerSummary()

    transcripts: set[str] = set()
    results = 0
    errors = 0
    tokens = 0
    usage: dict[str, ModelUsage] = {}
    for row in read_columns(parquet, SUMMARY_COLUMNS):
        if row["transcript_id"]:
            transcripts.add(row["transcript_id"])
        if row["scan_error"] is not None:
            errors += 1
        results += _truthy(row["value"], row["value_type"])
        tokens += int(row["scan_total_tokens"] or 0)
        used = cast(dict[str, Any], json.loads(row["scan_model_usage"] or "{}"))
        for model, spent in used.items():
            usage[model] = usage.get(model, ModelUsage()) + ModelUsage.model_validate(
                spent
            )
    return ScannerSummary(
        scans=len(transcripts),
        results=results,
        errors=errors,
        tokens=tokens,
        model_usage=usage,
    )


def read_columns(parquet: UPath, wanted: tuple[str, ...]) -> list[dict[str, Any]]:
    """The projected rows — and only them: the read never touches the history columns.

    Shared by the summary rebuild and the findings read (`findings.py`), because both want a handful of narrow columns out of a file whose `input` and `input_data` hold whole transcript histories, and parquet's columnar layout means a projection never touches them.

    The filesystem dispatch mirrors scout's own (`_parquet_source`): the schemes pyarrow supports natively read by HTTP range, so the projection fetches only its columns' byte ranges; any other remote scheme reads through fsspec's file object, whose seeks become ranged reads where the store supports them.

    Args:
        parquet: One scanner's compacted parquet.
        wanted: The columns to read. Raises where the file does not carry one of them — a caller reading a directory of them is expected to let a single odd file cost its own scanner rather than the read.

    Returns:
        One dictionary per row, carrying exactly `wanted`.
    """
    columns = list(wanted)
    path = parquet.as_posix()
    if path.startswith(("s3://", "gs://", "gcs://", "abfs://", "abfss://")):
        fs, fs_path = pafs.FileSystem.from_uri(path)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        table = pq.read_table(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            fs_path,  # pyright: ignore[reportUnknownArgumentType]
            columns=columns,
            filesystem=fs,  # pyright: ignore[reportUnknownArgumentType]
        )
    elif parquet.protocol not in ("", "file"):
        with parquet.open("rb") as f:
            table = pq.read_table(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
                f, columns=columns
            )
    else:
        table = pq.read_table(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            path, columns=columns
        )
    return cast(
        "list[dict[str, Any]]",
        table.to_pylist(),  # pyright: ignore[reportUnknownMemberType]
    )


def _truthy(value: Any, value_type: Any) -> int:
    """What one row contributes to `results` — the read-side twin of `Summary._report`.

    The compaction forces the `value` column to string (mixed types across files), so a typed value arrives here as its string form and `value_type` says how to read it. A resultset contributes its count of positive items, exactly as the accumulator counted it; everything else contributes one when truthy.
    """
    if value is None:
        return 0
    if isinstance(value, bool | int | float):
        # buffer files hold native types; tolerated in case a caller ever
        # folds one directly
        return 1 if value else 0
    match value_type:
        case "boolean":
            return 1 if value.lower() == "true" else 0
        case "number":
            try:
                return 1 if float(value) else 0
            except ValueError:
                return 0
        case "string":
            return 1 if value else 0
        case "resultset":
            items = cast("list[Any]", json.loads(value))
            return sum(
                1
                for item in items
                if isinstance(item, dict)
                and is_positive_value(cast("dict[str, Any]", item).get("value"))
            )
        case "array" | "object":
            return 1 if json.loads(value) else 0
        case _:
            return 0


def _write_atomic(target: UPath, data: bytes) -> None:
    """Write so a concurrent reader sees the previous summary or this one.

    The same discipline as scout's own sync: a remote object store exposes a PUT atomically, while a local filesystem exposes partial writes — so locally the write goes to a uniquely-named sibling and renames over the target.
    """
    import os
    import uuid

    if target.protocol not in ("", "file"):
        target.write_bytes(data)
        return
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp.as_posix(), target.as_posix())
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
