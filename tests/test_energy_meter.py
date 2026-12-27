"""set_energy_meter against a fake Home Assistant websocket client.

Run with: python -m pytest tests
"""

import asyncio
import copy

import pytest

from app import server

METER = "sensor.home_smart_electricity_meter_usage_today"
COST = "sensor.home_smart_electricity_meter_cost_today"

GAS = {
    "type": "gas",
    "stat_energy_from": "sensor.home_smart_gas_meter_usage_today",
    "stat_cost": "sensor.home_smart_gas_meter_cost_today",
    "entity_energy_price": None,
    "number_energy_price": None,
}


class FakeWS:
    def __init__(self, prefs):
        self.prefs = prefs
        self.saved = []

    async def get_energy_prefs(self):
        return copy.deepcopy(self.prefs)

    async def save_energy_prefs(self, **changes):
        for source in changes.get("energy_sources", []):
            # What Home Assistant 2026.12 rejects.
            assert "flow_from" not in source and "flow_to" not in source
        self.saved.append(copy.deepcopy(changes))
        self.prefs.update(copy.deepcopy(changes))

    async def validate_energy(self):
        return {"energy_sources": [], "device_consumption": []}


@pytest.fixture
def fake(monkeypatch):
    def install(prefs):
        ws = FakeWS(prefs)
        monkeypatch.setattr(server, "get_ws_client", lambda: ws)
        return ws

    return install


def run(**kwargs):
    return asyncio.run(server.set_energy_meter(**kwargs))


def test_adds_flat_grid_source_to_empty_prefs(fake):
    ws = fake({"energy_sources": [], "device_consumption": []})
    run(kind="electricity", consumption_entity=METER, cost_entity=COST)
    assert ws.prefs["energy_sources"] == [
        {
            "type": "grid",
            "stat_energy_from": METER,
            "stat_cost": COST,
            "entity_energy_price": None,
            "number_energy_price": None,
            "stat_energy_to": None,
            "stat_compensation": None,
            "entity_energy_price_export": None,
            "number_energy_price_export": None,
        }
    ]


def test_adds_to_prefs_with_nothing_set(fake):
    ws = fake({})
    run(kind="electricity", consumption_entity=METER, price_per_unit=0.25)
    [source] = ws.prefs["energy_sources"]
    assert source["type"] == "grid" and source["number_energy_price"] == 0.25


def test_updates_existing_grid_source_and_leaves_gas_alone(fake):
    grid = {
        "type": "grid",
        "stat_energy_from": METER,
        "stat_cost": COST,
        "entity_energy_price": None,
        "number_energy_price": None,
        "stat_energy_to": None,
        "stat_compensation": None,
        "entity_energy_price_export": None,
        "number_energy_price_export": None,
    }
    ws = fake({"energy_sources": [copy.deepcopy(GAS), copy.deepcopy(grid)]})
    run(kind="electricity", consumption_entity=METER, price_per_unit=0.23229)

    gas, updated = ws.prefs["energy_sources"]
    assert gas == GAS
    assert updated == {
        **grid,
        "stat_cost": None,
        "number_energy_price": 0.23229,
    }
    assert len(ws.saved) == 1


def test_second_meter_gets_its_own_grid_source(fake):
    other = "sensor.second_meter_usage_today"
    ws = fake({"energy_sources": [copy.deepcopy(GAS)]})
    run(kind="electricity", consumption_entity=METER)
    run(kind="electricity", consumption_entity=other)
    sources = ws.prefs["energy_sources"]
    assert sources[0] == GAS
    assert [s["stat_energy_from"] for s in sources[1:]] == [METER, other]


def test_rejects_more_than_one_costing_option(fake):
    ws = fake({"energy_sources": []})
    with pytest.raises(ValueError):
        run(kind="electricity", consumption_entity=METER, cost_entity=COST, price_per_unit=0.2)
    assert ws.saved == []
