"""Naming an anomaly class on a command line.

Three verbs take class keys — `rule` decides them, `propose` groups them, `investigate` holds one — and all three match the same way `ack` matches items: an exact key wins outright, then any unambiguous prefix, and guessing between two classes somebody is about to record a decision against is the one outcome worth refusing.

The three ways a token can fail to name a class are told apart in one place (`open_class`). *Ambiguous* and *no such class* mean the same thing for every verb, and *already settled* ends with what the verb says of it, because that depends on the act attempted.

The disposition matrix is shared too, because `propose` must not put in front of an operator a question `rule` would refuse to answer. And so is `persist_windows`, the step every deciding verb takes first: a `status` computes newly detected windows without writing them, so the fold a verb consulted can be ahead of the journal — and a decision recorded against a window the journal does not hold would be skipped by the next fold, reported successful, and ignored.
"""

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

import click

from .._anomaly.fold import Pending
from .._anomaly.model import (
    SAMPLE_MARKS,
    Anomalies,
    Anomaly,
    Disposition,
    Ruling,
    honest,
    needs_manifest_task,
)
from .._evalset.classify import kind_of, matching_keys
from .._tend.items import finding_label, precedent_line, some_tasks
from .._workspace import INSTANCE, OPENED, append_event

DOCTRINE = (
    "an errored sample has exactly four honest answers — rerun, exclude, zero, "
    "or score (workflow.md §12)"
)


def refuse_dishonest(targets: list[str], decided: Disposition) -> None:
    """The disposition-kind pairings refused rather than recorded.

    The matrix itself is `_anomaly.model.honest` — shared with the tend's policy rulings, so a pattern cannot grant what an operator could not type. Three rows. `accept` on an `error:` class would leave errored samples in the data with a caveat saying so — silent exclusion wearing a decision's clothes, precisely what the four answers exist to prevent. The three sample marks (`exclude`, `zero`, `score`) mean nothing where the residue is not a sample's data: a `task:` or `score:` class has no sample population to mark at all, and a `scanerror:` class has one and still nothing to mark, since what it left behind is a missing verdict rather than a wrong row. And `rerun` on a `scanerror:` class names an act nothing can carry out — the eval is fine and only the reading of it failed, so there are no samples to requeue.

    Raises:
        click.ClickException: Naming each refused class and its kind.
    """
    refused = [key for key in targets if not honest(kind_of(key), decided)]
    if not refused:
        return
    if decided is Disposition.ACCEPT:
        raise click.ClickException(
            f"accept is refused for {', '.join(refused)} — {DOCTRINE}"
        )
    kinds = ", ".join(f"{key} ({kind_of(key)} class)" for key in dict.fromkeys(refused))
    if decided is Disposition.RERUN:
        raise click.ClickException(
            f"rerun re-runs samples, and the samples behind {kinds} are fine — "
            f"only the scan of them failed, and Steward has no verb that "
            f"re-scans — accept (with --effect) and dismiss are the answers "
            f"that fit"
        )
    raise click.ClickException(
        f"{decided.value} marks a sample's data, and there is nothing to mark "
        f"behind {kinds} — rerun, accept (with --effect), "
        f"and dismiss are the answers that fit"
    )


def refuse_for_dynamic_tasks(
    anomalies: Anomalies,
    named: Mapping[str, str],
    targets: list[str],
    decided: Disposition,
) -> None:
    """Refuse a disposition that Steward cannot carry out for a class of dynamic tasks' samples.

    `refuse_dishonest` checks a disposition against the kind of the class; this checks it against the tasks the samples of the class are in (`needs_manifest_task`).

    Args:
        anomalies: The run's anomalies.
        named: Task identifier to the display key an operator reads.
        targets: The class keys the disposition is about to be recorded for.
        decided: The disposition.

    Raises:
        click.ClickException: Naming the first class the disposition cannot be carried out for, and the tasks its samples are in.
    """
    only = {
        Disposition.RERUN: "re-runs samples only",
        Disposition.ZERO: "runs the scorer for a zero only",
        Disposition.EXCLUDE: "writes an exclusion only into the log",
    }
    for anomaly in anomalies.open:
        if anomaly.class_key in targets and needs_manifest_task(anomaly, decided):
            tasks = some_tasks(
                [named.get(task, task) for task in anomaly.evidence.tasks]
            )
            fit = (
                "score, accept (with --effect) and dismiss"
                if anomaly.kind == "limit"
                else "score and dismiss"
            )
            raise click.ClickException(
                f"{decided.value} is refused for {anomaly.class_key}: its "
                f"samples are in a dynamic task ({tasks}), which was added "
                f"while the run was running and is not in the run's "
                f"definition, and Steward {only[decided]} of a task in the "
                f"definition — {fit} are answers that fit"
            )


def persist_windows(
    journal: Path, pending: Sequence[Pending], targets: Sequence[str]
) -> None:
    """Put the windows a decision applies to on the record, before the decision.

    Appends the target classes' pending `opened`/`instance` events — the ones a `status` folded in memory and did not write. Safe beside a concurrent tend appending the same events: an `opened` with an absorbing window standing is skipped by the fold, and an `instance` whose refs are all absorbed changes nothing.
    """
    for entry in pending:
        if entry.type in (OPENED, INSTANCE) and entry.fields.get("class") in targets:
            append_event(journal, entry.type, **entry.fields)


