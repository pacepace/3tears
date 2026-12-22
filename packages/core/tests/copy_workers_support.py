"""the one worker process a test process's copy followers share, each job sent to it named; and a direct call of a
worker job held to the pool's own rule (:func:`as_the_pool`).

Why one: a follower's pass sends its key work to its worker process (:mod:`threetears.core.collections.copy_key_work`),
and a pool a test module, beside the process's own, put a whole interpreter more in every test process that ran
those modules; a many-core pool host ran short of threads and processes ("can't start new thread", monad-1,
2026-11-25). Every follower a copy-follower test builds is given this one (``drift_workers``).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from threetears.core.process_workers import ProcessWorkers, require_plain


class CountedWorkers(ProcessWorkers):
    """the copy's worker process, each job sent to it named: a pass's key work runs there, in another process."""

    def __init__(self) -> None:
        super().__init__(workers=1, name="test copy follower")
        self.jobs: list[str] = []

    async def run(self, job: Callable[..., Any], *args: Any, inline: bool = False) -> Any:
        if not inline:
            self.jobs.append(job.__name__)
        return await super().run(job, *args, inline=inline)


#: made at its first job, joined at the interpreter's exit, never one a test
COPY_WORKERS = CountedWorkers()


def as_the_pool(job: Callable[..., Any], *args: Any, **steps: Callable[..., Any]) -> Any:
    """``job(*args)`` called here, held to what ``ProcessWorkers`` holds it to: its arguments, then its answer, refused
    unless plain data, by the pool's own check (``process_workers.require_plain``) and in its words.

    Why (2026-12-05): a test calling a worker job directly skipped that check, so a job handed an object (a
    ``RecordSpec`` given to ``copy_key_work.merged_job``) passed every such test and raised on every pass of the
    follower. A test that calls a ``ProcessWorkers`` job directly calls it through this.

    The arguments go positionally, as the pool's ``run`` sends them. ``steps`` are a job's keyword-only steps a test
    passes in place of its own (``delta_fold.fold_round``'s ``fold_step``): the pool never sends one, so they are
    passed as they are, unchecked.

    :param job: the job, a module function a ``ProcessWorkers`` pool runs
    :ptype job: Callable[..., Any]
    :param args: its arguments
    :ptype args: Any
    :param steps: the job's keyword-only steps, by name
    :ptype steps: Callable[..., Any]
    :return: its answer
    :rtype: Any
    :raises TypeError: when an argument or the answer is not plain data, as the pool raises it
    """
    require_plain(args, what=f"the arguments of {job.__qualname__}")
    answer = job(*args, **steps)
    require_plain(answer, what=f"the answer of {job.__qualname__}")
    return answer
