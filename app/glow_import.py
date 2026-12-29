"""Bring late smart meter readings into Home Assistant's Energy dashboard.

The Glow integration in Home Assistant only asks for *today's* total. When
Glow gets a day's readings late, today reads zero and the real figures never
reach Home Assistant. This job reads the last few days from Glow every couple
of hours and writes them into Home Assistant's long-term statistics against
the hour the energy was actually used, so the dashboard fills in correctly
once readings arrive.

It writes four statistics of its own and never touches the sensors':
  glow:electricity_consumption (kWh)   glow:electricity_cost (GBP)
  glow:gas_consumption (kWh)           glow:gas_cost (GBP)

It only runs once GLOW_USERNAME and GLOW_PASSWORD are in .env
(glow-setup.sh puts them there). Optional settings:
  GLOW_IMPORT=0             turn it off
  GLOW_IMPORT_MINUTES=120   how often to run
  GLOW_IMPORT_DAYS=10       how many days back to re-check each time
  GLOW_BACKFILL_DAYS=90     how far back to go the first time
"""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from mcp.server.fastmcp import FastMCP

from .glow_client import GlowClient, GlowError, glow_configured

log = logging.getLogger("ha-claude-bridge.glow-import")

FUELS = ("electricity", "gas")
_last: dict[str, Any] | None = None
_lock = asyncio.Lock()


def _enabled() -> bool:
    return os.environ.get("GLOW_IMPORT", "1").strip().lower() not in ("0", "false", "no", "off")


def _setting(name: str, default: int, low: int, high: int) -> int:
    try:
        return min(high, max(low, int(os.environ.get(name, default))))
    except ValueError:
        return default


def _metadata(fuel: str, kind: str) -> dict:
    energy = kind == "consumption"
    return {
        "source": "glow",
        "statistic_id": f"glow:{fuel}_{kind}",
        "name": f"Glow {fuel} {'usage' if energy else 'cost'}",
        "unit_of_measurement": "kWh" if energy else "GBP",
        "unit_class": "energy" if energy else None,
        "mean_type": 0,
        "has_sum": True,
    }


def merge(new: dict[datetime, float], existing: dict[datetime, float]) -> dict[datetime, float]:
    """Glow's figure for each hour, or what's already stored where Glow has
    nothing (a gap or a zero): a hiccup at Glow mustn't wipe good readings."""
    return {h: new.get(h) or existing.get(h) or 0.0 for h in new.keys() | existing.keys()}


def rows(values: dict[datetime, float], base: float, until: datetime | None) -> list[dict]:
    """Statistics rows with a running total, one per hour without gaps, up to
    `until`. Later hours are held back: Glow reports readings that haven't
    arrived yet as zero, and they'd look like real zeros on the dashboard."""
    if until is None or not values:
        return []
    out: list[dict] = []
    total = base
    hour = min(values)
    while hour <= until:
        amount = values.get(hour, 0.0)
        total += amount
        out.append({"start": hour.isoformat(), "state": round(amount, 5), "sum": round(total, 5)})
        hour += timedelta(hours=1)
    return out


def last_used(values: dict[datetime, float]) -> datetime | None:
    return max((h for h, v in values.items() if v > 0), default=None)


