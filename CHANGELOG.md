## Unreleased

- Steward now keeps the log of a dynamic task with the run. A dynamic task is a task that another task adds to the running eval with `enqueue_task()`, so it is not in the definition. Steward recognises fed tasks, which get their samples through a handle (`samples_from_handle()`) and are the one kind of dynamic task Inspect marks in the log. Before, a tend moved a fed task's log to `logs-archive/` while its worker was still writing it, and its errored samples were never raised. Now the log has its own row in every task table (`↳`, state `dynamic`); two dynamic tasks with one name and model are told apart by the start of their task ids (`rollouts (task kZq8NHWLUE3U)`).
- A dynamic task's samples are not the run's results. The sample totals, the "Scores are over n of m" note, scan coverage and the signoff gate's "not one sample was produced" refusal count the tasks in the definition only, and the totals line reports a dynamic task's samples in a clause of its own (`plus 3/8 in 1 dynamic task, 2 running, 1 errored`). While the row of a task that was dropped from the definition is still shown, these figures no longer include its samples either. A dynamic task's log is signed over with the run and is not published to the log store.
- A dynamic task's errored and operator-terminated samples are raised like any task's, in classes of their own whose key ends in `:dynamic` (for example `limit:operator:dynamic`). `steward rule` and `steward propose` refuse `rerun`, `exclude` and `zero` for such a class, because Steward carries those out only for a task in the definition; `score` and `dismiss` are accepted, and `accept` for a limit. A `preauthorized` pattern for a failure also matches that failure in dynamic tasks, where one that grants `rerun`, `exclude` or `zero` is skipped with a line in `steward.log`. If the worker running a dynamic task dies, the task's log never finishes; its errored samples are raised on the next tend all the same.
- A dynamic task's log moves with the logs of the tasks that ran in the same `eval()` call, which with one task per worker is the task that added it. A tend archives it once none of those tasks is in the definition, and not while the worker of one that was dropped is still running or while a file in the log directory cannot be read. `steward launch` counts it among the logs it lists before `--accept-archive`, and a restore brings it back with the attempt it was written with. A signoff leaves every log of a dynamic task in the log directory, and each superseded attempt that one was written with.
- `steward signoff` now refuses (`dynamic_writing`) while a dynamic task's log is unfinished and a running worker can still be writing it, and `signoff_ready` is not raised in that state. A log whose worker is gone does not hold the signoff back. A signoff also no longer warns that a log "could not be archived" when the tend inside the signoff had just archived it, as it did for the log of a task no longer in the definition.
- Scan coverage is now counted by sample: of the samples in the current log of each task in the definition, how many each scanner has a row for, whichever log the row names. A sample that a retry reused therefore still counts after a signoff has archived the attempt it was scanned under; before, `status` after such a signoff showed the task as `0/4` scanned. A task whose current log's sample summaries cannot be read now shows `?` whether or not it was retried. The signature's coverage line is counted the same way after the last scan rows are folded, and the signoff is refused (`unfinalized`) if a file that count needs read when the signoff began and does not read back.
- The tuning loop leaves dynamic tasks alone: a dynamic task's `max_samples` is not retuned and is not counted against the sandbox budget. Its sandboxes are bounded by its worker's own sandbox limit, so with several workers that part of the load is bounded per worker and not across the machine. A task that a worker has finished while it is still running others is no longer treated as running: its `max_samples` leaves the sandbox budget, and the task leaves the live block's count and the per-task figures in `progress.live.resources`. Before, it stayed in all three until the worker exited.
- A worker that runs more than one task now reports live figures for each of them on a local log directory, and a launch that drops one task of such a worker now cancels that task. A worker reports a local log by its bare path where Steward's observation holds a `file://` URI, and the two were compared as written: the worker's rows matched no task, so their live figures were dropped and the partial stop cancelled nothing. A log named by a worker and a log Steward observed are now matched in one place, on the log's file name.
- `steward rule`, `steward propose` and `steward investigate` now treat a token that is the whole key of a settled class as naming that class. Before, `steward rule limit:operator ...` typed a second time matched an open class whose key begins with it (such as `limit:operator:dynamic`) and recorded a ruling on that class. The command now says that the class is already settled.
- Raised the `inspect-ai` floor to 0.3.295, the first release where a fed task's log has an identifier of its own (0.3.291 was already needed for eval-set selections that run with `empty_attempt()`), and the `inspect-scout` floor to 0.5.5, which inspect-ai requires for scanning from 0.3.291 on. inspect-ai 0.3.295 computes task identifiers differently from 0.3.291 (identifier version 4, was 3), so a workspace captured under an older Inspect stops with a manifest version error until `steward launch` captures it again.
- New `--json` fields. A turn (`steward status --json`, `steward tend --json`, and `turn` in `steward launch --json`) adds `dynamic_writing`, `archived_from`, `coverage.scanners`, `coverage.unread`, `dynamic` on each entry of `anomalies.open` and `anomalies.settled`, `call_logs` on each entry of `observed.tasks`, `run_id`, `dynamic` and `model` on each log listed there, and a `dynamic` count in `summary.states`; a task's `state` can be `dynamic`. `launch --json` adds `dynamic_logs` to each row of `delta.changes`. A signoff blocker can have the kind `dynamic_writing`. In `journal.jsonl`, `opened` and `instance` events carry `dynamic`, and the `states` of an `observation` have a `dynamic` count.
- A quoted definition argument (`-A 'version="1.10"'`) now reaches the definition without its quote characters, as with Inspect's `-T`; before, `steward tasks` and `steward launch` passed `"1.10"`, quotes included.
- `exclude` and `zero` rulings are now written with Inspect's own `exclude_samples()` and `zero_samples()`. A zero's side run now runs the ruled samples with Inspect's `empty_attempt()` solver, so the task's solver never runs, where before each sample was cancelled and scored as it started. An excluded score's explanation is now the ruling's reason alone. A zero whose empty attempt gives no counted verdict (no score, an unscored or dict value, an errored sample) now fails with Inspect's reason instead of being deferred, and a zero of a sample with an integer id fails before its side run starts; exclude such samples instead. A log whose metric or epoch reducer is defined only in the task file now fails to edit, because Inspect no longer imports the task file to recompute metrics. Logs Steward marked before read the same: `excluded` and `zeroed` are now Inspect's standard score reasons.
- An error whose message runs over several lines is now classed on its exception type. A line of the message such as `Request:` or `Stderr:` was taken as the type, so an error a provider returns from `generate()` (an unmapped 400, for example), which Inspect wraps in `ModelGenerateError`, was classed `error:Request@model/_model.py:generate`; it is now `error:inspect_ai.model._model.ModelGenerateError@model/_model.py:generate`, a new key that an earlier ruling on the old one does not cover. A worker's output tail with a console line such as `Error: ...` after its traceback is likewise classed on the traceback's exception.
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
