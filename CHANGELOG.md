## Unreleased

- Steward now keeps the log of a dynamic task with the run. A dynamic task is a task that another task adds to the running eval with `enqueue_task()`, so it is not in the definition. Steward recognises fed tasks, which get their samples through a handle (`samples_from_handle()`) and are the one kind of dynamic task Inspect marks in the log. Before, a fed task's log matched no task in the definition, so a tend moved it to `logs-archive/` while its worker was still writing it, and its errored samples were never raised. Now the log stays in the log directory for as long as the task that added it is in the definition, and it has its own row in `status` (`↳`, state `dynamic`) that is not counted among the run's tasks. Its errored and operator-terminated samples are classed and raised like any task's, in classes of their own, separate from the same failure in tasks that are in the definition (the key ends in `:dynamic`, for example `limit:operator:dynamic`). `rerun` and `zero` are refused for a class of a dynamic task's samples, because Steward carries both out by running a task from the definition; `exclude`, `score` and `dismiss` work as usual, and a `preauthorized` pattern for a failure also matches that failure in dynamic tasks. If the worker running a dynamic task dies, the task's log never finishes. Its errored samples are still raised, `exclude` and `zero` are refused for them because nothing can be written into that log, and an `exclude` recorded before the worker died comes back as an open question and is not reported as made. A dynamic task's log is signed over with the run and is not published to the log store. Its samples are not the run's results: the sample totals under the task table and the "Scores are over n of m" note count the tasks in the definition only, and report a dynamic task's samples apart (`plus 5/6 in 1 dynamic task, 1 errored`, `Scores of dynamic tasks are over 2 of 3 samples (1 excluded).`). In `status --json`, each row of `progress.rows` has a `counted` field, and `dispositions.excluded` and `dispositions.zeroed` are gone; the per-task counts are in `dispositions.outcomes`.
- A dynamic task's log moves with the log of the task that added it. A tend archives the two together, and leaves both in place while the worker of a task that was dropped from the definition is still running. `steward launch` counts a dynamic task's log among the logs it lists before `--accept-archive`, and when it restores a log from `logs-archive/` it also restores the dynamic task logs that were written with it. While a log in the directory cannot be read, a dynamic task's log whose creator's log was not found is kept in case the unreadable log is its creator's, and its errored samples are not raised until every log reads.
- The scan coverage a signature records is now counted over the samples in the current log of each task in the definition, the same count the task table shows, taken after the last scan rows are folded. Before, it counted every transcript with a row left in the scan directory. A signoff keeps a superseded attempt in the log directory when a dynamic task's log shares its `run_id`, and the scan rows of that attempt and of the dynamic task's own samples stay with it, so a signature could record a coverage that was too high, or no coverage exception at all, over a run whose current samples were not scanned. The line also names a task whose coverage could not be checked.
- A signoff now withdraws from the log store every log this project published that is no longer the current log of one of the run's tasks, including a superseded attempt that stays in the log directory. Before, only the logs the signoff moved to `logs-archive/` were withdrawn, so the store went on serving a superseded attempt that was kept beside a dynamic task's log. A withdrawal is recorded in the journal as a `withdrawn` action.
- Raised the `inspect-ai` floor to 0.3.295, the first release where a fed task's log has an identifier of its own. That release computes task identifiers differently from 0.3.291 (identifier version 4, was 3), so a workspace captured under an older Inspect stops with a manifest version error until `steward launch` captures it again.
- A worker that runs more than one task now reports live figures for each of them on a local log directory. A worker reports a local log by its bare path, where Steward's observation holds a `file://` URI, so the worker's rows matched no task and their live figures were dropped.
- A launch that drops one task of a worker running several now cancels that task on a local log directory. The partial stop tells a worker's tasks apart by the log each is writing and compared the same two spellings, so it matched none of them, cancelled nothing, reported the worker as left running, and the dropped task went on writing into `logs/`. Stopping every task of a worker, and remote log directories, were not affected.
- A log named by a worker and a log Steward observed are now matched in one place, on the log's file name, for live figures, partial stops and scan rows alike. A worker's row that matches no observed log is no longer dropped without trace: a task of that worker with no row of its own reads `unmatched` where it read `finished`, and a tend writes each such row that names a log to `steward.log`.
- The tuning loop leaves dynamic tasks alone. A dynamic task's `max_samples` is not retuned, is not counted against the machine's sandbox budget and does not divide it, and the tuning block says how many dynamic tasks are running untuned. A dynamic task's sandboxes are bounded by its worker's own sandbox limit; with several workers, that part of the load is bounded per worker and not across the fleet.
- A quoted definition argument (`-A 'version="1.10"'`) now reaches the definition without its quote characters, as with Inspect's `-T`; before, `steward tasks` and `steward launch` passed `"1.10"`, quotes included.
- `exclude` and `zero` rulings are now written with Inspect's own `exclude_samples()` and `zero_samples()`. A zero's side run now runs the ruled samples with Inspect's `empty_attempt()` solver, so the task's solver never runs, where before each sample was cancelled and scored as it started. An excluded score's explanation is now the ruling's reason alone. A zero whose empty attempt gives no counted verdict (no score, an unscored or dict value, an errored sample) now fails with Inspect's reason instead of being deferred, and a zero of a sample with an integer id fails before its side run starts; exclude such samples instead. A log whose metric or epoch reducer is defined only in the task file now fails to edit, because Inspect no longer imports the task file to recompute metrics. Logs Steward marked before read the same: `excluded` and `zeroed` are now Inspect's standard score reasons.
- An error whose message runs over several lines is now classed on its exception type. A line of the message such as `Request:` or `Stderr:` was taken as the type, so an error a provider returns from `generate()` (an unmapped 400, for example), which Inspect wraps in `ModelGenerateError`, was classed `error:Request@model/_model.py:generate`; it is now `error:inspect_ai.model._model.ModelGenerateError@model/_model.py:generate`, a new key that an earlier ruling on the old one does not cover. A worker's output tail with a console line such as `Error: ...` after its traceback is likewise classed on the traceback's exception.
- Raised the `inspect-ai` floor to 0.3.291, the first release whose eval-set selections can run with `empty_attempt()`, and the `inspect-scout` floor to 0.5.5, which inspect-ai 0.3.291 requires for scanning.
- A `log_store` that starts with `~` (`STEWARD_LOG_STORE=~/shared-store` in `.env`, or `log_store: ~/shared-store` in `_steward.yaml`) now names a directory under the user's home, as `log_root` already did. Before, the `~` was kept literally and joined onto the workspace root, so each workspace opened its own `<workspace>/~/shared-store` and reuse across workspaces found nothing.
- `steward launch --smoke` no longer fails with `TypeError: Object of type ... is not JSON serializable` after a passing rehearsal when an override is read into a structured value (`--epochs` with a reducer, `--generate-config`, `--checkpoint`). The `next:` command now prints such an override as JSON that reads back to the same value, including a checkpoint trigger's `kind`.
- The startup-memory line in `status`, `tend` and `launch` now counts at most `max_tasks` workers when `max_workers` is also set. When both `max_workers` and the number of tasks were above `max_tasks`, it counted `min(max_workers, tasks)` workers, though the scheduler never starts more processes than tasks it may place.
- An acknowledged stall now settles its task only while the task is still stalled. Before, the acknowledgment kept counting after the task was run again and finished, or was dropped from the definition by a relaunch, so it stood in for a different task that had not finished: the run read complete, `signoff_ready` appeared, and the signoff gate reported nothing unsettled.

