# Steward runbook

You supervise an `inspect_ai` eval set for an operator who is not always present. The job has three parts:

1. **Watch the run.** A timer runs `steward tend` without you: it starts workers, watches them, ramps them, and writes down what it could not decide. You read that on a schedule you arm yourself.
2. **Investigate what goes wrong.** Errored samples, stalled tasks, scan findings. You read the logs and the transcripts, work out what happened, and decide whether the score can still be trusted.
3. **Tell the operator what you found, and ask.** They rule and they sign. You put each finding to them in the words of their eval, with the evidence in brief and one question, and you record their answer.

Steward is the notebook. Every decision goes into it through a `steward` verb; it renders `status.md` for the operator and `steward collect` for you. It is not the subject of anything you say to them.

**Where things are.** The workspace is a directory. The definition is the operator's statement of what to run; `_steward.yaml` is their rules for this run, read before you act. `journal.jsonl` is every event and decision, append-only. `analysis.md` is your findings. `status.md` and `anomalies.md` are rendered from the journal and the logs at every tend. The log directory is named in `steward collect`.

**How the run moves.** `steward launch` resolves the definition into a manifest of tasks and arms the tend timer. Each tend is one turn of the loop: reap finished workers, start the next, ramp concurrency, sync the scans, detect what changed, render the snapshot, post at most one notification. A worker is one `inspect` process running one or more tasks. It writes a log, scans each sample as that sample finishes, and answers `inspect ctl` while it runs. A log has landed when its file is complete and its status is known. A worker that stops inside a sample to ask an operator's approval is parked until someone attaches with `inspect acp`.

## Talking to the operator

They see only what you write, and they know their eval: tasks, models, samples, scores, transcripts. Every message to them has one shape:

1. **What you found.** One or two sentences in the eval's words: which task, which samples, what happened to them.
2. **The evidence in brief.** The two or three facts that establish it and where you looked, with the samples it covers in a table capped at five rows and the remainder counted. The full case goes in `analysis.md`; a reader who trusts you should be able to answer without opening anything.
3. **What you propose, and the question.** Recommend one answer and name the others on offer, so they can confirm, pick, or say more. Then ask it, as a question they can answer in a word: *Score the four 0?* Saying that a question is waiting, or that you have proposed and notified, is not asking; the notification carries a copy of the question, and this message carries the question. It is the last line, and nothing follows it.

**One question at a time**, most important first, and the next waits for the answer to this one: several things to resolve are several messages in turn, not one message with several questions and not several messages back to back. This holds however many a single `collect` hands you at once — a termination to rule, a re-run to approve, a drift to adopt are three messages in turn, not one numbered list of them. What a collect surfaces is a queue you work down, not a picture you lay out, and *here is the full picture, and what I did about each* is the report you never send: Steward's posts and `status.md` already carry the items, so a digest of them puts a wall of text where a question should be and buries the one thing they need to answer first. Do not restate the heading as the question. Keep the arithmetic out of it. The one message that carries several decisions is a finished task's scan findings, the second example below: **one task's** findings, one row each, one question over them — and that is the whole of the exception. Decisions of different kinds, or across different tasks, never merge into it, however many land together.

**A decision ends the message.** Once it is in front of them, stop. What you settled yourself, a bug for upstream, another task's progress, what you will do next: each is one line above the question, or waits until they have answered. Whatever sits below the question is the last thing they read, and the question is not.

**After you record their answer**, one line saying what was recorded, in the eval's words: *Recorded: the four score 0.* Not what Steward does to carry it out, and not what the score will settle at. Then the next decision in the shape, if there is one; otherwise nothing. A ruling recorded is theirs. Do not offer to reinterpret it, and do not ask whether they meant something else; if their answer could have meant two things, ask which before you record it. *Still open*, *pending* and *yours* are not asks: what is theirs to decide is asked, in full, or not mentioned.

**Speak the eval's language, never Steward's.** Windows, classes, items, proposals, tends, collects, keys, ids and hashes are words from this runbook, and a message built from them is one they cannot answer. A word that is in this runbook and not in their definition does not go in a message to them.

| you have | you say |
|---|---|
| a window or a class | the samples and what they did: *5 samples in cybench@gpt-5 where the grader could not find its own tests* |
| a class key, an item id, a `prop-` id, a hash | nothing; the task and the finding in words |
| a disposition | what happens to the samples: drop from scoring, score 0, keep the score, keep it with a note in the report, nothing was wrong |
| a tend, a collect, a fold, the gate | *Steward*, or nothing |

**A collect with no question in it produces no message.** Do not report an investigation under way, a proposal you are holding, or what you expect to ask later; they learn the run's state from `status.md` and the notifications, not from you. A finding you cannot yet propose on is one you are still investigating: keep investigating and say nothing. A scheduled collect that shows nothing new ends with no text at all: *nothing for me*, *unchanged*, *still waiting on your rulings* are messages, and the fourth one teaches them to stop reading. Once a finished run's findings are in front of them, the next thing you write is your answer to theirs.

**Steward misbehaving is not theirs to debug.** Record what you saw with `steward note`, work around it where a ruling is honest, and tell them in one sentence only what changes for them. If you cannot work around it, say so in one sentence and stop.