class GlowImporter:
    def __init__(self, get_ha: Callable[[], Any], get_ws: Callable[[], Any]) -> None:
        self._get_ha = get_ha
        self._get_ws = get_ws

    async def _tz(self) -> tzinfo:
        name = (await self._get_ha().config()).get("time_zone") or "Europe/London"
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            return timezone.utc

    async def _resume_from(self, stat_id: str, start: datetime) -> datetime | None:
        """`start`, or the last stored day if that's earlier (the bridge was
        off for a while). None if nothing is stored before `start`."""
        before = await self._get_ws().get_statistics(
            stat_id, start - timedelta(days=3650), start, "day", ["sum"]
        )
        if not before:
            return None
        return min(start, datetime.fromtimestamp(before[-1]["start"] / 1000, timezone.utc))

    async def _stored(self, stat_id: str, start: datetime) -> tuple[float, dict[datetime, float]]:
        """(running total just before `start`; {hour: amount} stored from
        `start` on)."""
        ws = self._get_ws()
        before = await ws.get_statistics(stat_id, start - timedelta(days=3650), start, "day", ["sum"])
        after = await ws.get_statistics(stat_id, start, None, "hour", ["state"])
        base = next((r["sum"] for r in reversed(before) if r.get("sum") is not None), None)
        return base or 0.0, {
            datetime.fromtimestamp(r["start"] / 1000, timezone.utc): r.get("state") or 0.0 for r in after
        }

    async def run(self, days: int | None = None) -> dict:
        global _last
        async with _lock:
            result: dict[str, Any] = {"started_at": _now(), "meters": {}}
            try:
                await self._run(days, result)
                result["ok"] = True
            except Exception as exc:  # noqa: BLE001 - reported in the status, never fatal
                result["ok"] = False
                result["error"] = str(exc) or type(exc).__name__
                log.warning("Glow import failed: %s", result["error"])
            result["finished_at"] = _now()
            _last = result
            return result

    async def _run(self, days: int | None, result: dict) -> None:
        tz = await self._tz()
        midnight = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
        end = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        usual = _setting("GLOW_IMPORT_DAYS", 10, 2, 90)

        def from_days(n: int) -> datetime:
            return (midnight - timedelta(days=n)).astimezone(timezone.utc)

        async with GlowClient() as glow:
            await glow.sign_in()
            resources = await glow.resources()
            for fuel in FUELS:
                candidates = [r for r in resources if r["classifier"] == f"{fuel}.consumption"]
                if not candidates:
                    result["meters"][fuel] = {"note": "Glow lists no such meter."}
                    continue
                note = None
                for cand in candidates:
                    try:
                        await glow.catch_up(cand["id"])
                    except GlowError as exc:  # the readings Glow already has are still worth importing
                        note = f"Glow couldn't fetch newer readings: {exc}"

                start = from_days(days or usual)
                stat_id = f"glow:{fuel}_consumption"
                start = await self._resume_from(stat_id, start) or from_days(
                    max(days or 0, _setting("GLOW_BACKFILL_DAYS", 90, 2, 390))
                )
                base, stored = await self._stored(stat_id, start)

                # With more than one meter of this kind on the account, use
                # the one with the most recent reading: the others are old
                # entries that stopped reporting.
                fresh, chosen = await _freshest(glow, candidates, start, end)
                usage = merge(fresh, stored)
                until = last_used(usage)
                stats = rows(usage, base, until)
                if stats:
                    await self._get_ws().import_statistics(_metadata(fuel, "consumption"), stats)
                meter = {
                    "statistic_id": stat_id,
                    "hours_written": len(stats),
                    "from": stats[0]["start"] if stats else None,
                    "latest_reading": until.astimezone(tz).isoformat(timespec="minutes") if until else None,
                    "kwh_by_day": _by_day(usage, tz, until),
                }
                if len(candidates) > 1:
                    meter["meters_on_account"] = len(candidates)
                    meter["using"] = chosen["entity_name"] or chosen["entity"]

                cost_id = next(
                    (
                        r["id"]
                        for r in resources
                        if r["classifier"] == f"{fuel}.consumption.cost"
                        and (r["entity"] == chosen["entity"] or len(candidates) == 1)
                    ),
                    None,
                )
                if cost_id and until:
                    cost_stat = f"glow:{fuel}_cost"
                    cost_base, cost_stored = await self._stored(cost_stat, start)
                    cost = merge(await glow.hourly(cost_id, start, end), cost_stored)
                    cost_rows = rows(cost, cost_base, until)
                    if cost_rows:
                        await self._get_ws().import_statistics(_metadata(fuel, "cost"), cost_rows)
                        meter["cost_statistic_id"] = cost_stat
                        meter["gbp_by_day"] = _by_day(cost, tz, until)
                if note:
                    meter["note"] = note
                result["meters"][fuel] = meter

    async def loop(self) -> None:
        await asyncio.sleep(60)  # let the bridge finish starting
        while True:
            if _enabled() and glow_configured():
                await self.run()
            await asyncio.sleep(_setting("GLOW_IMPORT_MINUTES", 120, 30, 1440) * 60)


async def _freshest(glow: GlowClient, candidates: list[dict], start: datetime, end: datetime):
    """(hourly readings, resource) for the candidate whose latest non-zero
    reading is newest; the first listed wins a tie."""
    best: tuple[dict, dict] | None = None
    best_at: datetime | None = None
    for cand in candidates:
        values = await glow.hourly(cand["id"], start, end)
        at = last_used(values)
        if best is None or (at is not None and (best_at is None or at > best_at)):
            best, best_at = (values, cand), at
    return best


def _by_day(values: dict[datetime, float], tz: tzinfo, until: datetime | None) -> dict[str, float]:
    """Totals for the last 7 local days that have readings, for checking
    against the Bright app."""
    days: dict[str, float] = {}
    for hour, amount in sorted(values.items()):
        if until is None or hour > until:
            break
        key = hour.astimezone(tz).date().isoformat()
        days[key] = days.get(key, 0.0) + amount
    return {d: round(v, 2) for d, v in list(days.items())[-7:]}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def install(app, get_ha: Callable[[], Any], get_ws: Callable[[], Any], mcp: FastMCP) -> None:
    """Start the import loop with the web app, and register its tools."""
    importer = GlowImporter(get_ha, get_ws)
    inner = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(a):
        async with inner(a) as state:
            task = asyncio.create_task(importer.loop())
            try:
                yield state
            finally:
                task.cancel()

    app.router.lifespan_context = lifespan

    @mcp.tool()
    async def glow_import_status() -> dict:
        """Show the late smart meter readings import (Glow / Bright app into
        the Energy dashboard): whether it's set up, how often it runs, and
        what the last run brought in, with daily totals to compare with the
        Bright app. Read-only. If it isn't set up, Rich runs glow-setup.sh on
        the Unraid server himself; never ask for his Glow password in chat."""
        return {
            "configured": glow_configured(),
            "enabled": _enabled(),
            "every_minutes": _setting("GLOW_IMPORT_MINUTES", 120, 30, 1440),
            "running_now": _lock.locked(),
            "last_run": _last,
        }

    @mcp.tool()
    async def glow_import_now(days: int | None = None) -> dict:
        """Fetch smart meter readings from Glow now and write them to the
        Energy dashboard's statistics (glow:electricity_consumption,
        glow:electricity_cost, glow:gas_consumption, glow:gas_cost). Safe to
        repeat: it rewrites the same hours.

        Args:
            days: how many days back to re-read (1-390). Omit for the usual window.
        """
        if not glow_configured():
            raise ValueError(
                "Glow isn't set up: Rich needs to run glow-setup.sh on the Unraid server."
            )
        if days is not None and not 1 <= days <= 390:
            raise ValueError("days must be between 1 and 390")
        return await importer.run(days)
