"""Naming an anomaly class on a command line.

Three verbs take class keys — `rule` decides them, `propose` groups them, `investigate` holds one — and all three match the same way `ack` matches items: an exact key wins outright, then any unambiguous prefix, and guessing between two classes somebody is about to record a decision against is the one outcome worth refusing.

The failure messages are composed per verb, because the three ways a token can fail to name a class say different things depending on the act attempted — except the two shared here, which mean the same thing everywhere: *ambiguous* and *already settled*.

The disposition matrix is shared too, because `propose` must not put in front of an operator a question `rule` would refuse to answer. And so is `persist_windows`, the step every deciding verb takes first: a `status` computes newly detected windows without writing them, so the fold a verb consulted can be ahead of the journal — and a decision recorded against a window the journal does not hold would be skipped by the next fold, reported successful, and ignored.
"""

from collections.abc import Mapping, Sequence
from pathlib import Path

import click

from .._anomaly.fold import MarkReach, Pending, UnwritableLog, mark_reach
from .._anomaly.model import (
    SAMPLE_MARKS,
    WRITTEN_MARKS,
    Anomalies,
    Anomaly,
    Disposition,
    Outcome,
    Ruling,
    honest,
    needs_manifest_task,
)
from .._evalset.classify import kind_of, matching_keys
from .._tend.items import (
    display_tasks,
    finding_label,
    never_finished,
    precedent_line,
)
from .._workspace import INSTANCE, OPENED, RESOLUTION, append_event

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


def refuse_out_of_reach(
    anomalies: Anomalies,
    unwritable: Mapping[str, UnwritableLog],
    named: Mapping[str, str],
    targets: list[str],
    decided: Disposition,
) -> dict[str, MarkReach]:
    """Refuse a disposition that Steward cannot carry out for the samples of a class, and say which samples an accepted one will not cover.

    `refuse_dishonest` checks a disposition against the kind of the class. This checks it against where the samples are. A `rerun` or a `zero` needs a task in the definition to run, and a class of dynamic tasks' samples has none (`needs_manifest_task`). An `exclude` or a `zero` is written into the sample's log, and nothing can be written into an unfinished log that will never finish (`_tend.detect.Detection.unwritable`).

    The second question is asked sample by sample (`fold.mark_reach`), over the samples the ruling would cover: those of the class's open windows. A ruling that could be written for none of them is refused. One that could be written for some is accepted: it is carried out for those, and the next tend hands the others back for a decision of their own, which is what happens to a ruling made before their log stopped being writable. So the same decisions end in the same state in either order, and a sample in a log that finished can always be excluded, whatever else its window holds. A sample of the class that an earlier ruling settled is not covered again, so where it is refuses nothing.

    Args:
        anomalies: The run's anomalies.
        unwritable: By eval id, the logs no mark can ever be written into (`TendResult.unwritable`).
        named: Task identifier to the display key an operator reads.
        targets: The class keys the disposition is about to be recorded for.
        decided: The disposition.

    Returns:
        Per class the disposition will be recorded for and not carried out in full, the samples it covers and those among them it can never be written for. Empty for a disposition that writes nothing into a log.

    Raises:
        click.ClickException: Naming the first class the disposition cannot be carried out for, and the tasks its samples are in.
    """
    partly: dict[str, MarkReach] = {}
    for key in targets:
        windows = [anomaly for anomaly in anomalies.open if anomaly.class_key == key]
        for anomaly in windows:
            if needs_manifest_task(anomaly, decided):
                cannot = (
                    "re-run samples"
                    if decided is Disposition.RERUN
                    else "run the scorer for a zero"
                )
                raise click.ClickException(
                    f"{decided.value} is refused for {key}: its samples are in a "
                    f"dynamic task ({_tasks(anomaly.evidence.tasks, named)}), "
                    f"which was added while the run was running and is not in "
                    f"the run's definition, and Steward can only {cannot} of a "
                    f"task in the definition — score and dismiss are the answers "
                    f"that fit, and exclude if the task has a scorer"
                )
        if decided not in WRITTEN_MARKS:
            continue
        reach = mark_reach(windows, unwritable)
        if reach.nowhere:
            raise click.ClickException(
                f"{decided.value} is refused for {key}: every sample it would "
                f"cover is in {never_finished(reach, named)}. The worker writing "
                f"it stopped and its task is not started again: a dynamic task "
                f"never is, and a task from the definition is left as it stands "
                f"once its failure was accepted or its stall acknowledged. "
                f"Steward does not write into an unfinished log, so the ruling "
                f"could never be carried out — score and dismiss are the "
                f"answers that fit"
            )
        if reach.stranded:
            partly[key] = reach
    return partly