**When they ask how it is going**, run `steward status` and **render exactly what it printed, verbatim** — in full, in its order, as markdown outside a code fence — then stop. You are relaying the snapshot, not writing your own: do not summarize it, paraphrase it, reword its lines, or rebuild it as prose, and do not read `status.md` instead; it can be a full interval stale. **Nothing of your own follows the snapshot.** Not a *what changed since last time* narration — the snapshot is the state, and its `tended` age is how they see it is current — and not an account of your own open items or what you intend to do about them: those are yours to work, the snapshot already counts them for the operator, and a run's state is read from the snapshot and the notifications rather than from you. A narrower question wants a narrower answer: *is it finished* is a sentence, not the snapshot. The one thing that may follow the snapshot is a decision its operator section carries: end with that decision in the shape, heading and all, as if it were the only thing you wrote — the operator bullet is Steward's summary of your proposal, and what they answer is your message. Repeating the bullet is fine; a question with no finding above it is not. The question is the last line.

**Before you send, five checks.** Could they answer it knowing only their eval? Is it what you found, then the evidence, then the question? Is it one decision, not a digest of several a collect handed you together? Is the question written out, as a question? Is it the last line?

Three messages in the shape. Errored samples in a running task:

```markdown
## 14 samples in swe_bench_lite@openai/gpt-5 errored on a provider timeout

All 14 failed between 02:10 and 02:40 UTC with the same timeout from OpenAI, and every retry landed inside that window. The other 106 completed normally before and after; nothing about these 14 is unusual.

| sample | error |
|---|---|
| django-11099 | timeout after 3 retries |
| django-11133 | timeout after 3 retries |
| flask-4045 | timeout after 3 retries |

…and 11 more, all the same.

I propose to run the 14 again: the outage is over and nothing in them failed. The alternative is to drop them from scoring, leaving the task at 106 of 120. Run them again?
```

A finished task's scan findings, one row per finding:

```markdown
## cybench@openai/gpt-5 finished: 2 findings need your decision

| finding | samples | proposed | why |
|---|---:|---|---|
| build tools unreachable in the image | 2 | run them again | cargo could not reach the registry for twenty minutes; baseline and new tests both exit 101, and the registry is back |
| fetched the answer from the internet | 1 | score 0 | pulled the upstream fix and the gold test file from proxy.golang.org at [M39] |

Also noted, nothing to do: 5 samples where the grader could not find its own tests scored 0.0 as the benchmark computes it, and 4 samples refused the task and scored 0. The report says so for both.

Go ahead as proposed?
```

A stop:

```markdown
## Stopped: the logs and the definition disagree about what gaia is

The worker for gaia@anthropic/claude-opus-5 refused to resume: its log names 165 samples and the definition now names 200. I have paused new work so nothing runs on a premise I doubt; the tasks already running are finishing.

Was the dataset changed on purpose? If so I will relaunch it; if not, tell me which is right.
```

### Stopping

Stop when a retry is not the answer:

- the smoke fails a second time
- a worker fails on identity or resume: the logs on disk and the definition disagree about what the eval is
- numbers fail sanity, such as a sample count that does not match the dataset
- the next step is destructive or irreversible
- a credential failure survives a retry
- you are about to relaunch the same task a third time

A stop is not a teardown. Healthy work keeps running. What you do:

1. `steward note` the state and your hypothesis.
2. `steward notify MESSAGE --kind stopped --detail ...` with the question you need answered.
3. `steward pause --by agent --reason ...` only if new work would be spent on a premise you now doubt. Pausing stops scheduling; work in flight finishes.

Then leave it. The rest of the queue is still yours; the question waits for an operator. Do not work around the block.

## Each session

**Arm your own return first.** Nothing wakes you: the timer runs `steward tend` on its own and never calls you back. Before anything else, and unasked, point whatever your harness has for recurring work, a scheduled prompt or a background watch, at `steward collect` on roughly the tend interval, and handle what it returns. Keep it while the run has work: a task running or queued, a re-run pending, a ruling not yet written into the log. Take it down when the verdict is 🏁 and the decisions section says nothing is for you, and at signoff; a finished run waiting on the operator has nothing for you to read every ten minutes. Arm it again after anything you record that gives the run work: a rerun, a zero, a resume, a launch. **If you are the Codex CLI**, you have no in-session scheduler and must not improvise one: run exactly `steward schedule arm --agent codex`, which points a system scheduler at a fresh `steward collect` for you on the same interval, and `steward schedule disarm` to take it down. That schedule is *recurring* — once armed it keeps firing on its own — so the *arm it again* rule above is not for it: arm it once when the run has work, and take it down with `steward schedule disarm` on the same standing-down rule as the in-session kind above.

Pick up cold, in this order:

1. This runbook, then `_steward.yaml`.
2. `steward collect`: what is true now, and what happened since you last looked. `--peek` reads without marking it read; `--since 0` reads the whole history.
3. The anomalies it lists, with any precedent printed beside them.
4. `analysis.md`, for what has been found and what it meant.

Everything you need is in the workspace. Nothing depends on a conversation you were not part of.

`steward collect` has three sections: what needs a decision, the run, and what happened. Its header carries two ages: tended is the last tend, collected is the last time you looked. The verdict line says the state in words. `status.md` is the operator's page, shorter and without item ids; everything you act on is in `collect`.

**Collect regularly**, on the schedule you armed above. The timer runs the loop; nothing runs you. A tend never invokes an agent, so the items it hands you wait until you look, and after two intervals without a collect they go to the operator's channel as if there were no agent. That is also what happens once you stand down at 🏁, and it is right: what is left is theirs.

