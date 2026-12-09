"""Interval-average power derived from DOP2 current-programme energy."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.const import EntityCategory, UnitOfPower
from homeassistant.helpers import entity_registry as er

from custom_components.miele_lan import sensor as sensor_mod
from custom_components.miele_lan.const import (
    DISHWASHER_FAMILY,
    DOMAIN,
    DRYER_TYPES,
    WASHER_TYPES,
    MieleAppliance,
)
from custom_components.miele_lan.coordinator import (
    AVERAGE_POWER_STALE_AFTER,
    MieleLanCoordinator,
    MieleLanData,
)
from custom_components.miele_lan.dop2 import parse_global_device_context
from tests.support import fake_entry, fixture_bytes, run_unloads

FAB = "000000000001"
AVERAGE_POWER_ID = f"{FAB}_dop2_average_power"


def _coordinator() -> MieleLanCoordinator:
    coord = MieleLanCoordinator.__new__(MieleLanCoordinator)
    coord._data = MieleLanData()
    coord._average_power_sample = None
    return coord


def _sample(coord: MieleLanCoordinator, energy_wh, now: float) -> dict:
    context = {} if energy_wh is ... else {"current_energy_wh": energy_wh}
    coord._update_average_power(context, now)
    return context


def test_two_samples_use_the_actual_elapsed_time() -> None:
    coord = _coordinator()
    first = _sample(coord, 37, 100.0)
    assert first["average_power_w"] is None
    assert first["average_power_calculated_at"] is None

    second = _sample(coord, 381, 700.0)
    assert second["average_power_w"] == 2064.0
    assert second["average_power_period_s"] == 600.0
    assert second["average_power_calculated_at"] == 700.0

    third = _sample(coord, 430, 1360.0)
    assert third["average_power_w"] == 267.3
    assert third["average_power_period_s"] == 660.0


def test_an_unchanged_counter_is_a_zero_watt_interval() -> None:
    coord = _coordinator()
    _sample(coord, 381, 100.0)
    assert _sample(coord, 381, 700.0)["average_power_w"] == 0.0


def test_a_reset_establishes_a_new_baseline_without_negative_power() -> None:
    coord = _coordinator()
    _sample(coord, 19, 0.0)
    assert _sample(coord, 855, 600.0)["average_power_w"] == 5016.0
    reset = _sample(coord, 0, 1200.0)
    assert reset["average_power_w"] is None
    assert reset["average_power_period_s"] is None
    assert _sample(coord, 19, 1800.0)["average_power_w"] is None
    assert _sample(coord, 37, 2400.0)["average_power_w"] == 108.0


def test_a_stale_baseline_cannot_span_time_between_programmes() -> None:
    coord = _coordinator()
    _sample(coord, 37, 0.0)
    assert _sample(coord, 381, AVERAGE_POWER_STALE_AFTER + 1)["average_power_w"] is None
    assert _sample(coord, 430, AVERAGE_POWER_STALE_AFTER + 601)["average_power_w"] == 294.0


@pytest.mark.parametrize("invalid", [None, True, "381"])
def test_a_missing_or_invalid_counter_discards_the_baseline(invalid) -> None:
    coord = _coordinator()
    _sample(coord, 37, 100.0)
    context = _sample(coord, invalid, 700.0)
    assert context["average_power_w"] is None
    assert _sample(coord, 381, 1300.0)["average_power_w"] is None


def test_zero_elapsed_time_produces_no_value() -> None:
    coord = _coordinator()
    _sample(coord, 37, 100.0)
    assert _sample(coord, 381, 100.0)["average_power_w"] is None


def _def(key: str) -> sensor_mod.MieleLanDeviceContextSensorDef:
    return next(d for d in sensor_mod.DEVICE_CONTEXT_SENSORS if d.description.key == key)


def test_average_power_sensor_definition() -> None:
    definition = _def("dop2_average_power")
    description = definition.description
    assert set(definition.types) == {
        *DISHWASHER_FAMILY, *WASHER_TYPES, *DRYER_TYPES, MieleAppliance.WASHER_DRYER,
    }
    assert description.translation_key == "average_power"
    assert description.native_unit_of_measurement == UnitOfPower.WATT
    assert description.device_class == sensor_mod.SensorDeviceClass.POWER
    assert description.state_class == sensor_mod.SensorStateClass.MEASUREMENT
    assert description.entity_category == EntityCategory.DIAGNOSTIC


@pytest.mark.asyncio
async def test_average_power_entity_expires_and_exposes_its_interval(new_coordinator, monkeypatch) -> None:
    context = {
        "average_power_w": 267.3,
        "average_power_period_s": 660.0,
        "average_power_calculated_at": 1000.0,
    }
    coord = new_coordinator(
        SimpleNamespace(route=FAB), FAB, device_context=context, publish=True,
    )
    entity = sensor_mod.MieleLanAveragePowerSensor(
        coord, _def("dop2_average_power").description,
    )
    monkeypatch.setattr(sensor_mod.time, "monotonic", lambda: 1200.0)
    assert entity.native_value == 267.3
    assert entity.available
    assert entity.extra_state_attributes == {"averaging_period_seconds": 660}

    monkeypatch.setattr(
        sensor_mod.time, "monotonic", lambda: 1000.0 + AVERAGE_POWER_STALE_AFTER + 1,
    )
    assert entity.native_value is None
    assert not entity.available
    assert entity.extra_state_attributes == {}


@pytest.mark.asyncio
async def test_late_creation_requires_evidence_of_the_energy_counter(new_coordinator) -> None:
    coord = new_coordinator(
        SimpleNamespace(route=FAB, wake=AsyncMock()),
        FAB,
        ident={"device_type": int(MieleAppliance.WASHING_MACHINE)},
        publish=True,
    )

    def average_entities(fixture: str):
        coord._data.device_context = parse_global_device_context(fixture_bytes(fixture))
        created = {
            d.description.key
            for d in sensor_mod.DEVICE_CONTEXT_SENSORS
            if d.description.key != sensor_mod.AVERAGE_POWER
        }
        return [
            entity for entity in sensor_mod._new_late_entities(coord, created)
            if entity.unique_id == AVERAGE_POWER_ID
        ]

    assert average_entities("wej885_dop2_1585.hex") == []
    [entity] = average_entities("wci660_dop2_1585_running.hex")
    assert isinstance(entity, sensor_mod.MieleLanAveragePowerSensor)
    assert entity.native_value is None  # a second sample is still needed


@pytest.mark.asyncio
async def test_registered_sensor_reappears_without_restoring_a_stale_value(new_coordinator) -> None:
    client = SimpleNamespace(wake=AsyncMock(return_value={}), route=FAB)
    unloads = []
    entry = fake_entry("e", unloads)
    coord = new_coordinator(
        client, FAB,
        entry=entry,
        ident={"device_type": int(MieleAppliance.WASHING_MACHINE)},
        device_context={},
        publish=True,
        register=FAB,
    )
    er.async_get(coord.hass).async_get_or_create("sensor", DOMAIN, AVERAGE_POWER_ID)
    batches = []
    try:
        await sensor_mod.async_setup_entry(coord.hass, entry, batches.append)
        entity = next(e for e in batches[0] if e.unique_id == AVERAGE_POWER_ID)
        assert isinstance(entity, sensor_mod.MieleLanAveragePowerSensor)
        assert entity.native_value is None
        assert not entity.available
    finally:
        run_unloads(unloads)
        coord._async_unsub_refresh()