def not_covered(reach: MarkReach, named: Mapping[str, str]) -> str:
    """What a ruling's echo says about the samples an accepted `exclude` or `zero` will not be carried out for."""
    count = len(reach.stranded)
    one = count == 1
    return (
        f"{count} sample{'' if one else 's'} {'is' if one else 'are'} in "
        f"{never_finished(reach, named)}, which nothing can be written into. "
        f"The next tend hands {'it' if one else 'them'} back as an open finding "
        f"of {'its' if one else 'their'} own, where score and dismiss are the "
        f"answers that fit"
    )


def _tasks(identifiers: Sequence[str], named: Mapping[str, str]) -> str:
    """Tasks by display key, each said once: two dynamic tasks can have one display key."""
    return ", ".join(display_tasks(identifiers, named))


def persist_windows(
    journal: Path, pending: Sequence[Pending], targets: Sequence[str]
) -> None:
    """Put the windows a decision applies to on the record, before the decision.

    Appends the target classes' pending `opened`/`instance` events — the ones a `status` folded in memory and did not write — and their pending `unwritable` resolutions, which open a window too (the generation that holds samples an earlier mark could not be written for). Safe beside a concurrent tend appending the same events: an `opened` with an absorbing window standing is skipped by the fold, an `instance` whose refs are all absorbed changes nothing, and an `unwritable` whose refs have already left the ruled window moves nothing.
    """
    for entry in pending:
        if entry.fields.get("class") not in targets:
            continue
        if entry.type in (OPENED, INSTANCE) or (
            entry.type == RESOLUTION
            and entry.fields.get("outcome") == Outcome.UNWRITABLE.value
        ):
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


def settled_exactly(anomalies: Anomalies, token: str) -> Ruling | None:
    """The ruling in force on the class whose whole key is this token, where that class has no open window.

    Asked before a token is matched against the open classes. A token that is a class's whole key names that class, open or settled. Matched against the open classes alone, a settled class's key would be read as the start of a longer open key (`limit:operator` settled, `limit:operator:dynamic` open), and a verb typed a second time would act on a class nobody named.
    """
    if any(anomaly.class_key == token for anomaly in anomalies.open):
        return None
    matched = [
        anomaly
        for anomaly in anomalies.settled
        if anomaly.class_key == token and anomaly.ruling is not None
    ]
    if not matched:
        return None
    return max(matched, key=lambda anomaly: anomaly.generation).ruling


def open_beyond(anomalies: Anomalies, token: str) -> str:
    """What a refusal over a settled class adds where open classes have keys that begin with its key: those classes, to be named whole. Empty where there are none."""
    longer = [key for key in open_classes(anomalies) if key.startswith(f"{token}:")]
    if not longer:
        return ""
    return (
        "\nThese open classes are different classes whose key begins with it; "
        "name one by its whole key:\n" + "\n".join(listed(longer))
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
    "not_covered",
    "open_beyond",
    "open_classes",
    "persist_windows",
    "precedent_lines",
    "refuse_dishonest",
    "refuse_out_of_reach",
    "settled_exactly",
    "settled_ruling",
]