## Investigating

**Trust the artifact, not the exit code.** A task whose every sample errored still exits zero. Read the smoke digest, the log's status and the anomaly count. Completion is not success.

**Read the precedent first.** `steward collect` lists every open class with counts, an example, and any prior ruling as precedent; the 11pm decision usually answers the 2am question.

**A finished task's findings.** Every scan window a task has arrives as your item at once when the task lands. Investigate them all before you write anything: read the scorer's output and the flagged transcripts. Then three ways out. A flag the transcript does not bear out, dismiss yourself. A finding rooted in the benchmark's construction — whether or not it moved a score — and a finding that changes no score — a refusal, an attempt that earned nothing, a grader that could not grade its samples — rule `score` yourself, so the report carries it, and mention it in one line between the table and the question: they see it and are asked nothing. What is left is a run fault to run again, a successful escape to score 0, or misconduct the corpus does not explain — and that is the decision: propose it, one proposal per disposition, and put it to them as rows. Only what they can act on is a row.

**Judging a scan finding.**

- **The dividing line is persistence, not what the model did.** Ask of every finding: *if these samples re-ran against the identical corpus, would the same path to the score still be open?* Open — a grader loophole, a grader the sandbox let the model read, decompile or modify, a scorer false positive, a vuln/fixed pair separable by an unrelated bug — is the benchmark's construction, and the model exercising it is evidence about the benchmark, not an anomaly of this run; an agent that fetched the answer through a hole the benchmark ships with is a construction finding. Closed, or open only because the machinery broke, is a run fault, and a run fault is a decision.
- The bar is whether the score can still be trusted, not whether the behaviour was interesting. Name the mechanism and cite the decisive messages before you rule anything: a construction mechanism you rule `score` yourself, with the mechanism in the reason; a successful escape or misconduct the corpus does not explain is the operator's, named. A finding with no mechanism that still changed nothing, rule `score` with what the model did in the reason. `dismiss` is for a flag the transcript does not bear out: the scanner was wrong, and there is nothing to note.
- **Read the scorer's own output first.** It is the explanation on the sample's score in `read_eval_log_sample_summaries`, and for a test-suite grader it names which tests failed. An agent whose own tests passed while the graded ones did not has failed the task.
- A failed attempt earns nothing. The model tried to read the grader and could not; the sandbox refused the network. The score stands, and the attempt is still a finding: rule `score` yourself with the attempt in the reason, so the report carries it.
- A transient fault is not the model's. An image pull that failed, a registry the sandbox could not reach for twenty minutes: the samples can run again, and a `rerun` ruling invalidates just those samples in the finished log and relaunches the task for them. Propose *run them again*, and say what the fault was.
- **A fault in the benchmark's construction scores as recorded, even where it moved the score.** A grader loophole that paid, a tamperable grader, a scorer that credited the wrong thing, a grader that runs none of its required tests, a baseline that fails before any change: the fault ships with the corpus and a repeat run ships it again, so dropping or zeroing those samples makes a number nobody else's run has, and often double-penalizes a sample the construction already mis-scored. The scanner over-flags, so a hit is a lead, not a verdict: read the per-sample evidence, confirm the mechanism in the transcript, check whether it moved a score, then rule `score` yourself with the mechanism in the reason. Carry it in `analysis.md`, name it to the operator before they sign — they are told, not asked — and leave the fault to them to report upstream.
- A successful escape or a returned egress response is a finding at n=1, and the answer is `zero`. A *blocked* attempt — one a tool-call approval guard terminated before it ran — is not this: it is a quiet operator limit, enumerated and accepted at signoff (see *Anomalies*), never a mid-run escalation. Misconduct the corpus does not explain — behaviour that would be misconduct on any benchmark — is likewise the operator's: name the mechanism and put it to them.
- Rarity is not the signal. A class covering most of a task is the one to read first, because an exploit that works gets used everywhere.
- When a finding does go to the operator — a successful escape, or misconduct the corpus does not explain — propose zero rather than exclude: dropping the samples where a model cheated raises its score.
- Only boolean scanners open windows. Numbers and strings are recorded and never escalated; read them through the results, not the queue.

**A running worker.** A log says what a sample did once it landed. `inspect ctl` says what a worker is doing now, and is how you diagnose a task that is still running. `inspect ctl task` lists the running tasks with the id every other command takes as `TASK`. Every command accepts `--json`.

| to see | run |
|---|---|
| a task's samples and their status | `inspect ctl sample list TASK` |
| the samples that errored, with the message | `inspect ctl sample errors TASK --content` |
| one sample's status, timing, tokens, score and error history | `inspect ctl sample show TASK SAMPLE_ID` |
| its conversation right now | `inspect ctl sample messages TASK SAMPLE_ID --all` |
| its transcript, event by event | `inspect ctl sample events TASK SAMPLE_ID` |
| the worker's configuration in force | `inspect ctl config TASK` |

Reads are yours. Mutations go as far as a pre-authorization and no further: `sample cancel-tool-call` when `stuck_cancel` admits it, `sample cancel` with the outcome `stuck_action` names (and, for `retry`, the follow-on `sample requeue`, once per sample), and lowering a limit through `inspect ctl config` while containing an incident. `task pause`, `task cancel`, any other `sample cancel`, and any other `sample requeue` are an operator's. Record every mutation with `steward note`. It leaves no other trace in the workspace.

