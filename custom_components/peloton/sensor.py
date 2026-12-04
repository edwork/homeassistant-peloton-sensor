"""Sensors for the latest Peloton workout and the account's workout counts."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    REVOLUTIONS_PER_MINUTE,
    EntityCategory,
    UnitOfEnergy,
    UnitOfLength,
    UnitOfPower,
    UnitOfSpeed,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.typing import StateType
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import DistanceConverter, SpeedConverter

from .api import Metric, Summary
from .coordinator import PelotonConfigEntry, PelotonCoordinator, PelotonData
from .entity import PelotonEntity
from .migration import async_get_recorded_last_resets
from .targets import class_targets

PARALLEL_UPDATES = 0

BEATS_PER_MINUTE = "bpm"
STROKES_PER_MINUTE = "spm"
# Pace units, in decimal minutes as Peloton reports them (3.5 is 3:30).
MINUTES_PER_MILE = "min/mi"
MINUTES_PER_KILOMETER = "min/km"
MINUTES_PER_500_METERS = "min/500m"

# Units Peloton uses in display_unit, mapped to Home Assistant units.
_DISTANCE_UNITS: dict[str, str] = {
    "mi": UnitOfLength.MILES,
    "km": UnitOfLength.KILOMETERS,
    "m": UnitOfLength.METERS,
    "ft": UnitOfLength.FEET,
    "yd": UnitOfLength.YARDS,
}
_SPEED_UNITS: dict[str, str] = {
    "mph": UnitOfSpeed.MILES_PER_HOUR,
    "kph": UnitOfSpeed.KILOMETERS_PER_HOUR,
    "km/h": UnitOfSpeed.KILOMETERS_PER_HOUR,
}
# Distance unit that each tread pace unit is "per".
_PACE_UNITS: dict[str, str] = {
    MINUTES_PER_MILE: UnitOfLength.MILES,
    MINUTES_PER_KILOMETER: UnitOfLength.KILOMETERS,
}


@dataclass(frozen=True, kw_only=True)
class PelotonSensorEntityDescription(SensorEntityDescription):
    """Describes a Peloton sensor."""

    # Suffix of the unique_id; kept from earlier versions so existing entities
    # keep their entity_ids and history.
    unique_suffix: str
    value_fn: Callable[[PelotonData], StateType | datetime]
    # For units that follow the account's Peloton settings (distance, speed).
    unit_fn: Callable[[PelotonData], str] | None = None
    # Per-workout totals (state class total): last_reset marks the workout.
    workout_total: bool = False
    # For timestamps that are recomputed on every poll: keep the shown time
    # while a new one is within this many seconds of it.
    keep_within: float | None = None


def _imperial(data: PelotonData) -> bool:
    return data.settings.distance_unit == "imperial"


def _length_unit(data: PelotonData) -> str:
    """Distance unit of the account's Peloton settings (metric if unset)."""
    return UnitOfLength.MILES if _imperial(data) else UnitOfLength.KILOMETERS


def _speed_unit(data: PelotonData) -> str:
    """Speed unit of the account's Peloton settings (metric if unset)."""
    if _imperial(data):
        return UnitOfSpeed.MILES_PER_HOUR
    return UnitOfSpeed.KILOMETERS_PER_HOUR


def _pace_unit(data: PelotonData) -> str:
    """Tread pace unit of the account's Peloton settings (metric if unset)."""
    return MINUTES_PER_MILE if _imperial(data) else MINUTES_PER_KILOMETER


def _elevation_unit(data: PelotonData) -> str:
    """Elevation unit of the account's Peloton settings (metric if unset)."""
    return UnitOfLength.FEET if _imperial(data) else UnitOfLength.METERS


def _summary(data: PelotonData, *slugs: str) -> Summary | None:
    """Return the first workout total found among ``slugs``."""
    graph = data.performance_graph
    if graph is None:
        return None
    for slug in slugs:
        if (summary := graph.summaries.get(slug)) is not None:
            return summary
    return None


def _summary_value(data: PelotonData, *slugs: str) -> StateType:
    summary = _summary(data, *slugs)
    return summary.value if summary else None


def _metric(data: PelotonData, slug: str) -> Metric | None:
    graph = data.performance_graph
    return graph.metrics.get(slug) if graph else None


