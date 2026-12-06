"""When two spellings of a log's location name the same log.

Steward learns of a log from two kinds of source that never compare notes. Its own observation lists the log directory and holds each log's location as that listing spells it — a `file://` URI for a local directory. A worker names the log it is writing from inside the eval: the control channel reports a bare local path, and a scan row records an absolute path the worker composed itself. Every join between the two sides — naming a live row, telling a packed worker's tasks apart to stop one of them, attributing a scan row — has to decide when two such strings are one log, and a join that decides it differently from its neighbours works on a remote store and silently matches nothing on a local one.

So the decision is made here, once. `log_key` is the key, and `TasksByLog` is the join for the readers that ask *which task is writing this log*.
"""

from collections.abc import Mapping
from typing import Any, Self

from .observe import ObservedLogs


def log_key(location: Any) -> str:
    """A log location reduced to what every side of a join can agree on: the log's file name.

    The spellings are composed independently — a worker builds its own from the log directory it was handed, while observation gets its location from `list_eval_logs` over the resolved log directory — and they can disagree in ways that are invisible until every match silently vanishes: a URI against a path, a symlinked directory resolved on one side only, a trailing or doubled separator in the directory.

    The file name is what survives all of it. It is unique among the logs of one observation because an observation is one flat directory (`observe_logs` does not recurse), and a name carries its timestamp, task and id. Scoped to one run's own log directory, which is the only place either side is looking.
    """
    return str(location).replace("\\", "/").rsplit("/", 1)[-1]


class TasksByLog:
    """The task writing each observed log, found by the location in whatever spelling a worker reports it.

    Built from locations as the observation holds them and asked with locations as a worker reports them. Both go through `log_key` here, so no caller converts a location itself and none can convert it differently from another.
    """

    def __init__(self, locations: Mapping[str, str]) -> None:
        """Index observed logs by key.

        Args:
            locations: Log location, in any spelling, to the identifier of the task that log belongs to.
        """
        self._tasks = {
            log_key(location): identifier for location, identifier in locations.items()
        }

    @classmethod
    def observed(cls, logs: ObservedLogs) -> Self:
        """Every log an observation read, to its task.

        Every attempt rather than the current one: a worker resuming a task writes a new log file, which is the newest attempt but not necessarily the one `current` elects — that rule prefers the latest *success*, and the log a resume is still writing is not one. A running task's log is created when it starts, so the observation names every task the fleet is working on except in the window before a task's log exists, where a worker has no location to report either.
        """
        return cls(
            {
                attempt.location: identifier
                for identifier, attempts in logs.attempts.items()
                for attempt in attempts
            }
        )

    def task(self, location: str) -> str | None:
        """The identifier of the task writing the log at `location`, or `None` where no observed log is that log."""
        return self._tasks.get(log_key(location))


__all__ = ["TasksByLog", "log_key"]