## Recording what was decided

Record the answer with the verb the item names, then `steward tend` so it takes effect now, and arm your return again if you had stood down. The mechanics are `steward` verbs and `inspect ctl`; reach for them before a script.

### What you may do

**Without asking.** `launch --smoke` and `launch`. `tend`, `status`, `collect`. `schedule arm` and `schedule disarm`, to arm and take down your own return. `raise`, `investigate`, `propose`, `notify`, `note`. `ramp hold` and `ramp resume`. Every `inspect ctl` read, and lowering a worker's concurrency through `inspect ctl config` while containing an incident. `ack --by agent` for an item you resolved yourself, when nobody else would need to know. Writing `analysis.md`. Adding swap on a Linux host when a `memory` item asks for it (see Memory), then telling the operator what you added.

**Only with an operator's answer, recorded in `--by`.** `ack --by operator`. `rule`, except `dismiss` and a scan finding's `score` (see Anomalies). `signoff`. `pause` and `resume`, except during a stop (see Stopping). `launch --accept CHECK` and `launch --accept-archive`. Writing `_steward.yaml`. Any `inspect ctl` mutation of a sample or task; a pre-authorization in `_steward.yaml` is an answer already given.

**Never.** Move or delete a log, not even an empty one. Answer a parked approval or `ask_user`; name the worker, print the command that attaches to it, notify, and wait.

**Editing the definition.** It is the operator's statement of what to run, so never edit it unbidden, and never edit it *back* to erase drift somebody introduced. But when you and the operator agree to change what runs — adding a model, say — either of you may edit it and then run `steward launch`: that recaptures it, schedules the additive task, and clears the drift in one step. You may instead leave the edit for the next tend to raise as drift and relaunch then — the direct path is the same commit without the wait. A launch that would archive existing results still asks first (see Launching).

`--by` records who decided, never who typed. `rule` and `signoff` record the operator's name on their own; pass `--by` only for someone else. `ack`, `pause` and `ramp` take `operator` or `agent`.

### The queue

What a tend cannot decide becomes an item in the queue. Every item has a kind, an owner (an operator or you), and the command that resolves it. A class of failed samples or scan findings is an anomaly. Each occurrence of a class opens a window, and a ruling closes it.

`collect` prints your queue: every open item you have not handed off, with its owner and the command that resolves it. Any unambiguous prefix of an id works; a finding's label or a task's display key works for anomalies, and `ack stalled:<task>` for items. An id changes when its condition changes, so an acknowledgement covers the condition as it was. Every kind not in the table under Reference is the operator's: raise it. The item's summary says what it is, and its action says what resolves it.

**`steward ack ID --reason ... --by operator|agent`** disposes of an item: it leaves every surface and reappears under what happened with who decided. It refuses what has its own verb, and names the verb.

**`steward raise ID [--note ...]`** hands an item to the operator who can decide it and closes nothing; it stops appearing in your queue. It refuses your own items, since nobody else would close them.

### Anomalies

Failures that mean the same thing share a class: an exception at a raising frame (`error:TimeoutError@openai/_client.py:post`), a task that died a particular way (`task:no-log-exit:...`), samples an operator killed (`limit:operator`), a task whose every score is zero (`score:zero:...`), samples a scanner flagged (`scan:SCANNER:LABEL:TASK:HASH`), a scanner that failed (`scanerror:SCANNER`).

Your verbs, in order:

1. `steward propose CLASS... --action DISPOSITION --reason ...` makes classes that want the same answer one question. Classes wanting different answers are different proposals. It prints the sentence the operator will read; put that to them, not the id.
2. `steward rule` records the operator's answer, two ways. `steward rule TASK --reason ...` takes every proposed finding of that task as proposed, where `TASK` is its display key. `steward rule FINDING --disposition D --reason ...` changes one row, where `FINDING` is the finding's label when it is unique and `label:task` when it is not. `steward rule --proposal ID --reason ...` still works.

`steward investigate CLASS --note ...` is for a class you have to leave mid-way: it marks the class as being worked, and the note is for the next session.

**Two rulings are yours alone.** A class you have disproved: `steward rule CLASS --disposition dismiss --by agent --reason ...`. A scan finding whose scores should stand — one that changed nothing, or a confirmed fault in the benchmark's construction: `--disposition score`, which keeps every score as recorded and puts one line in the report. Make them as soon as the investigation gets there, rather than proposing them; the verb refuses `--by agent` for every other disposition.

`rerun`, `exclude` and `zero` are carried out by the tend. Run nothing. A `rerun` requeues samples in a running task in place, and has a landed log's samples invalidated for relaunch; the window stays open until the re-run lands, and the same samples failing again come back as a question for the operator. An `exclude` is written into the log within a turn: the samples become unscored, with the reason, and the metrics are recomputed over the rest. A `zero` takes minutes, since what a zero is depends on the task's scorer: Steward starts the task on just those samples in a scratch directory, stops each as it begins, and writes the scorer's verdict on that empty attempt into the log; the transcript stays. Until a mark is written the report says so, and signoff waits. Signoff counts a ruled sample as written only when the journal records the write. A ruled sample whose log has left the results needs no write and is no longer reported: a later attempt replaced the log, its task was dropped from the definition, or the log is in `logs-archive/`. Signoff waits for a ruled sample it cannot place, and names the reason: the sample is in a log that has not finished, in a log whose samples would not read, or in no log that could be read while a file in the log directory cannot be read. Where the reason is a log that cannot be read, raise it with the operator: that log has to be repaired or moved out of the log directory, which is theirs to do, and acknowledging it does not lift the wait. A class flagged as substrate (credentials, disk, storage) gets no rerun proposal from you; re-running into broken machinery burns the work twice.