def _average(data: PelotonData, slug: str) -> int | float | None:
    """Return Peloton's displayed average, else the metric's average.

    For bike speed the two differ: Peloton shows distance over the whole
    workout, while the metric averages the sampled values.
    """
    graph = data.performance_graph
    if graph is None:
        return None
    summary = graph.average_summaries.get(f"avg_{slug}")
    if summary is not None and summary.value is not None:
        return summary.value
    metric = graph.metrics.get(slug)
    return metric.average if metric else None


def _maximum(data: PelotonData, slug: str) -> int | float | None:
    metric = _metric(data, slug)
    return metric.maximum if metric else None


def _current(data: PelotonData, slug: str, idle: int | None) -> int | float | None:
    """Return the latest sample during a workout, else ``idle``.

    While a workout is paused Peloton records no samples, so the latest one
    is stale; the idle value is shown instead.
    """
    if not data.active or (data.workout is not None and data.workout.is_paused):
        return idle
    metric = _metric(data, slug)
    return metric.last if metric else None


def _speed(data: PelotonData, value: float | None) -> float | None:
    """Convert a speed from Peloton's display unit to the settings unit."""
    if not value:
        return value
    if (source := _SPEED_UNITS.get(_display_unit(data, "speed") or "")) is None:
        return None
    return round(SpeedConverter.convert(value, source, _speed_unit(data)), 2)


def _display_unit(data: PelotonData, slug: str) -> str | None:
    """Return the display unit of a metric, or of its average summary."""
    graph = data.performance_graph
    metric = graph.metrics.get(slug) if graph else None
    summary = graph.average_summaries.get(f"avg_{slug}") if graph else None
    return (metric.display_unit if metric else None) or (
        summary.display_unit if summary else None
    )


def _pace(data: PelotonData, value: float | None) -> float | None:
    """Convert a tread pace from Peloton's display unit to the settings unit."""
    if not value:
        return None
    if (source := _PACE_UNITS.get(_display_unit(data, "pace") or "")) is None:
        return None
    target = _PACE_UNITS[_pace_unit(data)]
    # Minutes per distance scale with the distance, inversely to a speed.
    return round(value * DistanceConverter.convert(1, target, source), 2)


def _split_pace(value: float | None) -> float | None:
    """Return a rower split pace; 0 means no pace (not moving)."""
    return value or None


def _elevation(data: PelotonData) -> float | None:
    """Return the elevation gain, converted to the settings unit."""
    summary = _summary(data, "elevation")
    if summary is None or summary.value is None:
        return None
    if (source := _DISTANCE_UNITS.get(summary.display_unit or "")) is None:
        return None
    return round(
        DistanceConverter.convert(summary.value, source, _elevation_unit(data)), 1
    )


def _distance(data: PelotonData) -> float | None:
    """Return the distance, converted to the settings unit (rower meters too)."""
    summary = _summary(data, "distance")
    if summary is None or summary.value is None:
        return None
    if (source := _DISTANCE_UNITS.get(summary.display_unit or "")) is None:
        return None
    return round(
        DistanceConverter.convert(summary.value, source, _length_unit(data)), 3
    )


def _timestamp(data: PelotonData, value: int | None) -> datetime | None:
    return datetime.fromtimestamp(value, data.timezone) if value is not None else None


def _start_time(data: PelotonData) -> datetime | None:
    return _timestamp(data, data.workout.start_time if data.workout else None)


def _end_time(data: PelotonData) -> datetime | None:
    workout = data.workout
    if workout is None:
        return None
    start, end = _start_time(data), _timestamp(data, workout.end_time)
    duration = workout.ride.duration if workout.ride else None
    # Peloton sets end_time to start_time for some workouts (#86).
    if start and end and start == end and duration is not None:
        return start + timedelta(seconds=duration)
    return end


def _duration(data: PelotonData) -> float | None:
    workout = data.workout
    duration = workout.ride.duration if workout and workout.ride else None
    return round(duration / 60, 2) if duration else None


def _total_work(data: PelotonData) -> float | None:
    """Return the total work in Wh.

    Peloton fills in total_work (joules) when the workout completes and sends
    0 until then. During the workout the live total output (kJ) is the same
    energy, so it is used instead.
    """
    if (workout := data.workout) is None:
        return None
    total_work = workout.total_work
    if data.active and not total_work:
        live = _summary_value(data, "total_output")
        if isinstance(live, int | float):
            return round(live / 3.6, 4)
    return round(total_work / 3600, 4) if total_work is not None else None


