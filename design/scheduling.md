# Scheduling

**Status: settled. The process model, the worker pool, spawn order, all three concurrency knobs, scan cadence, and failure handling are decided; spend is declined outright.**

[execution.md](execution.md) establishes that the architecture is a pure function — `reconcile(manifest, inflight, log_dir) -> (actions, summary)` — and argues at length for its *properties*: testable, idempotent, driver-independent. It does not say what the function decides. This document is that half.

## 1. The process model

### 1.1 One task per process, by default

A worker runs one task unless the operator says otherwise. An earlier draft of this section said *always*, and the argument it gave for that is sound — it is just an argument for a default rather than for a prohibition.

**The binding argument is the GIL, and it is easy to wave away incorrectly.** Evals are usually described as I/O-bound, and they mostly are: a sample waiting on a model API costs nothing but a slot. But the work that is *not* waiting is all Python bytecode — transcript construction for long agentic runs, JSON serialization, `.eval` zip compression on write, non-model scorers, sandbox subprocess management — and that work is serialized within a process however high `max_samples` goes. **One process saturates one core.** Raising sample concurrency past that point buys queueing, not throughput.

Two further properties come free and are worth naming because each was argued for separately elsewhere:

- **Failure isolation.** One task per process means one crash costs one task. [hawk.md](hawk.md) makes this the headline benefit of Steward over a single-runner-pod model, where an OOM restarts the world.
- **Scheduling granularity.** The unit Steward spawns, reaps, retunes, and adjudicates is the unit the manifest enumerates. Nothing has to be mapped onto anything.

**What the prohibition got wrong is that all three of these are prices, and somebody else may be paying a larger one.** The GIL bounds a packed process's *burst* throughput; it costs nothing while its tasks are waiting on a model, which is most of the time. Failure isolation is real and is why the default is what it is. And granularity is preserved anyway — a packed worker still writes one log per task, so observation, adjudication, and resume are unchanged; only the process count moves. Set against that is a cost the prohibition could not address at all: a runtime charging an install and a secrets round trip *per process* (§1.2), where dividing the run is the expensive choice.

So the trade recorded in [workflow.md](workflow.md) — "fewer, larger workers pay less per-worker startup cost" against finer granularity — is real after all, and this section previously dismissed it by measuring the wrong quantities. Startup cost is seconds *per process*, which is minutes of a five-hundred-task sweep and unbounded when a frontend installs packages; the CPU ceiling is permanent but only binds on bursts. Neither dominates, which is why it is a knob.

### 1.2 Batching, opt-in

The selection document accepts a *list* of tasks so that one worker can host several. Steward writes one entry per task the pour gives that worker, which is one entry by default and the whole batch where the operator has asked for fewer processes than tasks.

**The motivation is startup cost, and it is the one thing the frontends cannot fix for us.** Flow's measured ~1.1s of pre-boundary work; Hawk's `uv pip install` and Secrets Manager round trip per invocation, unbounded on a cold environment or a config declaring `packages:`. Five hundred small tasks is around half an hour of pure startup, and no amount of upstream work removes it from a runtime whose per-process side effects are the point. Where that dominates, running the eval set whole and supervising the one process is the cheaper and the more honest arrangement.

**Batching does not solve slot idle, and is not offered as a fix for it.** That was the original motivation and it does not survive: the cost is `interval/2 ÷ mean task duration`, a fraction of a percent for the hours-long tasks Steward is for, and the two levers that address it directly — a shorter interval, a higher `max_tasks` — are knobs rather than mechanisms.

**One constraint the earlier draft named is now discharged rather than avoided.** *Batch only tasks sharing a model, or the process's initial limit is wrong for some of them* — this was true when `max_samples` was thought to be process-global. It is per **task** (§3.1), so a packed worker gives each of its tasks exactly the semaphore it would have had alone, and a batch may span models freely. The pour deals tasks round-robin across processes for an unrelated reason (§2.4).

**What packing costs is stated rather than discovered.** A process that dies takes every task it was running mid-flight, so width trades crash isolation for startup cost, monotonically. It is not as bad as it sounds — tasks the process already finished have landed their logs, and the rest resume from wherever they got to, so the loss is partial progress rather than work — but at one process the exposure is the whole run, which is precisely what Steward exists to remove. Hence the default of one, and hence this being an escape hatch rather than a tuning knob.

### 1.3 No sharding

The mirror image of batching is splitting one large task's samples across processes, for which the selection schema reserved a per-task `samples` field. **Steward will not do this.** A task always runs all of its samples in one process, and controls its own memory through `max_samples` from the inside.

The cost is accepted rather than hidden: a single very large task is bounded by one core, and no amount of hardware helps it. What buying that back would cost is a second granularity mechanism running alongside the first — multiple logs per task, a completeness predicate that reassembles shards, and adjudication that has to know which shard a sample came from. One unit of work, one process, one log is worth more than the parallelism.

This closes [configuration.md](configuration.md) open question 6.

## 2. The worker pool

### 2.1 Two knobs, and they are about different things

A run has a shape, and it takes two numbers to say:

| key | whose word it is | means | default |
|---|---|---|---|
| `max_tasks` | the definition's | how many tasks may be in flight at once, fleet-wide | unbounded — all of them |
| `max_workers` | `_steward.yaml`'s | how many worker **processes** those are divided into | unbounded — a process per task |

The ownership column is not decoration: `max_tasks` is a word `eval_set()` knows, so the definition says it and `_steward.yaml` refuses it, while fanning a run across processes is Steward's invention and has no other home ([workflow.md](workflow.md) §5.9). An unset `max_tasks` means *everything at once* rather than `eval()`'s one-at-a-time, which is the one place the fleet reads inspect's word differently and is stated in §3.1.