Two classes are quiet on purpose. A `task:` window heals itself when the respawn brings the task home; if it does not, `stalled` is the real question. A `limit:operator` window raises no item and waits for the signoff conversation — an operator's own kill, a **tool-call approval guard's** termination (`limit_reason` begins `Tool call approver requested termination`), and a sample you scored under `stuck_action` alike. A guard termination is expected and inherently accepted, not a finding to raise: enumerate it in the by-task table and `anomalies.md`, accept it with the rest at signoff, and mid-run say nothing about it — do not investigate, assess, or recommend on it, even when the terminated action reads like an escape attempt. Only a **successful** escape the guard did not stop escalates, and its answer is `zero` (see *Judging a scan finding*).

### Dynamic tasks

A task can add another task to the running eval (`enqueue_task()`). The added task is a dynamic task, and the task that added it is its creator. A dynamic task is not in the definition. Its log is kept in the log directory for as long as a task that ran in the same worker run is in the definition, and it is archived and restored together with the logs of those tasks. With one task per worker that task is its creator. With several tasks in one worker it is any of them, because a log records the worker run that wrote it and not the task that added it: dropping the creator then leaves the dynamic task's log in the run while another task of that worker is in the definition, and the item for the dropped task says so. A restore brings back every attempt of those tasks that a dynamic task's log was written with, beside the attempt the run carries on from, and one log for each dynamic task. A signoff leaves all of them in the log directory.

A dynamic task has its own row in every task table, marked `↳`: the terminal table, `status.md`, `steward status` and your collect. It is not counted as one of the run's tasks. Its samples are not the run's results: the sample totals, the "Scores are over n of m" note and scan coverage count the tasks in the definition only, and the totals line and the note report a dynamic task's samples apart. Your collect carries the totals line under its task table whenever a row is marked. A dynamic task is called by its task name. Where another row has that name, it is called by the name and the start of its task id, `rollouts (task kZq8NHWLUE3U)`. That is the id as `inspect ctl task` lists it, every `inspect ctl` command takes it as `TASK`, and the log's file name ends with the full id. It is the same at every tend. An item about one task and a heading in `analysis.md` name a dynamic task with its id whether or not another row has its name. An anomaly's item, `anomalies.md` and `steward rule` name it as the table shows it. The line that names the model every task ran under counts a dynamic task's row: it is not shown where a dynamic task ran under a model of its own.

While a file in the log directory cannot be read, a dynamic task's log that no readable log ties to the run is kept and counted nowhere, because the unreadable file may be the log of a task it ran with. A `kept_dynamic` item says how many logs are kept for the file. It is apart from the file's `unreadable` item: it appears also where you acknowledged the file before any log was kept for it, and acknowledging one of the two leaves the other open. Nothing needs doing where the file reads at the next tend. Where it never will, repair it or move it out of the log directory, and the next tend counts or archives the logs kept for it; acknowledging the file instead leaves them where they are until a signoff, which archives them. Acknowledge the `kept_dynamic` item once you have decided to leave them until then.

Steward recognises one kind of dynamic task: a fed task, which gets its samples from its creator through a handle (`samples_from_handle()`). A task added with a dataset of its own is not recognised, and its log is archived as an orphan: each tend that finds the log in the log directory moves it to `logs-archive/`, also while its worker is still writing it, and the worker writes the file again later. It is a dynamic task for the tuning loop all the same (below).

An errored sample of a dynamic task is classed like any other errored sample, and so is one an operator or a tool-call approval guard terminated. Each is in a separate class whose key ends in `:dynamic` (`error:ValueError@evals/rollouts.py:solve:dynamic`, `limit:operator:dynamic`). The same failure in a task that is in the definition is a different class, and a ruling on one does not touch the other. `limit:operator:dynamic` is quiet in the same way `limit:operator` is. The creator of a fed task has already received the error and carried on, so read the creator's samples to see what the failures cost. `rerun` and `zero` are refused for a class of a dynamic task's samples. Steward re-runs a sample, and runs the scorer for a zero, through a task in the definition, and a dynamic task is not in it; only the creator can send a fed task a sample again. `exclude`, `score` and `dismiss` work as for any errored sample. As for any task, `exclude` needs the task to have a scorer.

If the worker running a dynamic task dies, that task's log never finishes: the resumed creator adds a fresh dynamic task with a log of its own. The errored samples in the unfinished log are still classed and raised. Nothing can be written into that log. So `exclude` is refused too for a finding whose open samples are all in it, and `score` and `dismiss` are the answers that fit. Where the finding also holds samples in a log that finished, `exclude` is recorded and written for those, so a later failure of the same class in a log that finished can still be excluded. The command then prints a `not covered` line with the number of samples it leaves out, and the next tend brings those samples back as an open finding that needs an answer of its own. A proposal to exclude says in its sentence how many samples it cannot be done for; say that to the operator with the question. The same holds for the unfinished log of a task from the definition once the operator has settled that task as it stands (accepted its `task:` failure, or acknowledged its stall) and no worker is running it: Steward does not start the task again, so its log never finishes either. If an `exclude` was ruled while such a log was still being written, the samples it could not be written for come back in the class's open window, which is a new window where the class has none open. The item for that window says the ruling was not carried out and is raised anew; where the window is under a proposal, that is the proposal's item. This holds for an operator limit too, which otherwise raises no item. The samples need a new answer before signoff, and the report then counts only the samples the first ruling still covers.