def _metric_sensors(
    slug: str,
    unit: str,
    *,
    idle: int | None,
    device_class: SensorDeviceClass | None = None,
    enabled: bool = True,
    convert: Callable[[PelotonData, float | None], float | None] | None = None,
    unit_fn: Callable[[PelotonData], str] | None = None,
    state_class: SensorStateClass | None = SensorStateClass.MEASUREMENT,
) -> tuple[PelotonSensorEntityDescription, ...]:
    """Return the average, max and current sensors of one metric.

    ``idle`` is the current value between workouts. ``convert`` turns a value
    in Peloton's display unit into the unit of the sensor.
    """

    def value(data: PelotonData, raw: float | None) -> float | None:
        return convert(data, raw) if convert is not None else raw

    return tuple(
        PelotonSensorEntityDescription(
            key=f"{slug}_{kind}",
            translation_key=f"{slug}_{kind}",
            unique_suffix=f"{slug}:_{kind}",
            native_unit_of_measurement=unit,
            device_class=device_class,
            state_class=state_class,
            entity_registry_enabled_default=enabled,
            unit_fn=unit_fn,
            value_fn=value_fn,
        )
        for kind, value_fn in (
            ("average", lambda data: value(data, _average(data, slug))),
            ("max", lambda data: value(data, _maximum(data, slug))),
            ("current", lambda data: value(data, _current(data, slug, idle))),
        )
    )


def _speed_sensors() -> tuple[PelotonSensorEntityDescription, ...]:
    return tuple(
        PelotonSensorEntityDescription(
            key=f"speed_{kind}",
            translation_key=f"speed_{kind}",
            unique_suffix=f"speed:_{kind}",
            device_class=SensorDeviceClass.SPEED,
            state_class=SensorStateClass.MEASUREMENT,
            suggested_display_precision=1,
            unit_fn=_speed_unit,
            value_fn=value_fn,
        )
        for kind, value_fn in (
            ("average", lambda data: _speed(data, _average(data, "speed"))),
            ("max", lambda data: _speed(data, _maximum(data, "speed"))),
            ("current", lambda data: _speed(data, _current(data, "speed", 0))),
        )
    )


# Peloton reports pedaling time in batches, so a computed change time moves by
# a few seconds from poll to poll without the class plan changing.
TARGET_ENDS_AT_TOLERANCE = 10


def _target_value(
    attribute: str, *, upcoming: bool = False
) -> Callable[[PelotonData], StateType]:
    """Return a value_fn for one field of the current (or next) target."""

    def value_fn(data: PelotonData) -> StateType:
        state = class_targets(data)
        target = state.next if upcoming else state.current
        return getattr(target, attribute) if target is not None else None

    return value_fn


def _target_sensor(
    key: str,
    value_fn: Callable[[PelotonData], StateType],
    unit: str | None = None,
) -> PelotonSensorEntityDescription:
    return PelotonSensorEntityDescription(
        key=key,
        translation_key=key,
        unique_suffix=key,
        native_unit_of_measurement=unit,
        state_class=SensorStateClass.MEASUREMENT,
        entity_registry_enabled_default=False,
        value_fn=value_fn,
    )


# Sensors of the class plan's current and next target, disabled by default.
TARGET_SENSORS: tuple[PelotonSensorEntityDescription, ...] = (
    _target_sensor("target_power_zone", _target_value("power_zone")),
    _target_sensor(
        "next_target_power_zone", _target_value("power_zone", upcoming=True)
    ),
    _target_sensor(
        "target_cadence_min", _target_value("cadence_min"), REVOLUTIONS_PER_MINUTE
    ),
    _target_sensor(
        "target_cadence_max", _target_value("cadence_max"), REVOLUTIONS_PER_MINUTE
    ),
    _target_sensor(
        "target_resistance_min", _target_value("resistance_min"), PERCENTAGE
    ),
    _target_sensor(
        "target_resistance_max", _target_value("resistance_max"), PERCENTAGE
    ),
    _target_sensor(
        "next_target_cadence_min",
        _target_value("cadence_min", upcoming=True),
        REVOLUTIONS_PER_MINUTE,
    ),
    _target_sensor(
        "next_target_cadence_max",
        _target_value("cadence_max", upcoming=True),
        REVOLUTIONS_PER_MINUTE,
    ),
    _target_sensor(
        "next_target_resistance_min",
        _target_value("resistance_min", upcoming=True),
        PERCENTAGE,
    ),
    _target_sensor(
        "next_target_resistance_max",
        _target_value("resistance_max", upcoming=True),
        PERCENTAGE,
    ),
    PelotonSensorEntityDescription(
        key="target_ends_at",
        translation_key="target_ends_at",
        unique_suffix="target_ends_at",
        device_class=SensorDeviceClass.TIMESTAMP,
        keep_within=TARGET_ENDS_AT_TOLERANCE,
        entity_registry_enabled_default=False,
        value_fn=lambda data: class_targets(data).changes_at,
    ),
)