def open_classes(anomalies: Anomalies) -> list[str]:
    """The class keys a verb can act on, sorted — every non-terminal window's."""
    return sorted({anomaly.class_key for anomaly in anomalies.open})


def match_class(keys: list[str], token: str) -> str | None:
    """The one open class this token names, or `None` where it names none.

    Args:
        keys: The class keys the caller's act applies to.
        token: A full class key, a prefix of one, or the finding's own name — its label, `label:task`, or its exception type (`classify.matching_keys`).

    Returns:
        The match, or `None` — the caller composes that message, since *no such class* and *already ruled* are the same empty result and not the same mistake.

    Raises:
        click.ClickException: If the token names more than one, listing them.
    """
    matched = matching_keys(keys, token)
    if len(matched) > 1:
        raise click.ClickException(
            f"'{token}' matches {len(matched)} classes — add the task "
            f"(`{token}:TASK`) or more of the key:\n" + "\n".join(listed(matched))
        )
    return matched[0] if matched else None


def match_task(named: Mapping[str, str], token: str) -> str | None:
    """The one task this token names by its display key, or `None` where it names none.

    A display key or an unambiguous prefix of one — `cybench`, or `cybench@openai` where the same task runs under two models. What lets `steward rule cybench` answer a finished task's proposals as they stand.

    Raises:
        click.ClickException: If the token starts more than one display key, listing them.
    """
    exact = [identifier for identifier, key in named.items() if key == token]
    matched = exact or [
        identifier for identifier, key in named.items() if key.startswith(token)
    ]
    if len(matched) > 1:
        raise click.ClickException(
            f"'{token}' names {len(matched)} tasks — add the model:\n"
            + "\n".join(f"  {named[identifier]}" for identifier in matched)
        )
    return matched[0] if matched else None


def listed(keys: Sequence[str]) -> list[str]:
    """Classes as the lines a refusal lists them on: the finding in words, then the key."""
    return [f"  {finding_label(key)} · {key}" for key in keys]


def settled_ruling(anomalies: Anomalies, token: str) -> Ruling | None:
    """The most recent ruling on a settled class this token names, if that is what it names.

    What turns *no open class matches* into the honest message: the class existed, somebody already decided it, and recurrence — not re-ruling — is what would open it again.
    """
    keys = matching_keys(sorted({one.class_key for one in anomalies.settled}), token)
    matched = [
        anomaly
        for anomaly in anomalies.settled
        if anomaly.class_key in keys and anomaly.ruling is not None
    ]
    if not matched:
        return None
    return max(matched, key=lambda anomaly: anomaly.generation).ruling


def open_class(
    anomalies: Anomalies, token: str, settled: Callable[[Ruling], str]
) -> str:
    """The one open class a token names, for a verb that acts on an open class.

    A token that is a class's whole key names that class, open or settled, so that is asked first. Matched against the open classes alone, a settled class's key would be read as the start of a longer open key (`limit:operator` settled, `limit:operator:dynamic` open), and a verb typed a second time would act on a class nobody named. Any other token is matched against the open classes (`match_class`).

    Args:
        anomalies: The run's anomalies.
        token: What names the class (`match_class`).
        settled: What the verb says of a class that is already settled, given the ruling in force on it. It follows the sentence that says who ruled.

    Returns:
        The key of the open class.

    Raises:
        click.ClickException: If the token names a settled class, saying who ruled it and listing the open classes whose key begins with its key; if it names no class, listing the open ones; or if it names more than one (`match_class`).
    """
    keys = open_classes(anomalies)
    ruled = {one.class_key for one in anomalies.settled if one.ruling is not None}
    if token in keys or token not in ruled:
        matched = match_class(keys, token)
        if matched is not None:
            return matched
    ruling = settled_ruling(anomalies, token)
    if ruling is None:
        shown = "\n".join(listed(keys)) if keys else "  (none are open)"
        raise click.ClickException(
            f"no open class matches '{token}' — open now:\n{shown}"
        )
    longer = [key for key in keys if key.startswith(token)]
    raise click.ClickException(
        f"'{token}' is already settled — ruled {ruling.disposition.value} "
        f"by {ruling.by} at {ruling.ts}{settled(ruling)}"
        + (
            "\nThese open classes are different classes whose key begins with "
            "it; name one by its whole key:\n" + "\n".join(listed(longer))
            if longer
            else ""
        )
    )


def precedent_lines(anomaly: Anomaly) -> list[str]:
    """Prior rulings on this class, as the short lines a decision is shown beside."""
    return [precedent_line(ruling, anomaly.class_key) for ruling in anomaly.precedent]


__all__ = [
    "DOCTRINE",
    "SAMPLE_MARKS",
    "listed",
    "match_class",
    "match_task",
    "open_class",
    "persist_windows",
    "precedent_lines",
    "refuse_dishonest",
    "refuse_for_dynamic_tasks",
]
