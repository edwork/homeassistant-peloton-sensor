"""Tests for the class plan: parsing, the current and next target, and the sensors."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.const import STATE_UNKNOWN
from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.peloton.api import (
    ClassTarget,
    PelotonClient,
    PelotonUser,
    PerformanceGraph,
    Ride,
    UserSettings,
    Workout,
)
from custom_components.peloton.coordinator import PelotonData
from custom_components.peloton.targets import (
    NO_TARGETS,
    TargetState,
    class_position,
    class_targets,
)

from .common import advance, setup_integration, state_of
from .conftest import load_fixture

FETCHED = datetime(2025, 10, 9, 9, 0, tzinfo=UTC)
TARGET_SUFFIXES = (
    "target_power_zone",
    "next_target_power_zone",
    "target_cadence_min",
    "target_cadence_max",
    "target_resistance_min",
    "target_resistance_max",
    "next_target_cadence_min",
    "next_target_cadence_max",
    "next_target_resistance_min",
    "next_target_resistance_max",
    "target_ends_at",
)


def _graph(name: str, **changes: Any) -> PerformanceGraph:
    return PerformanceGraph.from_api(load_fixture(name) | changes)


def _data(
    graph: PerformanceGraph | None,
    *,
    active: bool = True,
    workout: dict[str, Any] | None = None,
    fetched: datetime | None = FETCHED,
) -> PelotonData:
    raw = {"status": "IN_PROGRESS", "ride": {"pedaling_start_offset": 60}}
    return PelotonData(
        user=PelotonUser(id="u", username="x", first_name=None, total_workouts=0),
        settings=UserSettings(distance_unit="imperial"),
        workout=Workout.from_api(raw | (workout or {})),
        performance_graph=graph,
        timezone=UTC,
        active=active,
        graph_fetched_at=fetched,
    )


def test_power_zone_plan_is_parsed() -> None:
    """Power Zone classes have a zone per target; the plan keeps class order."""
    graph = _graph("performance_graph_power_zone.json")

    assert len(graph.targets) == 11
    assert graph.targets[0] == ClassTarget(start=60, end=308, power_zone=1)
    assert [t.power_zone for t in graph.targets[1:4]] == [1, 2, 3]
    assert graph.pedaling_seconds == 200


def test_cycling_plan_is_parsed() -> None:
    """Other cycling classes have cadence and resistance ranges."""
    graph = _graph("performance_graph_cycling.json")

    assert len(graph.targets) == 36
    assert graph.targets[0] == ClassTarget(
        start=60,
        end=75,
        cadence_min=80,
        cadence_max=100,
        resistance_min=25,
        resistance_max=35,
    )


def test_malformed_plan_entries_are_skipped() -> None:
    """Entries without usable offsets are left out; odd metrics give None."""
    graph = PerformanceGraph.from_api(
        {
            "target_metrics_performance_data": {
                "target_metrics": [
                    {"offsets": {"start": 200, "end": 260}, "metrics": "nonsense"},
                    {"offsets": {"start": 100}},
                    {"offsets": {"start": 90, "end": 80}},
                    "nonsense",
                    {
                        "offsets": {"start": 60, "end": 99},
                        "metrics": [
                            {"name": "power_zone", "lower": 9, "upper": 9},
                            {"lower": 1},
                            "nonsense",
                        ],
                    },
                ]
            },
            "seconds_since_pedaling_start": [10, 20, None],
        }
    )

    assert graph.targets == (
        ClassTarget(start=60, end=99),
        ClassTarget(start=200, end=260),
    )
    assert graph.pedaling_seconds == 20


def test_graph_without_plan() -> None:
    """Workouts without a class plan or pedaling time parse to empty values."""
    graph = PerformanceGraph.from_api({"target_metrics_performance_data": None})

    assert graph.targets == ()
    assert graph.pedaling_seconds is None


def test_ride_pedaling_start_offset() -> None:
    """The pedaling start offset is read from the class."""
    assert Ride.from_api({"pedaling_start_offset": 60}).pedaling_start_offset == 60
    assert Ride.from_api({}).pedaling_start_offset is None


def test_inside_a_target_followed_by_a_gap() -> None:
    """60 s of intro plus 200 s of pedaling is inside the first zone 1 block.

    A stretch without a target follows it, so nothing is next.
    """
    state = class_targets(_data(_graph("performance_graph_power_zone.json")))

    assert state.current == ClassTarget(start=60, end=308, power_zone=1)
    assert state.next is None
    assert state.changes_at == FETCHED + timedelta(seconds=49)


def test_inside_a_target_followed_by_another() -> None:
    """When the next block starts right after the current one, it is next."""
    graph = _graph(
        "performance_graph_power_zone.json", seconds_since_pedaling_start=[470]
    )
    state = class_targets(_data(graph))

    assert state.current == ClassTarget(start=519, end=591, power_zone=1)
    assert state.next == ClassTarget(start=592, end=681, power_zone=2)
    assert state.changes_at == FETCHED + timedelta(seconds=591 + 1 - 530)


def test_between_targets() -> None:
    """In a gap there is no current target; the change is when the next starts."""
    graph = _graph(
        "performance_graph_power_zone.json", seconds_since_pedaling_start=[300]
    )
    state = class_targets(_data(graph))

    assert state.current is None
    assert state.next is not None
    assert state.next.start == 519
    assert state.changes_at == FETCHED + timedelta(seconds=519 - 360)


def test_after_the_last_target() -> None:
    """After the plan there is nothing current or next."""
    graph = _graph(
        "performance_graph_power_zone.json", seconds_since_pedaling_start=[1850]
    )

    assert class_targets(_data(graph)) == TargetState()


def test_before_pedaling() -> None:
    """During the intro the first target is next and the start is unknown."""
    graph = _graph("performance_graph_power_zone.json", seconds_since_pedaling_start=[])
    state = class_targets(_data(graph))

    assert state == TargetState(next=graph.targets[0])
    assert class_position(_data(graph)) is None


def test_paused_or_unknown_fetch_time_has_no_change_time() -> None:
    """While paused, or without a fetch time, the change time is unknown."""
    graph = _graph("performance_graph_power_zone.json")

    paused = class_targets(_data(graph, workout={"is_paused": True}))
    unfetched = class_targets(_data(graph, fetched=None))

    assert paused.current is not None
    assert paused.changes_at is None
    assert unfetched.current is not None
    assert unfetched.changes_at is None


def test_without_intro_offset() -> None:
    """Without a pedaling start offset the class position is the pedaling time."""
    graph = _graph("performance_graph_power_zone.json")

    assert class_position(_data(graph, workout={"ride": {}})) == 200
    assert class_position(_data(graph, workout={"ride": None})) == 200


def test_no_targets() -> None:
    """Inactive workouts, missing data and plans without targets have none."""
    graph = _graph("performance_graph_power_zone.json")

    assert class_targets(_data(graph, active=False)) is NO_TARGETS
    assert class_targets(_data(None)) is NO_TARGETS
    assert class_targets(_data(replace(graph, targets=()))) is NO_TARGETS
    assert class_targets(replace(_data(graph), workout=None)) is NO_TARGETS
    assert class_position(replace(_data(graph), workout=None)) is None


def _running(**ride: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return a running workout list and detail whose class has an intro."""
    workouts = load_fixture("api/workouts.json")
    workout = load_fixture("api/workout.json")
    for item in (workouts["data"][0], workout):
        item |= {"status": "IN_PROGRESS", "end_time": None}
        item["ride"] = item["ride"] | {"pedaling_start_offset": 60} | ride
    return workouts, workout