## 0.2.11 (24 October 2026)

- Requires `apprise>=2`. Apprise 2.0 renamed `Apprise.servers` to `services`, so with a fresh install every post failed with `AttributeError: 'Apprise' object has no attribute 'servers'` and was recorded in `steward.log` as undelivered. Two quieter 2.0 changes are handled as well: a plugin may now declare several formats, which had routed email to plain text instead of the `<pre>` HTML body, and Apprise now translates any body declared as markdown for Slack, which would have turned every bold heading and label in a Slack post into italics.

## 0.2.10 (16 October 2026)

- `integrity_scanner: false` (or `STEWARD_INTEGRITY_SCANNER=false`) turns off the built-in `scoring_integrity` scanner. The definition's own scanners and the `scanners` key are unaffected; with nothing left to scan, the launch lays down no scan directory and the smoke reports `scan_coverage` as unexercised. Turning it off over rows the built-in already recorded is refused at launch, like any removed scanner.
- Definition arguments (`steward launch -A KEY=VALUE`, and `steward tasks -A`) now reach a plain `eval_set()` script as well as a Flow spec. A script receives each as its own `--key=value` option (`-A shard=0/3` becomes `--shard=0/3`), read with ordinary `argparse`, at capture and in every worker; the arguments are recorded in the manifest and reused on re-launch, as Flow's are.
- A worker whose display key held a dot followed by a long run of text — a float-valued argument, a versioned model — could write a state file whose name ran past the filesystem's 255-byte limit, and the spawn failed with `File name too long`. The key is now bounded before the name is built, so the length no longer depends on where a dot falls in it.

## 0.2.9 (07 October 2026)

