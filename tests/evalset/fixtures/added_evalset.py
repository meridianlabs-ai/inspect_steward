"""A task that adds a task with a dataset of its own, so not one fed through a handle, beside a task that finishes at once.

Run in one worker, the quick task frees the task slot the added task then runs in, so the added task runs while its creator does. Both wait for a `release` file beside this one, so a test can read the run while both are running.
"""

from pathlib import Path

import anyio
from inspect_ai import Task, enqueue_task, eval_set, task
from inspect_ai.dataset import Sample
from inspect_ai.scorer import exact
from inspect_ai.solver import Generate, Solver, TaskState, generate, solver

RELEASE = Path(__file__).with_name("release")


@solver
def held() -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        while not RELEASE.exists():
            await anyio.sleep(0.05)
        return await generate(state)

    return solve


@task
def addon() -> Task:
    return Task(
        dataset=[Sample(input="1+1", target="2"), Sample(input="2+2", target="4")],
        solver=held(),
        scorer=exact(),
    )


@solver
def add_task() -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        enqueue_task(addon())
        return state

    return solve


@task
def search() -> Task:
    return Task(
        dataset=[Sample(input="1+1", target="2")],
        solver=[add_task(), held()],
        scorer=exact(),
    )


@task
def quick() -> Task:
    return Task(
        dataset=[Sample(input="1+1", target="2")], solver=generate(), scorer=exact()
    )


eval_set(
    tasks=[quick(), search()],
    model="mockllm/model",
    log_dir="logs",
)
