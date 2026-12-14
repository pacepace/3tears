"""A launch that starts nothing: what a host's test builds a :class:`~threetears.evals.ops.ScheduleTicker` with.

A schedule's tick launches a due slot through the ticker's ``launcher``, :func:`~threetears.evals.ops.run_launch` by
default, which admits the launch and starts its runs. A host's test of its own trigger or sinks wants the tick's
decisions without the runs: :class:`RecordingLauncher` takes the launch's place, records each launch it was asked for
as a :class:`RecordedLaunch`, and answers with the one job the real launch would have started, so the ticker records
the slot ``launched`` as it would. Nothing is admitted, priced or run, so no cap is held and no model is called:

.. code-block:: python

    from threetears.evals.ops import ScheduleTicker
    from threetears.evals.testing import RecordingLauncher

    launches = RecordingLauncher()
    ticker = ScheduleTicker(host=ops_host, environment="test", scope_ids=[scope_id], launcher=launches)
    tick = await ticker.tick()
    assert [launch.arguments.template_id for launch in launches.launches] == [template_id]

Its launches never start, and no launch record is written under their ids. A later tick over the same store cannot
settle such a slot: it logs the failed read of the launch at ERROR, leaves the slot ``launched`` and tries again at the
next tick. Read what a test needs from the tick that launched it.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from threetears.evals.ops.host import OpsHost
from threetears.evals.ops.jobs import JobHandle, JobsStarted, launch_job_id
from threetears.evals.ops.runs import LaunchArguments
from threetears.evals.schema.models import ScheduleStamp
from threetears.evals.schema.stamps import fresh_id


@dataclass(frozen=True, kw_only=True)
class RecordedLaunch:
    """One launch a :class:`RecordingLauncher` was asked for, as the ticker asked for it.

    :ivar arguments: What the launch names: the schedule's stored launch, in the mode the tick launches it in.
    :ivar scope_id: The scope its runs would live in.
    :ivar schedule: The schedule, its version and the slot that launched it; None for a launch no schedule made.
    :ivar launch_id: The id the launch would be recorded under: the one the slot recorded, or one minted here.
    """

    arguments: LaunchArguments
    scope_id: str
    schedule: ScheduleStamp | None
    launch_id: str


@dataclass(kw_only=True)
class RecordingLauncher:
    """A launcher (:class:`~threetears.evals.ops.RunLauncher`) that records each launch and starts nothing.

    :ivar launches: Every launch asked for, in order.
    """

    launches: list[RecordedLaunch] = field(default_factory=list)

    async def __call__(
        self,
        host: OpsHost,
        arguments: LaunchArguments,
        scope_id: str,
        *,
        schedule: ScheduleStamp | None = None,
        launch_id: str | None = None,
    ) -> JobsStarted:
        """Record the launch, and answer with the job a launch of that id would have started.

        :param host: The launching host; read for nothing.
        :param arguments: What the launch names.
        :param scope_id: The scope its runs would live in.
        :param schedule: The schedule that launches it, or None.
        :param launch_id: The id the launch is recorded under; None mints one.
        :return: One ``launch`` job, ``launch:<launch id>``, whose target is the template.
        """
        recorded = RecordedLaunch(
            arguments=arguments,
            scope_id=scope_id,
            schedule=schedule,
            launch_id=launch_id if launch_id is not None else fresh_id().hex,
        )
        self.launches.append(recorded)
        return JobsStarted(
            jobs=[JobHandle(job_id=launch_job_id(recorded.launch_id), kind="launch", target_id=arguments.template_id)]
        )


__all__ = ["RecordedLaunch", "RecordingLauncher"]
