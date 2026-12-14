"""A task that adds a fed task and sends it three samples through its handle, one of which errors.

The fed samples wait for a `release` file beside this one, so a test can read the run while both tasks are running.
"""

from pathlib import Path

import anyio
from inspect_ai import Task, enqueue_task, eval_set, samples_from_handle, task
from inspect_ai.dataset import Sample
from inspect_ai.scorer import exact
from inspect_ai.solver import Generate, Solver, TaskState, generate, solver

RELEASE = Path(__file__).with_name("release")


@solver
def rollout() -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        while not RELEASE.exists():
            await anyio.sleep(0.05)
        if state.metadata["fails"]:
            raise ValueError("the rollout failed")
        return await generate(state)

    return solve


@task
def rollouts() -> Task:
    return Task(dataset=samples_from_handle(), solver=rollout(), fail_on_error=False)


@solver
def send_rollouts() -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        [handle] = enqueue_task(rollouts())
        async with handle as sender, anyio.create_task_group() as tg:
            for fails in (False, False, True):
                tg.start_soon(
                    sender.enqueue_sample,
                    Sample(input="seed", metadata={"fails": fails}),
                )
        return state

    return solve


@task
def search() -> Task:
    return Task(
        dataset=[Sample(input="1+1", target="2")],
        solver=[send_rollouts(), generate()],
        scorer=exact(),
    )


eval_set(
    tasks=[search()],
    model="mockllm/model",
    log_dir="logs",
)