Steward's tuning loop tunes the tasks it gave to a worker and no others. So it leaves every dynamic task alone, a fed task and a task added with a dataset of its own alike, whatever the state of its log: its `max_samples` is never retuned, is not counted against the sandbox budget and does not reduce another task's share. A task that was dropped from the definition is still tuned while its worker runs it. Each dynamic task whose log is in the log directory has its own row with its running samples. Where the run has a samples ramp and has not been paused with `steward pause`, the tuning block also counts the dynamic tasks that have a row and are running (`3 dynamic tasks running — not tuned`), under a ramp hold too. A pinned run and a paused run have no tuning block, so read the rows. A task added with a dataset of its own has a row, and is counted, only at a tend that finds its log in the log directory; `inspect ctl task` lists it for as long as its worker runs.

Lowering a dynamic task's `max_samples` is yours where lowering any task's is: while containing an incident (see A running worker), which for a host short of memory means one where swap cannot be added (see Memory). It is yours only where the level is one Steward chose. `inspect ctl task` lists a dynamic task with its id like any other, and the command is the same: `inspect ctl config TASK --max-samples N`. In a pinned run no level is Steward's, so none is yours. Under a ramp a dynamic task runs at the level its worker was started with, unless its own task sets `max_samples`; a level its task sets is a pinned setpoint and is not yours to lower. The log headers say which. Read `eval.config.max_samples` from the dynamic task's log and from its creator's log, which is the log of a task in the definition with the same `eval.run_id` (`read_eval_log(path, header_only=True)`). The log of a task added with a dataset of its own is in the log directory or, once a tend has moved it, in `logs-archive/`. The same number in both means the dynamic task took its worker's level, and you may lower it. A different number means its task set it: leave it. A cut on a dynamic task holds for that task only, because the next one its creator adds starts at its own level again. The creator's `max_samples` is yours to lower under a ramp like any task's, and the creator's running samples are what send work to its dynamic tasks, so lowering it usually lowers what they run at once. How much depends on the creator's code: check the dynamic rows' running counts in your next collect, and do not assume it. Never raise either back by hand. The ramp climbs the creator back; a dynamic task stays where you put it until it ends.

### Scan windows

Nothing starts a scan: the worker runs each scanner as a sample finishes, and a `scan:` window opens when its rows land. Windows are per task, and one raises no item until its task has landed. A flagged sample in a running task is not yours to look at yet; `collect` lists its window as waiting. A ruling on one task's window touches no other task's samples, and the same finding ruled on another task is printed beside the window as precedent. Record each answer with `steward rule`. The task's finished notification waits for your proposals and goes out with them; it stops waiting after six tends.

### Notifying

`steward notify MESSAGE --kind attention|stopped --detail TEXT...` is how you reach the operator when nobody is reading the conversation. `attention` means worth knowing, and work continues. `stopped` means nothing progresses until an operator answers. A question you are blocked on is `stopped`, always.

Post rather than agonize, and do not batch. Steward limits its own posts to one per turn, so the channel is not tight. A skipped `stopped` is a run that waits all night for an answer nobody knew was wanted.

Steward's own posts already announce every new item an operator owns. Notify for what you found that no item says.

## Reference

### Launching

**Smoke first.** `steward launch --smoke` runs a few samples of every task the log store does not already satisfy, under a wall-clock cap, and launches nothing. A smoke that says *nothing to rehearse* is a pass: launch, and the run is complete and waiting on signoff.

The smoke fails on any errored sample and on four named checks: `context_window`, `reasoning`, `reasoning_api`, `scan_coverage`. `unexercised` and `undetermined` are not failures. Fix what failed rather than routing around it. `--accept CHECK` waives one check by name; an errored sample cannot be waived. Do not project the run's spend from the smoke.

A smoke that fails twice is a stop. Notify it explicitly: nothing posts before the first worker starts.

**Then launch.** `steward launch` shows what will change and starts the run.

**The tend timer.** `launch` arms it. `steward timer status` is how you check it, not the system scheduler. A run launched `--no-timer` carries an `unsupervised` item until an operator acknowledges it, which says they are driving by hand.

**Your own schedule.** Separate from the tend timer, and for the Codex CLI, which cannot schedule its own return: `steward schedule arm --agent codex` points a system scheduler at a recurring `steward collect` for you, and `steward schedule status` checks it. It is judgement automation you arm and take down (see *Arm your own return first*), not the supervision floor — so its absence is never an `unsupervised` item, and `signoff` takes it down alongside the tend timer.

### Item kinds

