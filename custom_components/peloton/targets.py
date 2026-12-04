"""The class target of an in-progress workout: current, next and when it changes.

The class plan (performance graph ``target_metrics_performance_data``) is on the
class timeline, which starts with the intro before pedaling. The position on
that timeline is the ride's ``pedaling_start_offset`` plus the pedaling time
Peloton has recorded (``seconds_since_pedaling_start``). Pedaling time stops
while the workout is paused, in the Peloton app as well as on the bike, so the
position follows pauses. It trails real time by up to a few seconds, because
Peloton receives the workout data in batches.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

from .api import ClassTarget
from .coordinator import PelotonData


@dataclass(frozen=True, slots=True)
class TargetState:
    """Where the workout is in its class plan."""

    current: ClassTarget | None = None
    next: ClassTarget | None = None
    # When the current target ends or, between targets, when the next starts.
    changes_at: datetime | None = None


NO_TARGETS = TargetState()


def class_position(data: PelotonData) -> int | None:
    """Return the seconds into the class video, or None before pedaling."""
    graph, workout = data.performance_graph, data.workout
    if graph is None or graph.pedaling_seconds is None or workout is None:
        return None
    ride = workout.ride
    offset = ride.pedaling_start_offset if ride is not None else None
    return (offset or 0) + graph.pedaling_seconds


def class_targets(data: PelotonData) -> TargetState:
    """Return the current and next target of the latest workout.

    Next is the target that applies when the change time is reached: none when
    a gap without a target follows the current one. Only an active workout
    with a class plan has targets. Before pedaling starts the first target is
    next and the change time is unknown, and while the workout is paused the
    change time is unknown too.
    """
    graph, workout = data.performance_graph, data.workout
    if not data.active or graph is None or not graph.targets or workout is None:
        return NO_TARGETS
    if (position := class_position(data)) is None:
        return TargetState(next=graph.targets[0])
    current = next((t for t in graph.targets if t.start <= position <= t.end), None)
    upcoming = next((t for t in graph.targets if t.start > position), None)
    if (
        current is not None
        and upcoming is not None
        and upcoming.start > current.end + 1
    ):
        # A gap without a target follows, so nothing is next when this one ends.
        upcoming = None
    changes_at = None
    fetched_at = data.graph_fetched_at
    if fetched_at is not None and not workout.is_paused:
        # end is included, so the target changes one second after it.
        if current is not None:
            changes_at = fetched_at + timedelta(seconds=current.end + 1 - position)
        elif upcoming is not None:
            changes_at = fetched_at + timedelta(seconds=upcoming.start - position)
    return TargetState(current=current, next=upcoming, changes_at=changes_at)