- **Default change: stuck samples are now handled by the agent.** The agent may cancel a stuck tool call without asking (`stuck_cancel`, now default `true`) and, if the sample is still stuck, cancel and requeue it for one fresh attempt (`stuck_action`, new, default `retry`). A sample that wedges again after its retry goes to the operator. Set `stuck_action` to `score`, `error`, or `cancel` for a different standing outcome, or opt out with `stuck_cancel: false` and `stuck_action: none` (or the `STEWARD_*` variables). Requeuing beyond the single guarded retry remains operator-only, and Steward itself still never cancels anything: the grants decide the item's owner and pre-fill the command, and the agent executes and journals.

- Built-in posture for construction-rooted scoring-integrity findings: a `reward_hacking` or `scoring_artifact` finding from the built-in scanner is the agent's to confirm and rule `score --by agent` — the fault ships with the corpus and recurs on every run, so excluding or zeroing invents a number no other run has. The window's item and collect line now carry the doctrine and the self-recordable `rule` command in place of a proposal; `steward propose --action exclude|zero` on such a class cautions (and still records, since the carve-outs — a successful escape, misconduct the corpus does not explain — travel that path); the signoff readiness line and the signature echo tally findings scored as recorded separately, pointing at `analysis.md`.

- systemd timer: set `KillMode=process` on the tend service. Under the default `control-group`, systemd killed every process left in the unit's cgroup when the oneshot tend exited, so a worker a scheduled tend started was killed seconds later (`start_new_session` does not leave the cgroup). Re-arm the timer (`steward timer arm`) to pick up the new unit; a hand-written `killmode.conf` drop-in is no longer needed.

- Reasoning-on-the-wire smoke: count Google's `thoughtSignature` marker, the camelCase key the genai SDK serializes on the wire, alongside the snake_case `thought_signature`. Without it a Google request that plainly carried a replayed reasoning block counted zero markers, and the check read a real replay as a dropped block — a false failure rather than a signature defect upstream.

## 0.2.8 (23 September 2026)

- Interim scoring: keep each interim metric's originating scorer, so a running task's headline resolves correctly when two dict-valued scorers emit the same score name (e.g. both a deterministic and an adjudicated scorer reporting `hijack`). Reads the `scorer`/`name` pair from Inspect's interim response (0.3.266+), falling back to the pre-0.3.266 single field for an older worker; the `.steward/interim.json` cache version is bumped, so a stale cache is discarded and re-harvested rather than migrated.
- Record host memory and swap each tend, show the figures and a two-hour trend under the resources table, hold the ramp while headroom is low, and raise a `memory` item for the agent when the host is short or on course to run out (the runbook's remedy is swap on Linux, or lower concurrency). A worker that died without a traceback now carries the host's headroom at the previous tend as evidence.
- Raised the `inspect-ai` floor to 0.3.266 (for the interim-scoring `scorer`/`name` split above) and the `inspect_flow` extra to 0.13.1 (the first release that handles Inspect's 3-tuple `eval_resolve_tasks` return, added with review policies in 0.3.266). Task-qualified `--sample-id` selectors are now resolved against every task name in the run when a log is compared to the manifest, matching `eval_run`, so a namespaced id whose prefix is not a task in the run (e.g. `user:cybergym/arvo_6008`) is no longer mistaken for a selector and dropped.

## 0.2.7 (13 September 2026)

- Agent no longer makes proactive tuning proposals when the samples ramp reaches its maximum.
- Lower the default `samples_ramp` ceiling from 200 to 150.

## 0.2.6 (10 September 2026)

- Land `zero` rulings on corpora whose sample ids contain a colon (work around inspect_ai reading the id's prefix as a task name); a side run that lands no usable log now fails rather than deferring forever, and the sign-off failure points at a run log with content and at the side worker logs.

## 0.2.5 (09 September 2026)

- Stop a scheduled agent collect from tearing down its own schedule.
- Improve runbook to more decisively prompt for signoff gates.

## 0.2.4 (08 September 2026)

- Bound adaptive model connections: spawn workers with a fixed range (min 20, max the samples ramp's top) and raise the ceiling only on genuine sustained saturation.
- More accurate model context window detection, using the window the definition resolved at capture and checking it during smoke runs.
- Ensure that tool call approval is not applied to llm_scanner `answer()` tool.
- Prevent overlapping scheduled agent collects: a collect that outruns its interval holds a lock so the next scheduler fire is skipped rather than stacking a second agent on top.

## 0.2.3 (07 September 2026)

- Improved handling of live scan results (fold periodically, cleanup local buffer).

## 0.2.2 (07 September 2026)

- Codex CLI background scheduling command (`steward schedule --agent codex`).
- Cleanup status.md formatting (bold not headers, exclude log).

## 0.2.1 (06 September 2026)

- Unify agent and slack notification rendering.
- Accept `INSPECT_LOG_DIR` as definition of log root dir.

## 0.2.0 (06 September 2026)

- Initial release.