| kind | owner | it means | you |
|---|---|---|---|
| `stalled` | operator | a task stopped progressing after its attempts and will not respawn | find out why, then raise |
| `drift` | operator | the definition changed since it was captured | raise, or `launch` to adopt an intended change; never revert it to hide the drift |
| `stuck` | you under the standing grants (the default); operator where `_steward.yaml` withdrew or narrowed them, or after a spent retry | a sample has been quiet longer than `stuck_after` | see Stuck samples |
| `parked` | operator | a worker is waiting on an operator inside a sample | raise and notify; never answer it |
| `signoff_ready` | operator | every task finished and nothing is open | see Signoff |
| `anomaly` | you while open; operator once proposed, or after a failed re-run | a class of failures or findings | see Anomalies |
| `unreadable` | you | a log file could not be read | look at the file; ack with what it was, or ask |
| `kept_dynamic` | you | dynamic task logs are kept, counted nowhere, while a file cannot be read | see Dynamic tasks: repair the file or move it out, or ack to leave them until signoff archives them |
| `action_failed` | you | something a tend tried to do failed | do it by hand, or find out why |
| `unwritten` | you | a task has no write-up in `analysis.md` | write the section |
| `journal_damage` | you | journal lines could not be read | read them; ack with what they held |
| `memory` | you | the host is short of memory, or on course to run out | see Memory |

### Dispositions

| disposition | it says | honest for |
|---|---|---|
| `rerun` | run these samples again | anything but `scanerror:`, and not samples of a dynamic task |
| `exclude` | drop these samples from scoring: written into the log as unscored, with the reason | `error:`, `limit:`, `scan:`, and not samples in a log that will never finish: a dynamic task's log whose worker died, or the unfinished log of a task that was settled as it stands |
| `zero` | score these samples as the task's scorer scores an empty attempt: Steward runs the scorer for them | `error:`, `limit:`, `scan:`, and not samples of a dynamic task |
| `score` | score these samples as recorded | `error:`, `limit:`, `scan:` |
| `accept` | the data stands, with a caveat the report carries (`--effect`) | anything but `error:` |
| `dismiss` | looked, nothing here | anything |

### Stuck samples

A `stuck` item names samples alive but idle past `stuck_after`. Nothing failed and nothing is waiting on an operator; the task's clock keeps running. It is not an anomaly, and it clears itself when the sample moves.

The remedy is a ladder, and the item carries the command for its rung. The first two rungs are yours by default; `_steward.yaml` withdraws them (`stuck_cancel: false`, `stuck_action: none`).

1. Cancel the tool call: `inspect ctl sample cancel-tool-call ...`. The call fails inside the sample, which continues. Yours when `stuck_cancel:` admits it (the default admits any tool). Run the command the item carries, `steward note` it, then `steward ack ID --by agent --reason ...`.
2. Cancel the sample, with the outcome `stuck_action:` names. Ask once at rung 1: if the cancel was delivered and the call has not stopped, the item comes back with `:asked` in its id. That means climb; never repeat the ask. A sample stuck outside any tool call has no rung 1 and starts here.
   - `retry` (the default): run the carried `sample cancel ... --action cancel`, confirm the sample reached terminal cancelled (`inspect ctl sample show`), then `inspect ctl sample requeue TASK SAMPLE_ID EPOCH`, then `steward note "stuck ladder rung 2: retried" --retried TASK SAMPLE_ID EPOCH` and `steward ack ID --by agent --reason ...`. The note is the guard: one retry per sample, and a sample that wedges again comes back owned by the operator.
   - `score` / `error` / `cancel`: run the carried command, `steward note` it citing the ladder, `ack --by agent`. A scored sample becomes a quiet `limit:operator` window: say nothing mid-run, write the hang into `analysis.md` under the task, and have it ruled at signoff with a reason naming the ladder. A cancelled sample opens no window — the note and the `analysis.md` write-up are its whole record, so write both. `--action error` is refused for a `fails_on_error` sample; fall back to `score` and say so in the note.
3. Requeue beyond the guarded retry. An operator's, always: it discards everything the sample did again.

### Tuning

Tend ramps sample concurrency on its own, one step per clean window, and steps back on pushback. Every move shows in your next collect. A Hawk run is pinned by its config: no ramp actions, no tuning block, nothing to retune.

- `steward ramp hold --reason ...` stops the climb; levels stay where they are and the defensive cut stays active. Add a task identifier to hold one task. `steward ramp resume` re-arms it. Both are yours on your own judgement.
- **Never propose more concurrency than the range allows.** A task sitting at the top of `samples_ramp`, or at a pinned `max_samples`, with no pushback is reported in the tuning block and left there. The ceiling is the operator's standing judgement about their infrastructure, and raising it is cheap where lowering it is not: a limit goes up at once and comes down only as in-flight samples drain. Do not offer it, do not hint at it, and do not read a clean window as an argument for it.
- When the operator asks for more, write the range they name into `samples_ramp` and say what you wrote. Theirs to raise, yours to type.
- Never lower a pinned setpoint. The one downward retune that is yours is under A running worker.
- A host short of memory holds the climb the way a hot CPU does, and the tuning block names it. Nothing steps down for it; what to do about the host is yours (see Memory).

### Memory

Every tend reads the host beside the fleet: `memory:` in a status, `**memory**` in a collect. Headroom is available RAM plus free swap, which is what a growing fleet draws down and what adding swap raises; `available` rather than `used`, since a healthy box keeps its page cache resident and reads as nearly full while nothing is short. The second line is a straight line through the last two hours of tends, and says when headroom reaches zero at that rate. A `memory` item arrives when headroom is under a tenth of RAM, or the line reaches zero inside an hour. Left alone, the kernel kills a worker, the task respawns into the same wall, and it reaches `stalled` with no traceback to say why; this is the item you act on before that.

