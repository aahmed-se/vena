"""Run with vena examples.todo:app from the project root."""

from itertools import count

from pydantic import BaseModel, Field

from vena import HTTPError, Vena

app = Vena(title="Tasks")
ids = count(1)


class Draft(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    done: bool = False


class Task(Draft):
    id: int


tasks: dict[int, Task] = {}


@app.get("/tasks")
def list_tasks(done: bool | None = None) -> list[Task]:
    """List tasks, optionally filtering by completion."""
    return [task for task in tasks.values() if done is None or task.done == done]


@app.post("/tasks", status_code=201)
def create_task(draft: Draft) -> Task:
    """Add a task."""
    task = Task(id=next(ids), **draft.model_dump())
    tasks[task.id] = task
    return task


@app.get("/tasks/{task_id}")
def get_task(task_id: int) -> Task:
    """Look up a task by ID."""
    if task_id not in tasks:
        raise HTTPError(404, "No such task")
    return tasks[task_id]


@app.delete("/tasks/{task_id}", status_code=204)
def delete_task(task_id: int):
    """Delete a task."""
    if tasks.pop(task_id, None) is None:
        raise HTTPError(404, "No such task")


if __name__ == "__main__":
    app.run()