**Ownership decides the file, not the run.** One run may still say `max_tasks` without editing the definition — as `steward launch --max-tasks`, or as `STEWARD_MAX_TASKS` or `INSPECT_EVAL_MAX_TASKS` in the shell — because a Steward run *is* an `inspect eval-set` invocation and reads the environment that CLI documents ([workflow.md](workflow.md) §5.9, *Inspect's words*). What the rule forbids is the committed key, where a contradiction would ossify. The two surfaces differ in another way that follows from the same place: inspect's words are settable at `launch` alone, because a run's shape is decided when it is launched, where Steward's own are settable on every command that acts.

**`max_tasks` is the load; `max_workers` is only the packing.** Total concurrent samples is `tasks in flight × max_samples` and nothing else — `max_samples` is per task (§3.1), so a process running four tasks is four times the load of one running one, whether that is four processes or one. Steward owns both factors of the product, which is what makes the fleet's load on a provider deterministic rather than emergent ([workflow.md](workflow.md), *What Steward actually has to solve*). `max_workers` moves neither factor. It buys back per-process startup and costs crash isolation, and that is the whole of what it does.

An earlier draft wrote this identity as `workers × max_samples`, which was correct only while a worker was always one task. It is worth restating in the form that survives packing:

```
total concurrent samples  ≈  tasks in flight × max_samples
local compute             ≈  (processes × process cost) + (concurrent samples × sample cost)
throughput                ≈  concurrent samples on that model        [per rate-limit bucket]
```

A process costs an interpreter and its imports, once — or, for a frontend that installs packages, considerably more (§1.2). A concurrent sample costs a sandbox container, memory, and a slot, continuously. **Process count is usually the cheap axis; sample concurrency is the expensive one** — which is what makes a process per task the right default, and `max_workers` the knob for the runtimes where the first clause is false.

### 2.2 Launch everything, and let the operator bound it

Every pending task starts immediately, in a process of its own. Both knobs are unbounded by default, so an unshaped run has no queue at all and no two tasks sharing an interpreter.

**Neither default is derived from the hardware, and an earlier draft got that wrong twice.** Its first reasoning — *past core count another process buys no parallelism, because there is no core for it to run on* — misreads the workload. A worker is on the CPU in **bursts**: transcript construction, JSON serialization, `.eval` compression, non-model scoring. Between the bursts it is waiting on a model API and using no core at all. So ten workers on four cores is entirely ordinary; they rarely contend, and when they do it costs latency on a burst rather than throughput on the run.

Its second answer was a flat ceiling of ten, borrowed from `eval_set()`'s own `max_tasks` default. That is a defensible number and it is still the one to reach for; what was wrong was shipping it as the default, because **a default limit is a limit nobody chose**. A ten-task sweep is not helped by it, a five-hundred-task sweep is throttled by it, and in neither case did the operator say anything. Unbounded is the honest starting point: Steward runs what the definition asked for, and the operator narrows it when the machine or the provider gives them a reason to.

**The pour is four lines, and each knob is counted the same way — against what is already there.**

```
placeable = pending             if max_tasks   is None else max(0, max_tasks   - tasks in flight)
batch     = pending[:placeable]
processes = len(batch)          if max_workers is None else max(0, max_workers - processes alive)
            (dealt round-robin, and never more processes than there are tasks to put in them)
```

Reading either as "start up to N" on a later tend double-counts: eight tasks already in flight and five pending under `max_tasks: 10` places two, not five.

**They compose to four useful shapes**, and the two extremes are the ones worth naming:

| `max_workers` | `max_tasks` | 500 pending | |
|---|---|---|---|
| — | — | 500 processes × 1 task | the default |
| — | 10 | 10 processes × 1 task, 490 queued | the old ceiling, spelled properly |
| 10 | — | 10 processes × 50 tasks | startup cost cut fifty-fold |
| 1 | — | 1 process × 500 tasks | run it whole |

**`max_workers` alone queues nothing from a standing start**, which is the property that keeps the two knobs from being confused: given everything at once it changes how the work is packaged, not how much of it starts.

**It does queue on a later tend, and an early draft of this section said otherwise.** A selection document is written once, at spawn, so a live process cannot be handed more work — and a task that becomes pending *after* its siblings were placed has nowhere to go while every allowed process is still alive. A task that errors mid-run while its process carries on with the rest is exactly that shape. So both knobs can hold a queue back, which is why **the pour reports which one did** rather than leaving a reader to infer it from whichever key is set: with `max_workers: 1` and `max_tasks: 10` and one process alive, nine task slots are free and raising `max_tasks` buys nothing. `pour` returns `blocked`, and every renderer names the bound that is actually binding.

**A parked worker holds its slot.** A worker waiting on a human approval is alive and making no progress ([execution.md](execution.md), *The parked worker*), and its tasks count against `max_tasks` like any others. Excluding them would silently overrun the budget that number exists to bound — the sandbox is still up, the process is still resident, the model connections are still open — so the pour counts them as in flight, and `reconcile` must neither reap the worker nor schedule a replacement for its tasks. Packed, this bites harder: a parked process holds every task it was given, not one.

The consequence is intended rather than tolerated: enough parked workers slow a bounded fleet, and a budget's worth stops it. Nothing should proceed while decisions pile up unanswered, and a run that has stopped for want of a human is a clearer thing to be told about than one that quietly kept starting work nobody could approve. What makes it survivable is being *told* — a park is a notification, not a scheduling problem.

**Slot idle exists only where somebody asked for it.** With `max_tasks` set, a task finishing at t=0 leaves its slot empty until the next tend, costing roughly `interval/2 ÷ mean task duration`. For the overnight sweeps Steward is for, where tasks run for hours against a ten-minute interval, that is a fraction of a percent. The levers if it ever matters: **shorten the tend interval, or raise `max_tasks`** — not batching, which addresses a different cost entirely (§1.2). Packing makes one case slightly worse and it is worth knowing: a process frees capacity only when *all* of its tasks finish, so refill is coarser than it is at the default width.

### 2.3 Memory is assumed adequate, and the defaults now assume more of it

There is deliberately no memory term in either knob. Two reasons, and the second is the substantive one.

Nobody had measured per-worker memory, so any coefficient would have been invented. More importantly, **the quantity it would describe has since changed shape.** Every worker used to construct every task in the eval set, datasets included — so per-worker memory scaled with the whole manifest and grew each time someone added a task. A memory formula written then would have encoded the un-pruned world and been wrong on the day the thing it compensated for was fixed.

**Layer 2 pruning has landed, and that removed the scaling term rather than reducing it.** A worker now constructs only the tasks it was given ([configuration.md](configuration.md) §6.2). Measured on a 51-task set with one large dataset: un-pruned peak RSS went 0.33 → 0.39 → 0.52 GiB as heavy tasks went 1 → 2 → 4, while pruned it stayed flat at ~0.27 GiB. Per-worker cost is now proportional to the worker's own task, which is what makes a large manifest safe at the default shape.

**What is left is a constant per worker, and it is reported rather than assumed.** A worker still imports inspect_ai and loads its own task's dataset, and unbounded defaults still multiply that by the fleet width: a five-hundred-task sweep is five hundred copies of whatever that constant is, and asks the provider for `500 × max_samples` concurrent samples besides. Both are the operator's to narrow, and narrowing either is one key: `max_workers` cuts the copies, `max_tasks` cuts the provider load.

So the guard this section called for exists, in the form it called for — "a launch-time check against a measured figure, a guard rather than a term in the defaults". **Capture is the measurement**: it executes the definition and constructs every task, which is the most startup work anything does, so its peak RSS bounds a worker's and was taken while already being paid for. `launch` records it on the manifest and prints it against the width the run will reach; `status` repeats it. Nothing refuses and nothing defaults — the operator who chose unbounded keeps that choice and is told what it can cost.

**A ceiling rather than an estimate, which is a consequence of the paragraph above and is stated in the line.** Pruning means a worker builds its own tasks and capture builds all of them, so the two figures diverge exactly as the eval set grows — the case where they converge is the case where pruning does not fire, which is when an operator most needs the number. Reporting a bound and calling it one is the honest form; a figure labelled *projected* would be read as *expected* and be wrong by the width of the saving.

### 2.4 Spawn order transposes the crossing

Order only matters when pending work exceeds the ceiling — below it everything runs at once and there is no queue to sequence. When it does matter, the default is actively bad rather than merely arbitrary.

**The manifest arrives model-major.** `eval_resolve_tasks` loops models on the outside and tasks within, so a three-task, two-model sweep enumerates as every task on the first model, then every task on the second (verified against `sweep_evalset.py`). Spawning in that order is the worst available choice, for two independent reasons:

- **An interrupted run is uncomparable.** Stop at the halfway point and one model is complete and the other untouched — the arms cannot be set against each other at all. And interruption is not exotic here: a deadline, `steward stop`, and a projection that says forty hours instead of four are all in this design already.
- **One rate-limit bucket is saturated while the others idle.** Sixteen concurrent tasks on one model hammer a single provider's quota; sixteen spread across five models use five quotas. Model-major ordering is throughput-pessimal for the same reason it is science-pessimal.

The fix is not a reordering, which is what makes it easy to accept: **it is a transposition.** The user wrote a task order and a model order; the model-major nesting is `eval_resolve_tasks`'s choice, not theirs. Steward spawns task-major — preserving both sequences exactly as written, and flipping only the axis nobody expressed an intent about:

```
enumerated   mbpp@gpt5  gsm8k@gpt5  swe@gpt5  mbpp@opus  gsm8k@opus  swe@opus
spawned      mbpp@gpt5  mbpp@opus   gsm8k@gpt5  gsm8k@opus  swe@gpt5  swe@opus
             └── complete on both models ──┘
```

**No duration-based ordering.** Sorting the longest task definitions first would improve makespan — the long pole has to run regardless, and starting it first lets short tasks fill in around it rather than trailing after it — but it requires an estimate Steward does not have. `samples × epochs` is available and is the wrong granularity for precisely this comparison: a fifty-sample agentic task can outlast a five-thousand-sample multiple-choice task, so sorting by sample count across task definitions would be confidently backwards. Smoke deliberately does not time tasks, and prior-log durations would work but only on a repeat run. Better to leave the order the author wrote than to reorder it against a bad proxy.

**This closes the debt the ceiling left open.** Declining `eval_set()`'s model floor meant nothing guaranteed a slot per model — but spawn order applies to the initial launch, not only to the queue, so a task-major spawn puts at least one task per model in flight whenever `max_tasks` is at least the model count. Steward gets from ordering what `eval_set()` gets from its floor, with no second mechanism.

**Packing deals rather than slices, and this is why.** Once several tasks share a process, the pour has to decide which ones — and taking a contiguous run of the transposed order would hand one process every model of the same task. That is the first of the two failures above, reintroduced at process granularity: lose the process and the task is gone on every arm at once, which is exactly the uncomparable interruption the transposition exists to prevent. Dealing round-robin spreads each task's models across processes instead, at no cost, so the transposition survives packing rather than being undone by it. (Rate-limit spreading needs no help here — a packed process runs its tasks concurrently, so it is on all of its models at once whichever way they were cut.)

**One limit, stated rather than guessed around.** Steward cannot know the user's comparison axis. A sweep may vary models, task args, or solvers, and the manifest looks much the same in each case. Spreading by *model* is justified independently by rate-limit buckets, so it holds regardless; that it also stratifies the most common comparison is a bonus rather than the premise. For an args sweep on a single model, the transposition is a no-op and the author's order simply stands.

## 3. Setting the concurrency knobs

### 3.1 The three knobs have different scopes, and the difference decides everything

This was the most consequential thing to get right, because the docs treated all three as one "per-process budget that must be divided across workers", and they are not the same kind of thing at all:

| lever | scope | multiplies across workers? |
|---|---|---|
| `max_samples` | **per task** — `ResizableLimiter` per task in `_task_sample_semaphores` | **no** |
| `max_connections` | process-global pool, adaptive | yes, but self-correcting |
| `max_sandboxes` | process-global — *"sandbox concurrency is shared across the process's evals, not per-eval"* | **yes, with no feedback** |

The first row is the surprise, and it is what makes packing cheap. Because `max_samples` is per *task*, a worker gets precisely the semaphore each of its tasks would have had inside a single-process `eval_set()` run — so there is nothing to divide, whether it holds one task or fifty, and passing a definition's value through unchanged preserves its meaning exactly. It also discharges the constraint §1.2 used to carry: a batch may span models freely, because no task's limit depends on what it is sharing a process with.

What differs between Steward and `eval_set()` is *task* parallelism, and there Steward now writes the number rather than inheriting one. A worker's selection carries `max_tasks` equal to the size of its batch, unconditionally. That is not a preference: in selection mode `eval_set()` never reaches its own defaulting, so an unset value falls through to `eval()`'s rule — one task at a time for a single model, the model count for several — and a packed worker would run its batch sequentially with nobody having chosen that.

**The fleet-wide bound is the definition's `max_tasks`, and the two uses of the word must not be confused.** `resolve_max_tasks` reads it from the manifest — the command line first, then the definition, then unbounded — and it governs how many *batches* reconcile keeps in flight. It is never written into a worker: the number in a selection document is that process's own batch size, so the fleet number exists only in reconcile and a worker only ever learns its share. Reading the definition's value this way is also the one place the fleet reads an inspect word differently, and deliberately: unset means everything at once here, where `eval()` would run one at a time, because a fleet exists to run wide and silence is no preference rather than a preference for sequential.

### 3.2 `max_samples` — set explicitly, so it can be steered

Steward always writes an explicit `max_samples` into the selection. Explicit is the point: it is the difference between a `ResizableLimiter` the control channel can retune mid-eval and a `DynamicSampleLimiter` that tracks the model's connection controller and cannot be adjusted at all ([workflow.md](workflow.md), *Setting `max_samples` explicitly is what makes it a knob*).

**Retuning it is task-scoped, so a read comes first.** The knob is on the task's config, not the process's, and its selector is a `task_id` Steward does not know until it asks — so the tend's fleet listing is a precondition for moving the setpoint rather than an independent call. Two things make that free: the listing spans every process in one call, and at one task per worker the row that comes back is unambiguous without matching. The listing also reports `in_use` alongside the limit, which is what makes a *lowering* decision informed rather than hopeful — see §10.5 on why that direction is the slow one.

The cost is real and worth stating: leaving it unset would let sample concurrency ride the adaptive controller, which is genuinely better at finding the right level *within one process*. Steward gives that up because per-process adaptation cannot see the fleet, and coordination across workers is the thing only Steward can do.

**Three parties can have an opinion about the number, and they rank by how specifically they asked:**

| | |
|---|---|
| the **shell** this turn ran in — `STEWARD_MAX_SAMPLES`, or inspect's own `INSPECT_EVAL_MAX_SAMPLES` | wins outright — somebody typed it, now |
| the **run**, as `steward launch` resolved it into the committed manifest | next: typed for this run, and durable because no shell survives to the 02:00 tend |
| the **definition** | next: how many samples a task should run at once is a property of the eval, and its author knows the workload |
| **the ramp's floor (40)** | nobody expressed a preference |

The definition's row is the one that needed something from upstream, and it now has it: `eval_set()`'s capture records `max_samples` in the manifest's `options`, so a definition asking for 60 gets 60 instead of being silently replaced by Steward's 40. Before that field existed there was no read-side workaround either — a landed log records only the *effective* value, which is whatever Steward imposed.

**The run's row needed the other half of the same upstream change.** `options` records what the definition asked for — a runner already knows what it set and cannot otherwise learn what it displaced — so the run's own value lives in the manifest's `overrides` beside it, honoured by the capture that wrote it. That is what keeps the enumeration and the fleet in agreement: an `epochs` or `limit` override changes a task's sample count, and a manifest counting one run while the workers ran another would make every convergence check wrong without failing anything.

**"The definition" includes whatever frontend produced it**, which is not a quibble: Hawk's infra config sets `max_samples` unconditionally at a default of 1000, so every Hawk run occupies that row and is pinned, and none of §3.5 applies to it ([hawk.md](hawk.md)). Capture records the effective value and no provenance, so a framework default and an author's considered number are the same reading here — deliberately, because the alternatives are parsing each frontend's config to see who typed what, or a threshold above which a pin stops counting. Sample concurrency is a property of the eval whoever states it, and a frontend stating it is a policy that frontend has chosen.

The middle and bottom rows have to stay distinguishable, which is why Steward's default is not simply the initial value of the operator's setting. Collapse them and one of two things goes silently wrong: Steward's own fallback outranks a definition, or an explicit `--max-samples` loses to one. Neither is visible from the number that comes out.

Which row wins also decides the *regime*, and the difference matters more than the number. An explicit value — the operator's or the definition's — is **pinned**: somebody expressed a setpoint, and nothing moves it. The fallback is not a setpoint at all but the floor of the default ramp (`DEFAULT_SAMPLES_RAMP`, 40–200), and §3.5's loop climbs from it. 40 is deliberately modest because the ratchet is asymmetric — raising a limit takes effect immediately, lowering one only stops new acquires and waits for in-flight samples to drain — so climbing from a low setpoint is cheap and descending from a high one is not. A worker the ramp has climbed respawns at its climbed level rather than the floor: the level was earned against measured headroom, and a crash does not unmeasure it — clamped, though, into the range in force *now*, because the journal says what was authorized when the climb happened while `_steward.yaml` says what is authorized today, and a spawn answers to the second. Live workers are clamped the same way rather than only respawned ones: narrowing the range under a running fleet steps the tasks above it back inside, and that move is not gated like a growth step, because a level outside the envelope is not capacity being declined but authority already exceeded.

**The shell's row outlives the turn that typed it, alone among the settings.** `max_workers` and `max_tasks` are recomputed from scratch each turn and leave no residue, so one that is not repeated simply stops applying; `max_samples` decides the *regime* and the regime persists in the workers it spawned, so a pin that lapsed would leave the next tend climbing a level nobody was ramping and spawning the queue at the ramp's floor — the operator's number overridden twice, by a default they never chose, while nobody was watching. The pin is therefore recorded in the observation like everything else a turn ran under, and released by writing a `samples_ramp` *range* in `_steward.yaml`: the file that holds standing wishes, and the one instruction that cannot mean anything but *ramp this run*.

Only the *shell's* row needs that treatment, and the reason is what the row is: a variable exported in a terminal reaches the tend somebody typed and not the one a timer fires. The run's row is in the committed manifest, which every turn reads anyway, so there is nothing about it for the journal to remember.

### 3.3 `max_connections` — left adaptive, because AIMD coordinates itself

Steward does **not** divide `max_connections` across workers, and the reason is structural rather than a judgement call. The adaptive controller is AIMD: additive increase of 5% per clean round, multiplicative decrease of ×0.8 per rate-limit episode, with a 15-second cooldown that the server's `Retry-After` extends. Independent AIMD controllers sharing one bottleneck converge on a fair share of it — which is how TCP has shared links for decades.

So the provider's own rate limiting *is* the coordination mechanism. N workers each running their own controller against one quota will transiently overshoot together and then settle, and no allocation Steward could compute in advance would do better, because the quantity being discovered — what this account can actually sustain on this model at this hour — is not knowable in advance.

The defaults stay: `min 10, start 20, max 100` per process. The ceiling is a bound on *discovery*, not a promise of load. And it yields a precise signal for when it is the wrong bound: **a fleet pinned at max with no scale-downs is limited by the ceiling, not by the provider**, and that is when raising it is right.

### 3.4 Growing `max_samples` — rate limits are the signal, not saturation

Something has to raise 40, and the obvious signal is the wrong one. **A saturated sample limiter tells you nothing about headroom.** Sitting at 40/40 may simply mean eighty samples remain queued; it says nothing about whether sixty would run better. Saturation measures demand — which makes it a *precondition* rather than the signal: raising an unsaturated limiter reports as discovered capacity what was never asked for, so a step is only ever considered at the limit.

The signal is **the absence of rate limits** — no backpressure, or only light backpressure, given saturation, means the provider has room and `max_samples` should climb. That is observable rather than inferred: the config view reports each adaptive controller's recent scale changes, so a rate-limit episode leaves a visible multiplicative cut, timestamped, and "any cuts since my last turn" is a comparison.

[workflow.md](workflow.md) warns, correctly, that *rate limits are the wrong signal for the local ceiling* — a run can climb to 200 concurrent samples with no rate limits at all and still take the box down. That caution stands, and two local gates answer it. Sandboxes are bounded by construction: a step that would take the fleet-wide sum of setpoints past the machine's sandbox budget is never offered (§3.6), so following the provider signal cannot ask the host for containers it does not have. CPU is bounded by measurement: a worker whose window shows the process near a full core does not step, because the GIL means more samples buy queueing rather than throughput there — and a Python process at saturation is the one local resource the sandbox budget cannot see.

So the decisions interlock: **bounding the local resources is what frees the sample limiter to follow the provider signal alone.**

### 3.5 The signal is mechanical, and inside the envelope so is the decision

An earlier version of this section ruled the opposite way — `tend` reports, the agent decides — and accepted the cost in writing: *nothing ramps while no agent is in session*. Step 21 withdraws that acceptance deliberately, and it is worth recording both the original objection and what dissolved it.

The objection was never that the arithmetic needed judgement; it was that an autonomous ramp would be **a policy shipped in the binary that nobody chose**. That is answered by making the envelope the choice: the ramp acts only inside a range someone can see and set (`samples_ramp` in `_steward.yaml`, defaulted to 40–200 and disabled by any explicit `max_samples` anywhere), which is workflow.md's *authorize at 10pm, do not interrogate at 3am* made standing rather than conversational. And the accepted cost stopped being acceptable on its own terms: undershoot compounds (workflow.md §10.6), the hours Steward exists for are exactly the unattended ones, and a run left at a third of its viable concurrency all night is not a conservative outcome — it is the expensive one.

So `tend` acts, and every gate is mechanical. A step up is bought with a whole **clean window**: the limiter saturated (§3.4's precondition), zero scale-downs since the last turn, HTTP retries and sample errors flat, worker CPU under 75% of a core over the window, twenty minutes since the task's last step, the fleet-wide sandbox budget holding (§3.6), and no hold in force. A cut is bought with nothing: on *sustained* pushback — episodes in two consecutive windows, since a single episode is the adaptive controllers doing their own job — the connection ceiling is clamped to where the controllers already fell and the sample level steps back down, holds notwithstanding, because the cut exists precisely for when nobody is watching. Two loops, one discipline: **inspect's controllers move within bounds; tend moves the bounds.**

What the judgement list bought is not discarded — it is exactly what the **hold** is for. Whether an arm's anomalies make going faster a way to break more samples, whether pushback is really someone else's workload on a shared key, whether a deadline changes the risk appetite: `tend` cannot weigh those, and it does not have to, because the agent that can reads every retune in its next collection (each is a journal `action`) and freezes the climb with `steward ramp hold` — leaving the safety cut armed. The human keeps the two numbers only they may move: a pinned setpoint and the envelope itself, and capacity against either surfaces as a `tuning_proposal` rather than a move.

What `tend` owes the agent is therefore the narration and the evidence, and it delivers both: the tuning block carries each task's level and whatever gates its next step; the history carries every move with its reason; and the same reason lands in the eval log through the control channel's provenance, which is what makes an unattended retune reviewable afterwards.

### 3.6 `max_sandboxes` — a machine budget, enforced as a cap on the fleet's sample setpoints

Sandbox concurrency is process-global, so N workers means N independently-computed limiters — and unlike connections there is **no backpressure signal whatsoever**. A provider says 429; a Docker host says nothing until it thrashes or the OOM killer arrives. Over-allocation is discovered by the box falling over.

Whether that matters depends entirely on where sandboxes run, and Inspect already draws the distinction as a first-class API rather than something Steward must infer from a provider name:

```python
# SandboxEnvironment base — every provider that does not override it
def default_concurrency(cls) -> int | None:
    """Default max_sandboxes for this provider (`None` means no maximum)"""
    return None


# DockerSandboxEnvironment
def default_concurrency(cls) -> int | None:
    return 2 * (os.cpu_count() or 1)
```

**`None` means elastic; an integer means host-bound.** k8s and every non-overriding provider are correctly elastic by default, and Docker declares a host budget. That is exactly the split [workflow.md](workflow.md) draws by hand in its sandbox table, available programmatically.

**The hazard is the multiplication, and the shape of the number says why.** Docker's `2 × cores` is plainly a statement about what one *host* supports — but it is applied per process, and Steward runs a poolful:

| box | containers requested |
|---|---|
| 16 cores | 10 workers × 32 = **320** |
| 64 cores | 10 workers × 128 = **1,280** |

A flat ceiling makes this linear in the worker count rather than quadratic in cores, which is a real improvement over the cores-derived ceiling an earlier draft assumed — 8,192 on a 64-core box became 1,280. It does not make it safe: 1,280 is still ten times what the provider says the host supports.

**Earlier drafts answered the multiplication with division** — `budget ÷ workers` handed out per process at spawn — and immediately owed a corner-case ledger: a floor-at-1 rule that over-allocates whenever the budget is smaller than the pool, a per-sandbox-type split so Docker tasks and k8s tasks do not share a budget only one of them draws on, and two capture-schema additions before any of it could see its inputs. The tuning loop ([§3.5](#35-the-signal-is-mechanical-and-inside-the-envelope-so-is-the-decision)) dissolved the division by touching the same quantity from the other side: a task's containers never exceed its running samples, so **bounding the fleet-wide sum of `max_samples` setpoints bounds total containers** — and the ramp already owns those setpoints. The rule as built:

> **Effective host budget** is the definition's `max_sandboxes` if it set one, otherwise the largest per-process limit the workers themselves report over the live config read — which is the provider's `default_concurrency()`, and per the shape argument above a statement about the host. `None` is elastic and caps nothing. A ramp step is admitted only if the sum of setpoints across every task reporting a sandbox limiter, plus the step, stays within the budget.

**The budget binds in three places, because refusing to climb is only one of them.** An earlier version of this section stopped at the admission rule above, and that left the failure it was written for untouched: a fleet does not *climb* into the multiplication, it **starts** there. Every worker spawns at the ramp's floor, the floor knows nothing about the host, and ten tasks at 40 against a budget of 28 is the same 10× overshoot the table names — reached before the ramp is asked anything. The admission rule then declines every step and reports the budget as binding, which is an accurate account of a machine already over-committed and does nothing about it. So:
>
> - **at spawn**, `reconcile` clamps a worker's starting setpoint to an even share of the budget;
> - **at every tend**, a fleet whose setpoints already total more than the budget is cut back to that share — gated like the narrowed-range reduction and not like a step: no window, no spacing, no hold, because a bound already exceeded is not capacity being declined;
> - **at every step**, the admission rule above, which is what keeps it there.

**The share is free to land below the ramp's floor, and has to be.** A budget of 28 across ten tasks does not divide into a floor of 40, so a cut clamped at the floor would leave the host exactly as over-committed. The floor is where *discovery* starts, not a promise the machine can afford it — and the ramp climbs back out through the gates as tasks finish and the sum falls. This is the one move in the loop that goes under the floor.

**Spawn needs the number a tend earns, so the tend writes it down.** The budget is readable from a running worker and the spawn decision is taken before that turn's live read, so an undeclared budget is unknown on the first tend and recorded in the observation for the next one. A definition that declares `max_sandboxes` needs none of that — capture put it in `options`, and it is known at launch. The exposure that remains is one tend of a first spawn under an undeclared budget, which is the price of the number living in the provider.

Enforced at every decision rather than divided once at spawn, which is what retires the corners. Nothing is handed out, so there is no floor-at-1 to over-allocate through — when the ramp floors alone already exceed the budget, the ramp never steps and the tuning block names the budget as the binding constraint, an honest report where the division had a silent overshoot. Per-type bookkeeping is unneeded because each task's own live read says whether it is host-bound: an elastic task reports no limiter and simply never enters the sum. And drain-phase redistribution follows by arithmetic rather than policy ([§3.7](#37-when-a-worker-exits-nothing-needs-redistributing)).

**What the sum-cap deliberately does not do is lower a pinned setpoint** — not at the spawn clamp either, which is checked against the ramp being in force at all. A definition that pins `max_samples=200` on ten Docker tasks can still ask the host for more than the provider says it supports, and those are ten numbers a person chose against a budget the same person owns: the class of contradiction Steward reports rather than resolves. The distinction the clamp turns on is `resolve_max_samples`'s own — under a pin the level is a *setpoint* somebody wrote, under a ramp it is a *starting point* Steward picked, and Steward may correct its own starting point without asking.

**Dynamic tasks are outside the tuning loop: not retuned, not charged to the budget, and not counted when it is divided.** A dynamic task ([execution.md](execution.md) §5.9) has a sample limiter of its own, and it is a real knob: the control channel retunes it like any task's, and for a fed task it bounds how many of the samples its creator sent run at once, each of which may hold a sandbox beside the one its creator's sample holds. The loop still leaves it alone, because the sum-cap stands on three things that are true of a manifest task and not of a dynamic one.

- *The level is Steward's to move.* A fed task takes its own `max_samples` where its author set one, and otherwise the `max_samples` its worker was spawned with (not the level the ramp has since moved the creator to). Nothing in a live row says which, and the first is a pin of exactly the kind the paragraph above leaves alone. The log headers do say: each log records the level its task started at (`eval.config.max_samples`), a creator's is always the one its worker was spawned with, because a run's value overrides a task's own for every task but a fed one, and so a fed task's log with a different number is a fed task that set its own. That comparison is what the runbook gives the agent, who lowers a dynamic task by hand where the loop does not. It cannot tell a fed task that set the very number its worker was spawned with from one that set nothing, and treats both as the worker's level.
- *The set of tasks is fixed.* Bounding the sum of setpoints bounds containers because the tasks are the manifest's. A creator adds tasks whenever its code says so, and each arrives at the worker's spawn-time level, so a cut made at one tend is undone by the next task added and bounds nothing in between.
- *An even share per task is a fair division.* One fed task per creator sample is an ordinary shape, and each such task runs a handful of samples under a setpoint it never reaches. Counted as tasks of the fleet against a budget of 28, one dynamic task halves its creator's setpoint, five take every setpoint to 4 and twenty-seven take every setpoint to 1 — the creator's included, which then climbs back only through the gates — while the samples that could hold a sandbox were never more than the worker's own limiter admits.

That limiter is what bounds a dynamic task's sandboxes. Sandbox concurrency is process-global, one limiter per sandbox provider, so a creator and every task it adds share one worker's limiter, and its limit is the number the budget is: the definition's `max_sandboxes`, or the provider default the budget is read back from. One worker cannot hold more of a provider's sandboxes than that, whatever it adds. **What this gives up is the fleet-wide bound for that part of the load**: across several workers, the sandboxes held by dynamic tasks' samples are bounded per worker and not by the sum, so W workers whose dynamic tasks are sandboxed can together hold up to W times the budget. It is reported and not resolved — the tuning block says how many dynamic tasks are running untuned — for the reason a pinned setpoint is: the number is not Steward's. The block is the ramp's account, so the count is printed where a ramp is configured and the run is not paused; each dynamic task's own row carries its running samples in every run. The knob that could resolve it is the process-scoped `max_sandboxes`, which bounds a worker whatever it adds; steering that is the division this section retired, and it would be reopened for dynamic tasks only.

**The test is whether a running worker was given the task, and it is asked of the worker record and not of the log or the task's state** (`InFlight.running_identifiers`). What the loop steers is the setpoints Steward chose, and Steward chose one for exactly the tasks it handed to a worker: they are fixed in the worker's selection when it is spawned, recorded in the in-flight record, and read back from the process itself where that record was lost. Every other row a worker reports is a task one of its tasks added. No property of a log says the same thing. Inspect marks the log of a task fed through a handle and does not mark the log of a task added with a dataset of its own, which reads like the log of any task the definition does not name; and a relaunch that drops a creator while its worker is still running makes orphans of two kinds of log at once, which are on opposite sides of the loop. The creator is a task a worker was given: its setpoint is one Steward chose and its samples hold sandboxes until the worker stops, so it is still tuned and still charged, as any task a relaunch dropped is. Its dynamic tasks are no more Steward's to tune than they were a tend earlier: charged as tasks of the fleet they would cut every setpoint, the kept tasks' in other workers included, for the minutes the dropped worker takes to stop, and those tasks would then climb back only through the gates. So neither the state `dynamic`, nor the mark in the log, nor absence from the manifest is the test. A task added with a dataset of its own is therefore left out like a fed one, although its log is not kept with the run ([execution.md](execution.md) §5.9). Its level is never its author's (a run's value overrides a task's own `max_samples` for every task but a fed one, so it runs at its worker's spawn-time level), but the other two reasons above hold for it unchanged, and charging it would cut the run's own tasks for a task the run discards. The count the tuning block prints is over the rows the test leaves out, and over the ones whose worker reports them running. A row is named by the log it writes, so a task added with a dataset of its own is counted at a tend that finds its log in the directory and not at one that finds it already archived. A finished task is not counted either: a worker goes on listing a dynamic task it has finished until its `eval()` call ends, and a creator that has finished with three hundred of them is not running three hundred. And a dynamic task's rate-limit pushback is not lost with its window: the connection ceiling is the process's, so a cut on a model only a dynamic task's row names is charged to every task of that worker, as a cut on a role model is.

Of the two capture-schema gaps the division was blocked on, one landed and one dissolved: `options` now carries `max_sandboxes`, and the per-task sandbox *type* is unneeded because the live config read reports each task's effective limiters directly — Steward reads what the provider decided rather than re-deriving it from a type name. The selection-document override went the same way: nothing needs setting at spawn because nothing is divided at spawn.

One wrinkle flagged here and fixed upstream: Docker's `default_concurrency()` called `os.cpu_count()`, which reports the host's processors rather than a container's cgroup quota. A pod limited to 2 CPUs on a 64-core node reported 64, so the budget Steward reads back off the workers was 32× the truth in precisely the deployment where over-allocating kills the pod ([hawk.md](hawk.md)). **[inspect_ai#5164](https://github.com/UKGovernmentBEIS/inspect_ai/pull/5164) reads the real number** — the CPU quota from the cgroup filesystem and the CPU set from the affinity mask — for `max_sandboxes`, the docker CLI limiter, and `max_subprocesses` alike. The inflation happened inside the provider, so it was Inspect's to fix, and the correction arrives in the number Steward already reads. (Hawk's `memory_monitor` was the cited precedent and turned out not to be one: it polls the cgroup for memory and for CPU *throttling* counters, and never reads the quota.) In a Hawk pod it is moot regardless, because the infra config sets `max_sandboxes` explicitly and the default is never consulted.

### 3.7 When a worker exits, nothing needs redistributing

As a run drains, capacity frees. The question of what to do with it dissolves, and it is worth saying why, because "rebalance on completion" sounds like a scheduler obligation and is not one here.

**Redistribution presupposes an allocation, and none of the three knobs is one.** `max_samples` is a per-task level the ramp grows on a signal, not a share of a fleet total — and the drain phase is already handled by the mechanism above, because fewer live tasks means less rate-limit pressure, which is exactly what a clean window measures. Adding a rebalancing rule would be the growth rule under a second name, with a second set of thresholds to disagree with the first. `max_connections` is per-process and adaptive; each controller finds its own level and a shared 429 is what coordinates them. Neither has anything to hand back.

**Slot reuse is real but only applies when there is a queue at all** — the pool ceiling binds only when pending tasks exceed it, which a small sweep does not and a large one does from the first tend. When it does bind, a freed slot takes the next task in spawn order. That is backfill, not rebalancing, and it needs no policy beyond the order already chosen.

**`max_sandboxes` was the one genuine allocation in earlier drafts, and [§3.6](#36-max_sandboxes--a-machine-budget-enforced-as-a-cap-on-the-fleets-sample-setpoints) dissolved it.** The budget is enforced as a cap on the fleet-wide sum of sample setpoints rather than divided into per-worker shares, so completion frees capacity by arithmetic: the finished task's setpoint leaves the sum, and the next clean window lets another task's ramp spend the headroom. It leaves when the task finishes and not when its worker exits, which differ wherever a worker runs more than one task: Inspect keeps a finished task listed, with its limiter still registered, until the whole `eval()` call ends, so the loop reads the row's status and takes no signals from a task its worker reports `completed`. There is no share to hand back, no denominator to choose, and no patch to send — the ramp *is* the redistribution. (An earlier version of this section chose an outstanding-tasks denominator precisely so that every repatch was a raise; the asymmetry it was protecting — raise at once, lower only as in-flight work drains — now lives in the ramp's own cut-fast, restore-through-the-gates discipline.)

## 4. Scanning is not scheduled — it rides the workers

[execution.md](execution.md) §4.2 settles where scanning happens: in the worker, per sample, as each sample settles, with the runner owning only the lifecycle bracket. That dissolves what this section used to decide. There is no spawn decision, no drain queue, no pass to size — the questions this section answered (spawn immediately? one log or a batch?) were all questions about a scan *process*, and there is no scan process.

What the earlier answers argued for, the new shape delivers by construction rather than by policy. *Spawn immediately, because latency pushes discovery toward signoff where a re-run costs the most* — latency is now zero: a sample's row lands moments after the sample does, and a finding a scanner can see mechanically exists before the run is half over. *A scan takes no worker slot* — there is no slot to take. *The backlog batches itself* — there is no backlog. The one-terminal-pass design this section rejected outright stays rejected, now vacuously.

### 4.1 What is still scheduled: the fold and the finalize

Two short operations remain on the tend, both inside the claim because both are shared-state writes:

- **The sync**, which folds the workers' buffer into the compacted parquets so results are readable mid-run (`scan_results_df` never reads the buffer). Cadence is per tend when the buffer has grown; the re-merge cost grows with the campaign (only a final `complete=True` sync cleans the buffer), which is measured before it is engineered around (execution.md §12 item 22 holds the relief).
- **The terminal finalize**, after adjudication and log cleanup settle — the ordering constraint execution.md §4.4 states. It is bookkeeping in seconds-to-minutes, not the long serial job the rejected terminal-pass design would have made it.

### 4.2 A scanner error is recorded data, not a process failure

The failure taxonomy sharpened when the pass disappeared. A scanner that errors on a transcript is captured per `(scanner, transcript)` — a `scan_error` row and an `_errors.jsonl` entry — and the worker's eval is untouched; the design's failure rule applies unchanged in that nothing retries automatically. These class mechanically like sample errors, keyed on scanner name plus exception type ([workflow.md](workflow.md), *A scan result is a measurement*), which preserves — and refines — the distinction the one-log pass was praised for: "scanning is broken" is a class spanning transcripts, "this transcript breaks the scanner" is a class of one, and the evidence now arrives per transcript rather than per pass.

**Built as `scanerror:{scanner}:{type}@{frame}`, and the key comes from the traceback alone.** Scout writes three error columns and only one of them classes: `scan_error` is `str(ex)` where the shared parser wants `repr(ex)`; `scan_error_type` is the literal string `"refusal"` on every error row regardless of what threw; `scan_error_traceback` is a real `traceback.format_exc()` and reads exactly as a sample's does. It is a full anomaly window — same investigation, same rulings, same signoff gate — with one row of the honesty matrix of its own: **`rerun` is refused**, along with the three sample marks. The samples are fine and only the reading of them failed, there is nothing to requeue, and the retry a re-scan would need is scout's resume rather than a respawn, which Steward has no verb for. `accept` and `dismiss` are the answers.

What a dead *worker* leaves is a coverage gap, not a scan failure: samples logged but never scanned are picked up by the respawned worker's resume-scan path, and until then the gap is visible — `status` reports coverage (recorded rows against landed samples) honestly rather than reporting a drain that silently skipped something.

**Coverage is recorded rows against landed samples, and the resume is where it gets hard.** The numerator is free — every scan row already names the log it came from and the transcript it is about, and the tend already holds the map from log basename to task, so it accumulates inside a pass that was already happening. A transcript counts as recorded once **every** scanner has answered for it, which is upstream's own resume predicate rather than a rule invented here: a sample two of three scanners reached is one the third will be sent back for. An *errored* row still counts, because that failure is already reported as its own class above and counting it twice would put one problem in two places that disagree about what to do with it.

The denominator is the log header's `total_samples` — exact, and exactly wrong for one shape of task. After a retry the new log carries the samples that already succeeded, keeping their uuids, while their scan rows still name the **superseded** file. Counting rows per log undercounts by the whole reused population; counting them across logs hides the re-runs nothing has scanned yet behind samples that have left the results. The only identity that survives a retry is the sample uuid, and no header carries it. So a task's coverage is defined on uuids: of the sample uuids its current log holds, how many each scanner has answered for, whichever log the scan row names. The log a row names is a shortcut to that and not the key, because the named log is not always in the directory: a signoff archives a superseded attempt, and the rows of the samples a retry reused from it then name a log that has left (a later signoff, a relaunch, and the tend after a signoff all meet such rows).

The uuids are consulted only where the shortcut is not exact. A row that names a task's current log is about a sample in that log, and for most tasks every row does: the count of rows is the answer. Two kinds of task have their numerator intersected against what the current log actually holds. One is a task that has an earlier attempt in the directory and scan rows under its logs. The other arises only while some scanner has rows naming a log that is not in the directory: every task for which that scanner's rows under the task's own logs fall short of its samples, since those rows may be about its samples. A row naming an orphan's or a dynamic task's log that is still in the directory is dropped. Rows naming a departed log last until the terminal finalize prunes those whose sample is in no log left in the directory, so a run that archived a scanned task's logs mid-run (the task was dropped or edited at a relaunch) holds such rows on every tend until it is signed.

**Coverage reads no log to get the uuids, so no read can fail at the moment of counting.** A log's uuids are in its sample summaries, and the tend already reads every settled log's summaries exactly once, to classify its samples (the read discipline stated in `_evalset.instances`), and remembers what it read in the classification cache. The uuids are kept by that read and in that cache. A task is in the coverage only once its current log has results, and a log with results is settled, so the uuids of every log coverage counts over are already in hand: on a tend, on a `status`, and when signoff counts after its terminal finalize, which looks them up in the cache its own turn just wrote. A read made only for coverage would be a second read of a file already read, paid every turn, and its failure would be a new way for a figure to be wrong: one store timeout would show a task as unknown on a tend, or put a coverage exception in a signature that the table beside it does not have.

**The uuids can still be missing, which is a third state rather than a fallback.** A settled log whose summaries will not read when it is classified keeps no uuids, and is reported for itself: an `unreadable` item, which the signoff gate refuses over until it is acknowledged. If its task is one of the two kinds above, the summaries are tried once more, and where they still will not read the two consumers of the uuid set are owed opposite answers. For the narrowing, *absent* is right — fall back to the location test, which loses nothing that was not already lost. For coverage it is the one thing that must not be read as absent, because absent there means *every row names the current log, so counting the rows is exact*, and for a resumed task the rows are the union across attempts: four rows against four landed samples reads as fully scanned when two of those rows are about samples the retry replaced. So the task is marked **unknown**, held out of the run's totals so the gap stays a number somebody counted, and rendered as `?/4` on the table, in the note under it, and in `analysis.md`. *Nothing is known to be scanned* and *nothing was scanned* send a reader after two different problems, and the surfaces are not allowed to conflate them. A task of neither kind is not affected by the missing uuids: every one of its rows names its current log, so its rows are counted as they are and a shortfall they show stays on the page. Unknown therefore never appears without the item that names the log.

A task whose current log is still being written has no results and is not in the coverage yet. Its uuids matter only to the narrowing below, for a task that has an earlier attempt in the directory and scan rows, and for that the log is read once a tend, since nothing has classified it.

**The same uuids fix a defect one layer over.** Every report-facing count narrows the census to *what is in the results*, and the test was *the instance's log is the task's current attempt* — which silently drops a scan finding on a reused sample, taking with it the ruling meant to cover it. For scan-shaped instances the test is now *is this sample in the current log*, keyed on the uuid set coverage counts by, so the count and the list it summarizes come from one answer and cannot drift apart.

**A scanner that produced no file at all covers nothing, and that is the whole point of the intersection.** It is the one case where the cheap reading is actively dangerous: leaving a scanner out of the intersection because it has no parquet lets the scanners that *did* run report the run as fully covered on its behalf, which is exactly the two situations coverage exists to show — a scanner added at a re-launch that will never revisit the transcripts already landed, and one that never started. So a configured scanner with no file contributes an *empty* answer, and so does one whose file will not read, on the stronger version of the same reasoning: what that file said is unknown, and unknown cannot be counted as answered.

**Coverage is over the run's results, and one count serves the table and the signature.** The landed samples are those in the current log of each task in the manifest. A dynamic task's samples, and a superseded attempt's that the current log does not carry, are not in the denominator and their scan rows are not in the numerator, for as long as those logs and rows stay in the directory ([execution.md](execution.md) §5.9). The count also keeps each scanner's own figure over the same samples, because the intersection says that the run falls short and not which scanner does. Signoff records the coverage after its terminal finalize by calling the same count again, so the signature and the table cannot count different samples. Because the count is keyed on the sample and not on the log a row names, it is the same before and after curation moves the superseded attempts, and the same at a second signoff as at the first. A scanner whose results file could not be read is left out of the per-scanner figures and named apart (`Coverage.unread`), so that *could not be read* is never shown or signed as *reviewed 0*.

**Coverage is reported and deliberately does not refuse.** Signoff reads the errored half — a `scanerror:` window is refused like any other open window — and leaves the unreached half to the column and the note. The reason is the one that retired the acknowledgeable `scan_incomplete` item: what closes a coverage gap is scout's resume over the scan directory, which Steward has no verb for, so a blocker over a scanner added at a re-launch would wedge the run permanently and the only escape would be an ack — a wave-past wearing a decision's clothes. The person signing is told the number instead.

## 5. Failure is adjudicated, not retried

### 5.1 What can still fail a task

`fail_on_error=False` absorbs sample errors: a task carrying five hundred errored samples reaches the end of its dataset and finishes `status="success"`. So a task that *fails* has failed for a reason categorically outside the sample loop, and the list is short:

| observed | cause | recurs? |
|---|---|---|
| no log, clean non-zero exit | import error, task construction, bad model name | **always** |
| no log, killed by signal | OOM, host pressure | usually, unless the fleet changes |
| log, `status="error"` | dataset load, sandbox provisioning, a scorer or metric throwing | mixed — scorer bugs always, provisioning sometimes |
| log, process vanished | OOM mid-run, host loss | sometimes |

**Most of that is deterministic.** Automatically respawning a definition that will not import, or a scorer that throws after every sample has already run, spends money to arrive at exactly where it was — and does it at 3am with nobody watching. The rarity is the point: because sample errors no longer reach this level, a task failure is now an unusual and mostly-structural event, and structural events deserve a look rather than a counter.

### 5.2 No automatic restart

**A task failure opens an anomaly. Steward never respawns a failed task on its own.**

The objection to this is obvious and turns out not to hold: a host reboots at 3am, forty workers die, and now forty approvals stand between the run and progress. But anomalies are *classed*, not itemized ([workflow.md](workflow.md), *Rule on classes, not instances*) — forty tasks killed by one reboot are **one anomaly with forty instances, and one ruling restarts all of them**. The cost of always asking is one question per cause, which is a rate a person can sustain.

So the attempt ceiling this document set out to choose is **zero**, and there is no number to tune. The same line runs one level down: a sample gets the `retry_on_error` attempts its definition asked for, and past those every further attempt is adjudicated too ([execution.md](execution.md), *Two tiers, not three*). Standing authorization is the pressure valve at both levels — `_steward.yaml` may admit a class of restart in advance, which is a ruling made earlier rather than an exception to the rule. What bounds recurrence is not a counter but the record: every restart required a ruling, rulings accumulate as precedent, and a class that keeps returning is visible as such rather than hidden inside a retry count that resets. That is the mechanism the design already has for this, and it is strictly more informative than the one it replaces.

This also removes a mechanism rather than adding one. [execution.md](execution.md) treats whole-task retry as a fourth thing standing beside the three recovery tiers; it is really the third tier again — post-completion adjudication, with respawn-and-`resume` as the action a ruling authorizes.

### 5.3 The failure signature classes the anomaly

The forensics still matter, but for proposing rather than deciding. Two bits are free — whether a log exists, and whether the process exited cleanly or died on a signal — and together they separate causes that want genuinely different responses:

| signature | the proposal it supports |
|---|---|
| no log, traceback | "this fails identically every time — here is the error; the definition needs fixing" |
| no log, `SIGKILL`, several tasks at once | "resource exhaustion; reduce the pool and resume" |
| `status="error"` after scoring | "every sample completed and the scorer threw; fix it and re-score rather than re-running" |

Getting this wrong in the other direction was a real risk. A plain *did it write a log?* test collapses the first two rows — and the case it mistakes was, before Layer 2 pruning landed, the likeliest one: OOM during startup leaves no log and reads as permanent. Steward would decline to retry precisely the failure a smaller pool would fix.

Note this is process forensics, not error classification. It reads how a worker died, never what its samples did, so it carries no dependency on the sample-error taxonomy ([execution.md](execution.md), open question 7).

### 5.4 The cost, and where it is paid

A genuinely transient failure — a sandbox provisioning blip, a Docker daemon hiccup — now waits for a human instead of recovering itself. That is the wasted night this design cares most about avoiding, and it is a real cost rather than a theoretical one.

The mitigation is one the design already has: **`_steward.yaml` pre-authorization.** *"Resume tasks killed by host loss or sandbox provisioning without asking"* is a standing rule granted once, and it converts a night's worth of potential 3am questions into standing authority — the *authorize at 10pm, do not interrogate at 3am* argument, applied to failure rather than to scaling. It also gives the launch-time exchange a concrete item it was missing.

The framing that matters: **approval is the default, and automatic restart is something a human grants for named classes** — rather than something Steward assumes and then bounds with a counter it hopes is large enough.

### 5.5 Approved re-runs go first

Queue order between a fresh task and an adjudication re-run only bites when pending work exceeds the ceiling. When it does, **re-runs go first.**

Three reasons, and the first is now decisive:

- **Somebody asked for it.** A re-run exists only because a ruling authorized it, which is a stronger claim on a slot than any task that is merely next in the manifest.
- **They are cheap.** A respawn with `resume` reuses every completed, non-errored, non-invalidated sample, so re-running a five-hundred-sample task with forty-seven errors runs forty-seven samples. Re-runs and fresh tasks are not comparable units competing for a slot.
- **They front-load decidability.** A re-run that closes at 11pm produces a question someone can answer; the same work finishing at 6am produces one that stalls until morning. Prioritizing re-runs moves *the moment anomalies become resolvable* earlier in the night.

The starvation risk that would normally argue for capping this at a fraction of the pool does not arise, because nothing can loop without a ruling in between.

**Priority means queue order, never preemption.** A re-run does not displace a running worker, whatever its urgency.

## 6. Open questions

None outstanding. Spend was the last one, and it is resolved as a won't-do: Steward does not track, project, cap, or act on spend. The reasoning is in [workflow.md](workflow.md), *Spend is not Steward's to manage* — briefly, Inspect ships no prices so Steward would have to own a price table; a cap observed at the tend interval is soft by construction and cannot stop what motivates wanting it; firing one would add a trigger rather than a capability, since `stop`, `pause`, and archiving an arm already exist; and the real control is the manifest, which enumerates everything before a dollar is spent.