@pytest.mark.parametrize(
    ("workouts_json", "workout_json", "performance_graph_json"),
    [(*_running(), load_fixture("performance_graph_power_zone.json"))],
)
@pytest.mark.usefixtures("mock_api", "entity_registry_enabled_by_default")
async def test_power_zone_sensors(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    performance_graph_json: dict[str, Any],
) -> None:
    """The sensors follow the class plan, and the end time ignores small moves."""
    freezer.move_to("2025-10-09 09:00:00+00:00")
    await setup_integration(hass, mock_config_entry)

    assert state_of(hass, "target_power_zone").state == "1"
    # Spin-ups without a target follow the first block.
    assert state_of(hass, "next_target_power_zone").state == STATE_UNKNOWN
    assert state_of(hass, "target_cadence_min").state == STATE_UNKNOWN
    ends_at = state_of(hass, "target_ends_at").state
    assert datetime.fromisoformat(ends_at) == datetime(
        2025, 10, 9, 9, 0, 49, tzinfo=UTC
    )

    # 10 s later Peloton has 4 s more pedaling (batch lag): the end time moves
    # 6 s, which is jitter, so it is kept.
    later = PerformanceGraph.from_api(
        performance_graph_json | {"seconds_since_pedaling_start": [204]}
    )
    with patch.object(
        PelotonClient, "async_get_performance_graph", AsyncMock(return_value=later)
    ):
        await advance(hass, freezer, timedelta(seconds=10))
        assert state_of(hass, "target_ends_at").state == ends_at

        # 10 s later still 204 s (an unreported pause): the end moves 16 s.
        await advance(hass, freezer, timedelta(seconds=10))
    assert datetime.fromisoformat(state_of(hass, "target_ends_at").state) == datetime(
        2025, 10, 9, 9, 1, 5, tzinfo=UTC
    )


@pytest.mark.parametrize(
    ("workouts_json", "workout_json", "performance_graph_json"),
    [(*_running(), load_fixture("performance_graph_cycling.json"))],
)
@pytest.mark.usefixtures("mock_api", "entity_registry_enabled_by_default")
async def test_cycling_sensors(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Cycling classes fill cadence and resistance; the zones stay unknown."""
    freezer.move_to("2025-10-09 09:00:00+00:00")
    await setup_integration(hass, mock_config_entry)

    assert state_of(hass, "target_power_zone").state == STATE_UNKNOWN
    assert state_of(hass, "target_cadence_min").state == "80"
    assert state_of(hass, "target_cadence_max").state == "100"
    assert state_of(hass, "target_resistance_min").state == "30"
    assert state_of(hass, "target_resistance_max").state == "40"
    assert state_of(hass, "next_target_cadence_min").state == "100"
    assert state_of(hass, "next_target_cadence_max").state == "110"
    assert state_of(hass, "next_target_resistance_min").state == "30"
    assert state_of(hass, "next_target_resistance_max").state == "40"


@pytest.mark.usefixtures("mock_api", "entity_registry_enabled_by_default")
async def test_sensors_without_a_class_plan(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry
) -> None:
    """A completed workout without a plan leaves every target sensor unknown."""
    await setup_integration(hass, mock_config_entry)

    for suffix in TARGET_SUFFIXES:
        assert state_of(hass, suffix).state == STATE_UNKNOWN, suffix
