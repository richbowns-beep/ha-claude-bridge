"""Glow import: picking the live meter when the account lists more than one.

Run with: python -m pytest tests
"""

import asyncio
from datetime import datetime, timedelta, timezone

from app import glow_import

H0 = datetime(2026, 12, 20, tzinfo=timezone.utc)


def series(first: datetime, hours: int, value: float) -> dict:
    return {first + timedelta(hours=i): value for i in range(hours)}


# An old electricity entry that stopped at Christmas, and the live one.
RESOURCES = [
    {"entity": "old", "entity_name": "DCC Sourced (old)", "classifier": "electricity.consumption", "id": "e-old"},
    {"entity": "old", "entity_name": "DCC Sourced (old)", "classifier": "electricity.consumption.cost", "id": "c-old"},
    {"entity": "new", "entity_name": "DCC Sourced", "classifier": "electricity.consumption", "id": "e-new"},
    {"entity": "new", "entity_name": "DCC Sourced", "classifier": "electricity.consumption.cost", "id": "c-new"},
    {"entity": "new", "entity_name": "DCC Sourced", "classifier": "gas.consumption", "id": "g"},
]
READINGS = {
    "e-old": series(H0, 5 * 24, 0.5),          # stops on 25 Dec
    "c-old": series(H0, 5 * 24, 10.0),
    "e-new": series(H0, 8 * 24, 0.7),          # runs to 28 Dec
    "c-new": series(H0, 8 * 24, 20.0),
    "g": series(H0, 7 * 24, 3.0),
}


class FakeGlow:
    def __init__(self, *a, **k):
        self.asked = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    async def sign_in(self):
        pass

    async def resources(self):
        return RESOURCES

    async def catch_up(self, rid):
        pass

    async def hourly(self, rid, start, end):
        self.asked.append(rid)
        return {h: v for h, v in READINGS[rid].items() if start <= h < end}


class FakeHA:
    async def config(self):
        return {"time_zone": "UTC"}


class FakeWS:
    def __init__(self):
        self.imported = {}

    async def get_statistics(self, stat_id, start, end, period, types):
        return []

    async def import_statistics(self, metadata, rows):
        self.imported[metadata["statistic_id"]] = rows


def test_uses_the_meter_with_the_newest_readings(monkeypatch):
    monkeypatch.setattr(glow_import, "GlowClient", FakeGlow)
    ws = FakeWS()
    importer = glow_import.GlowImporter(lambda: FakeHA(), lambda: ws)
    result = asyncio.run(importer.run(days=30))
    assert result["ok"], result
    elec = result["meters"]["electricity"]
    assert elec["meters_on_account"] == 2
    assert elec["using"] == "DCC Sourced"
    assert elec["latest_reading"].startswith("2026-12-27T23:00")
    # Usage and cost both come from the live entry.
    assert ws.imported["glow:electricity_consumption"][0]["state"] == 0.7
    assert ws.imported["glow:electricity_cost"][0]["state"] == 20.0
    # Gas has one meter: unchanged behaviour, no extra fields.
    gas = result["meters"]["gas"]
    assert "meters_on_account" not in gas
    assert ws.imported["glow:gas_consumption"][-1]["start"].startswith("2026-12-26T23:00")


def test_single_meter_keeps_its_cost(monkeypatch):
    only = [r for r in RESOURCES if r["entity"] == "old"]
    monkeypatch.setattr(glow_import, "GlowClient", FakeGlow)
    monkeypatch.setattr(FakeGlow, "resources", lambda self: _const(only))
    ws = FakeWS()
    result = asyncio.run(glow_import.GlowImporter(lambda: FakeHA(), lambda: ws).run(days=30))
    elec = result["meters"]["electricity"]
    assert "using" not in elec
    assert ws.imported["glow:electricity_cost"][0]["state"] == 10.0


async def _const(v):
    return v