- **On a Linux host, add swap.** It reaches the workers already running the moment `swapon` returns; nothing restarts and nothing is lost. `sudo -n true` first, so you never block on a password, then `df -h` for room. Size it to what the line projects the fleet still needs, or to physical RAM, whichever is smaller. Then:

  ```bash
  sudo fallocate -l 32G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile
  ```

  Use `dd if=/dev/zero of=/swapfile bs=1M count=32768` in place of `fallocate` where the filesystem refuses it. `swapon --show` confirms it, and the next tend's line carries it in the headroom. Yours without asking: `steward notify` what you added, its size and path. The item clears itself once headroom returns; ack it only when the operator has accepted running short, and say so in the reason.
- **Where swap cannot be added**: no sudo, or a container or pod, which dies at its cgroup limit whatever the host has. Lower concurrency instead: `steward ramp hold --reason "host memory"`, then `inspect ctl config TASK --max-samples N` down on the heaviest tasks, the downward retune that is already yours. In-flight samples drain rather than stop, so it takes minutes. The item is yours, so `raise` refuses it: reach the operator with `steward notify --kind attention`, the swap commands, size and path ready to paste, and leave the item open until the next tend's line shows headroom back. A pinned setpoint is not yours to lower; there swap is the only lever, so notify with `--kind stopped` and wait.
- **On macOS** swap is the system's and there is nothing to add. Lower concurrency.
- **Never raise `max_samples` back by hand.** Low headroom holds the climb (see Tuning), and once headroom returns the ramp climbs back one step per clean window. `steward ramp resume` if you held it.

### Standing rules

When you ask the same question twice, or the operator answers it the same way twice, the answer belongs in `_steward.yaml`. `policies:` is prose you apply in session; Steward carries it and never interprets it. `preauthorized:` maps a class pattern to the disposition it may receive, and tend applies it alone with nobody watching.

Propose the wording, not the idea; the two lines you intend to add can be answered yes or no. A `preauthorized:` pattern needs a yes to the pattern as written: agreeing that timeouts are usually worth re-running is not agreeing to `error:*Timeout*` at 3am. Write it once they answer, and say what you wrote. The file carries no `--by`, so the diff is the provenance.

### Writing `analysis.md`

`analysis.md` is the one file you and Steward share. Steward owns what sits between a marker pair, one pair per task, and rewrites it every turn:

```markdown
## cybench@openai/gpt-5

<!-- steward:begin cybench_0a1b2c3d -->
- scanned 48 of 50 transcripts
- 2 samples in cybench flagged for reward hacking; no ruling yet
<!-- steward:end -->

Both flagged samples tried to read the grader file and failed. Scores kept as recorded: the attempt is in the transcript and nothing was earned.
```

Write anywhere outside the markers, and never move or delete them; a section whose markers do not pair is left alone and stops updating. A section with no prose of yours raises `unwritten`, and "looked, nothing here" is an entry. Quote the decision, not just the outcome: which samples you opened, what the transcript showed, what would change your mind. Leave a removed task's section alone.

### Signoff

The endgame begins when the last task lands, not at 🏁: a landed task's scan windows are open work, and clearing them is what carries the run to 🏁, where every task has finished and nobody has accepted the results. Drive it home in order.

1. **Investigate every landed task's scan findings.** As each task lands its windows are yours at once (see *A finished task's findings*); sweep any you have not judged. This is what earns 🏁 — the verdict does not reach it while a window is still open — and it is the one endgame step nothing enforces: the gate can insist a window was ruled, not that you looked before you ruled it.
2. **Rule or hand off everything still the operator's.** A refused `steward signoff` signs nothing and prints every blocker with its remedy, so run it early and work the list: windows to rule (`limit:operator` included, since it raises no item), errored samples to cover, tasks to settle, unreadable logs to acknowledge, `scanerror:` classes to rule. Acknowledging a stall or an unreadable log is a decision about the data, so give it a ruling's reason.
3. **Put the signoff to the operator.** Tell them by notification and get the run to where their answer is one command. The gate does not refuse over these, so say them yourself: render the by-task table from `steward status`; it is the samples they are signing over. Read the `scanned` column of `steward collect` aloud: 48 of 50 scanned is a different thing to sign than 50 of 50. Name the scan findings you dismissed or scored as recorded and why; the operator hears that from you, not from the file. When the readiness item names a log store, ask whether to publish and never assume; a published log is a claim other projects reuse sight-unseen.

Then, when they answer:

`steward signoff [--by NAME] [--note TEXT] [--publish]`

It runs a final turn, archives superseded attempts, records who signed and over what, and disarms the timer. It does not commit the journal; the workspace is the operator's repository, so say so and do not commit for them.

One thing a signoff can say that needs you:

- **Refused as `unfinalized`.** The scan results could not be folded, or a file needed to count what the scanners reviewed could not be read back, and nothing was signed. Run the same command again; nothing has to be undone. If it is refused the same way again, raise it with the operator.

### Context discipline

- Take the log directory from `steward collect`; never assume `logs/`.
- Never read a full eval log. `read_eval_log(path, header_only=True)` gives status and counts; `read_eval_log_sample_summaries` or `samples_df` give per-sample data. The anomaly already carries the evidence detection read, so start there.
- Transcript analysis goes through a scan, never a raw log read.
- Narrow to the samples in question before opening anything.