# Workout count sensors: key (also the translation key and unique suffix) and
# the Peloton fitness discipline slug.
WORKOUT_COUNTS = (
    ("bike_bootcamp_count", "bike_bootcamp"),
    ("rowing_count", "caesar"),
    ("row_bootcamp_count", "caesar_bootcamp"),
    ("cardio_count", "cardio"),
    ("tread_bootcamp_count", "circuit"),
    ("cycling_count", "cycling"),
    ("meditation_count", "meditation"),
    ("running_count", "running"),
    ("strength_count", "strength"),
    ("stretching_count", "stretching"),
    ("walking_count", "walking"),
    ("yoga_count", "yoga"),
)


def _count_sensor(key: str, slug: str) -> PelotonSensorEntityDescription:
    return PelotonSensorEntityDescription(
        key=key,
        translation_key=key,
        unique_suffix=key,
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda data: data.user.workout_counts.get(slug),
    )


SENSORS: tuple[PelotonSensorEntityDescription, ...] = (
    PelotonSensorEntityDescription(
        key="start_time",
        translation_key="start_time",
        unique_suffix="start_time",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=_start_time,
    ),
    PelotonSensorEntityDescription(
        key="end_time",
        translation_key="end_time",
        unique_suffix="end_time",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=_end_time,
    ),
    PelotonSensorEntityDescription(
        key="duration",
        translation_key="duration",
        unique_suffix="duration",
        native_unit_of_measurement=UnitOfTime.MINUTES,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=_duration,
    ),
    PelotonSensorEntityDescription(
        key="leaderboard_rank",
        translation_key="leaderboard_rank",
        unique_suffix="leaderboard:_rank",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.workout.leaderboard_rank if data.workout else None,
    ),
    PelotonSensorEntityDescription(
        key="leaderboard_total_users",
        translation_key="leaderboard_total_users",
        unique_suffix="leaderboard:_total_users",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: (
            data.workout.total_leaderboard_users if data.workout else None
        ),
    ),
    PelotonSensorEntityDescription(
        # Called "Power Output" before; it is the workout's total work (energy).
        # Per-workout totals reset with each workout (last_reset), so
        # long-term statistics count every workout in full.
        key="total_work",
        translation_key="total_work",
        unique_suffix="power_output",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        workout_total=True,
        value_fn=_total_work,
    ),
    PelotonSensorEntityDescription(
        key="distance",
        translation_key="distance",
        unique_suffix="distance",
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        unit_fn=_length_unit,
        value_fn=_distance,
    ),
    PelotonSensorEntityDescription(
        key="total_calories",
        translation_key="total_calories",
        unique_suffix="total_calories",
        native_unit_of_measurement=UnitOfEnergy.KILO_CALORIE,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        workout_total=True,
        value_fn=lambda data: _summary_value(data, "total_calories", "calories"),
    ),
    PelotonSensorEntityDescription(
        key="active_calories",
        translation_key="active_calories",
        unique_suffix="active_calories",
        native_unit_of_measurement=UnitOfEnergy.KILO_CALORIE,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        workout_total=True,
        value_fn=lambda data: _summary_value(data, "active_calories"),
    ),
    PelotonSensorEntityDescription(
        key="total_output",
        translation_key="total_output",
        unique_suffix="total_output",
        native_unit_of_measurement=UnitOfEnergy.KILO_JOULE,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        workout_total=True,
        value_fn=lambda data: _summary_value(data, "total_output"),
    ),
    # Heart rate reads unknown between workouts: 0 bpm is never a real value.
    *_metric_sensors("heart_rate", BEATS_PER_MINUTE, idle=None),
    *_metric_sensors("resistance", PERCENTAGE, idle=0),
    *_speed_sensors(),
    *_metric_sensors("cadence", REVOLUTIONS_PER_MINUTE, idle=0),
    *_metric_sensors(
        "output", UnitOfPower.WATT, idle=0, device_class=SensorDeviceClass.POWER
    ),
    PelotonSensorEntityDescription(
        key="total_workouts",
        translation_key="total_workouts",
        unique_suffix="total_workouts",
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda data: data.user.total_workouts,
    ),
    *(_count_sensor(key, slug) for key, slug in WORKOUT_COUNTS),
    # Rower and tread sensors (#105), disabled by default. "max" of a pace is
    # the fastest pace.
    *_metric_sensors("stroke_rate", STROKES_PER_MINUTE, idle=0, enabled=False),
    *_metric_sensors(
        "split_pace",
        MINUTES_PER_500_METERS,
        idle=None,
        enabled=False,
        convert=lambda _data, value: _split_pace(value),
    ),
    PelotonSensorEntityDescription(
        key="stroke_count",
        translation_key="stroke_count",
        unique_suffix="stroke_count",
        state_class=SensorStateClass.TOTAL,
        entity_registry_enabled_default=False,
        workout_total=True,
        value_fn=lambda data: _summary_value(data, "stroke_count"),
    ),
    *_metric_sensors(
        "pace",
        MINUTES_PER_MILE,
        idle=None,
        enabled=False,
        convert=_pace,
        unit_fn=_pace_unit,
        # No long-term statistics: Home Assistant cannot convert pace units,
        # so a change of the Peloton distance unit would stop them and raise
        # a repair.
        state_class=None,
    ),
    *_metric_sensors("incline", PERCENTAGE, idle=0, enabled=False),
    PelotonSensorEntityDescription(
        key="elevation",
        translation_key="elevation",
        unique_suffix="elevation",
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        entity_registry_enabled_default=False,
        unit_fn=_elevation_unit,
        value_fn=_elevation,
    ),
    *TARGET_SENSORS,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PelotonConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the Peloton sensors."""
    coordinator = entry.runtime_data
    last_resets = await async_get_recorded_last_resets(
        hass,
        coordinator.user_id,
        coordinator.data.workout,
        [d.unique_suffix for d in SENSORS if d.workout_total],
    )
    async_add_entities(
        PelotonSensor(
            coordinator, description, last_resets.get(description.unique_suffix)
        )
        for description in SENSORS
    )


class PelotonSensor(PelotonEntity, SensorEntity):
    """A value from the latest workout or the profile."""

    entity_description: PelotonSensorEntityDescription

    def __init__(
        self,
        coordinator: PelotonCoordinator,
        description: PelotonSensorEntityDescription,
        last_reset: tuple[str, datetime] | None = None,
    ) -> None:
        """Initialize the sensor.

        ``last_reset`` is (workout id, last_reset) that the statistics already
        use for the latest workout (see async_get_recorded_last_resets).
        """
        super().__init__(coordinator, description.unique_suffix)
        self.entity_description = description
        # (workout id, last_reset) of the workout the total belongs to.
        self._last_reset = last_reset
        # Last value shown, for keep_within.
        self._kept: datetime | None = None

    @property
    def native_value(self) -> StateType | datetime:
        """Return the value from the latest coordinator data."""
        value = self.entity_description.value_fn(self.coordinator.data)
        if (tolerance := self.entity_description.keep_within) is None:
            return value
        if (
            isinstance(value, datetime)
            and self._kept is not None
            and abs((value - self._kept).total_seconds()) <= tolerance
        ):
            return self._kept
        self._kept = value if isinstance(value, datetime) else None
        return value

    @property
    def last_reset(self) -> datetime | None:
        """Return when a per-workout total started.

        Home Assistant starts a new statistics cycle, and counts the total
        again, whenever last_reset changes, so it stays fixed for each
        workout. It is the workout's creation time: Peloton moves start_time
        forward by the pre-class countdown when a workout completes, but not
        created_at. The value first reported for a workout is kept even if
        Peloton changes it later.
        """
        if not self.entity_description.workout_total:
            return super().last_reset
        if (workout := self.coordinator.data.workout) is None:
            return None
        if self._last_reset is not None and self._last_reset[0] == workout.id:
            return self._last_reset[1]
        created = (
            workout.created_at if workout.created_at is not None else workout.start_time
        )
        if created is None:
            return None
        last_reset = dt_util.utc_from_timestamp(created)
        # Without an id there is nothing to keep the value for.
        if workout.id is not None:
            self._last_reset = (workout.id, last_reset)
        return last_reset

    @property
    def native_unit_of_measurement(self) -> str | None:
        """Return the unit, from the account's settings where it depends on them."""
        if (unit_fn := self.entity_description.unit_fn) is not None:
            return unit_fn(self.coordinator.data)
        return super().native_unit_of_measurement
