"""`steward investigate` — marking a class as being worked, before anything is proposed.

The record that survives a session boundary: the next agent must not re-open or re-propose what the last one was mid-way through, and `status` must be able to say a class is in hand (workflow.md §12.5). The note is the hand-off — what has been looked at, what remains.
"""

from typing import Any

import click

from .._tend import status
from .._tend.items import finding_label
from .._workspace import INVESTIGATING, append_event
from .anomalies import (
    open_class,
    persist_windows,
)
from .turn import TURN_ERRORS, find_workspace


@click.command("investigate")
@click.argument("class_key", metavar="CLASS")
@click.option(
    "--note",
    required=True,
    help="Where the investigation stands — written for the next session, not this one.",
)
@click.option(
    "--by",
    default="agent",
    show_default=True,
    help="Who is investigating.",
)
def investigate_command(class_key: str, note: str, by: str) -> None:
    """Mark an anomaly class as under investigation.

    `CLASS` is an open class key as `steward status` prints it, or any unambiguous prefix. Investigating a proposed class pulls it back out of its proposal.
    """
    workspace = find_workspace()
    try:
        result = status(workspace)
    except TURN_ERRORS as ex:
        raise click.ClickException(str(ex)) from ex

    matched = open_class(
        result.anomalies, class_key, lambda _: ". There is nothing to investigate"
    )
    persist_windows(workspace.journal, result.anomaly_pending, [matched])
    fields: dict[str, Any] = {"class": matched, "by": by, "note": note}
    append_event(workspace.journal, INVESTIGATING, **fields)
    click.echo(f"investigating {finding_label(matched)} · `{matched}`")
    click.echo(f"  {note}")
