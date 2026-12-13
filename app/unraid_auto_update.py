"""Nightly automatic Docker container updates on Unraid.

Once a night (the first check after UNRAID_AUTO_UPDATE_HOUR, local time)
the bridge asks Unraid which containers have a newer image and updates
them one at a time with Unraid's own updater, exactly as
unraid_update_containers does. It runs inside the bridge, so it needs the
same API key permission (Docker -> Update) and nothing on the Unraid host.

Never touched automatically:
  - the bridge and its cloudflared tunnel (UNRAID_PROTECTED_CONTAINERS);
  - Home Assistant: ha-nightly-update.sh updates it, after taking a backup
    and skipping brand-new .0 releases;
  - anything listed in UNRAID_AUTO_UPDATE_EXCLUDE.

Afterwards it leaves a notification in Home Assistant saying what was
updated (or what failed), and unraid_auto_update_status reports the last
run. Settings (in .env, read at every check, so a restart isn't needed for
the hour or exclusions; on/off is read each night too):
  UNRAID_AUTO_UPDATE=0             turn it off
  UNRAID_AUTO_UPDATE_HOUR=5        hour of the night to run (0-23)
  UNRAID_AUTO_UPDATE_EXCLUDE=plex  containers to leave alone
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from mcp.server.fastmcp import FastMCP

from . import unraid_actions
from .unraid_client import UnraidError, unraid_configured
from .unraid_tools import Q_CONTAINER_UPDATES, Q_CONTAINERS, _container_name, get_unraid

log = logging.getLogger("ha-claude-bridge.auto-update")

CHECK_EVERY = 300.0  # seconds between clock checks
STATE_DIR = Path(os.environ.get("BRIDGE_STATE_DIR", "/srv/state"))
STATUS_FILE = STATE_DIR / "container-auto-update.json"
_HA_IMAGE = re.compile(r"home-?assistant", re.I)

_last: dict[str, Any] | None = None
_running = False


def _enabled() -> bool:
    return os.environ.get("UNRAID_AUTO_UPDATE", "1").strip().lower() not in ("0", "false", "no", "off")


def _hour() -> int:
    try:
        return min(23, max(0, int(os.environ.get("UNRAID_AUTO_UPDATE_HOUR", "5"))))
    except ValueError:
        return 5


def _excluded() -> set[str]:
    raw = os.environ.get("UNRAID_AUTO_UPDATE_EXCLUDE", "")
    return {n.strip().lstrip("/").lower() for n in raw.split(",") if n.strip()}


def _load_last() -> dict | None:
    global _last
    if _last is None:
        try:
            _last = json.loads(STATUS_FILE.read_text())
        except (FileNotFoundError, ValueError):
            _last = None
    return _last


def _save_last(result: dict) -> None:
    global _last
    _last = result
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = STATUS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(result))
        tmp.replace(STATUS_FILE)
    except OSError as exc:
        log.warning("Couldn't save auto-update status: %s", exc)


class AutoUpdater:
    def __init__(self, get_ha: Callable[[], Any]) -> None:
        self._get_ha = get_ha
        self._tz: tzinfo | None = None

    async def tz(self) -> tzinfo:
        """Home Assistant's time zone, so "5 o'clock" means Rich's 5 o'clock."""
        if self._tz is None:
            name = os.environ.get("TZ", "").strip()
            try:
                name = (await self._get_ha().config()).get("time_zone") or name
            except Exception:  # noqa: BLE001 - HA down: fall back, retry next time
                if not name:
                    return timezone.utc
            try:
                self._tz = ZoneInfo(name) if name else timezone.utc
            except (ZoneInfoNotFoundError, ValueError):
                self._tz = timezone.utc
        return self._tz

    async def next_run(self) -> str:
        tz = await self.tz()
        now = datetime.now(tz)
        run = now.replace(hour=_hour(), minute=0, second=0, microsecond=0)
        last = _load_last() or {}
        if run <= now and (now.hour != _hour() or last.get("date") == now.date().isoformat()):
            run += timedelta(days=1)
        return run.isoformat(timespec="minutes")

    async def due(self) -> bool:
        if not (_enabled() and unraid_configured()) or _running:
            return False
        now = datetime.now(await self.tz())
        if now.hour != _hour():
            return False
        return (_load_last() or {}).get("date") != now.date().isoformat()

    async def candidates(self) -> tuple[list[dict], list[dict]]:
        """(containers to update, [{container, reason}] left alone)."""
        client = get_unraid()
        statuses = (await client.query(Q_CONTAINER_UPDATES)).get("docker") or {}
        wanted = {
            s["name"].lstrip("/").lower()
            for s in statuses.get("containerUpdateStatuses") or []
            if s.get("updateStatus") == "UPDATE_AVAILABLE"
        }
        containers = ((await client.query(Q_CONTAINERS)).get("docker") or {}).get("containers") or []
        protected = unraid_actions._protected_names()
        excluded = _excluded()
        go: list[dict] = []
        skipped: list[dict] = []
        for c in containers:
            name = _container_name(c)
            if name.lower() not in wanted:
                continue
            if name.lower() in protected or unraid_actions._is_self(c):
                reason = "the bridge or its tunnel: update with update.sh"
            elif _HA_IMAGE.search(str(c.get("image", ""))) or _HA_IMAGE.search(name):
                reason = "Home Assistant: the nightly HA update handles it, after a backup"
            elif name.lower() in excluded:
                reason = "listed in UNRAID_AUTO_UPDATE_EXCLUDE"
            else:
                go.append(c)
                continue
            skipped.append({"container": name, "reason": reason})
        return go, skipped

    async def run(self) -> dict:
        global _running
        _running = True
        tz = await self.tz()
        today = datetime.now(tz).date().isoformat()
        result: dict[str, Any] = {"date": today, "started_at": unraid_actions._now()}
        try:
            go, skipped = await self.candidates()
            result["skipped"] = skipped
            if go:
                job = unraid_actions._new_job("update", go, [])
                result["job_id"] = job["job_id"]
                log.info("Auto-updating %s", ", ".join(job["containers"]))
                await unraid_actions._run_job(job, go, unraid_actions._update_one)
                result["results"] = job["results"]
                result["state"] = job["state"]
            else:
                result["results"] = []
                result["state"] = "nothing to update"
        except UnraidError as exc:
            result["state"] = "failed"
            result["error"] = unraid_actions._friendly(exc)
            log.warning("Auto-update failed: %s", exc)
        finally:
            _running = False
        result["finished_at"] = unraid_actions._now()
        _save_last(result)
        if result.get("results") or result.get("error"):
            await self.notify(result)
        return result

    async def notify(self, result: dict) -> None:
        ok = [r["container"] for r in result.get("results", []) if r.get("ok")]
        bad = [r for r in result.get("results", []) if not r.get("ok")]
        lines = []
        if ok:
            lines.append("Updated: " + ", ".join(ok) + ".")
        for r in bad:
            lines.append(f"{r['container']} didn't update cleanly: {r.get('error') or r.get('status') or r.get('state')}.")
        if result.get("error"):
            lines.append(f"The automatic update couldn't run: {result['error']}")
        try:
            await self._get_ha().call_service(
                "persistent_notification", "create",
                data={
                    "title": "Unraid container updates" + (" - check these" if bad or result.get("error") else ""),
                    "message": "\n".join(lines),
                    "notification_id": "unraid_container_auto_update",
                },
            )
        except Exception as exc:  # noqa: BLE001 - a missed notification mustn't break the loop
            log.warning("Couldn't leave a notification in Home Assistant: %s", exc)

    async def loop(self) -> None:
        await asyncio.sleep(30)  # let the bridge finish starting
        while True:
            try:
                if await self.due():
                    await self.run()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - keep the loop alive whatever happens
                log.exception("Auto-update check failed")
            await asyncio.sleep(CHECK_EVERY)


def install(app, get_ha: Callable[[], Any], mcp: FastMCP) -> None:
    """Start the nightly loop with the web app, and register its status tool."""
    updater = AutoUpdater(get_ha)
    inner = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(a):
        async with inner(a) as state:
            task = asyncio.create_task(updater.loop())
            try:
                yield state
            finally:
                task.cancel()

    app.router.lifespan_context = lifespan

    @mcp.tool()
    async def unraid_auto_update_status() -> dict:
        """Show the nightly automatic container updates: whether they're on,
        when the next run is, which containers they leave alone, and what
        the last run updated (or why it failed). Read-only. Rich turns it
        off with UNRAID_AUTO_UPDATE=0 in the bridge's .env, changes the hour
        with UNRAID_AUTO_UPDATE_HOUR, and lists containers to leave alone in
        UNRAID_AUTO_UPDATE_EXCLUDE (then run update.sh)."""
        out: dict[str, Any] = {
            "enabled": _enabled() and unraid_configured(),
            "hour": _hour(),
            "time_zone": str(await updater.tz()),
            "excluded": sorted(_excluded()),
            "always_left_alone": "the bridge, its cloudflared tunnel and Home Assistant "
            "(Home Assistant has its own nightly update with a backup first)",
            "last_run": _load_last(),
        }
        if out["enabled"]:
            out["next_run"] = await updater.next_run()
        elif not unraid_configured():
            out["why_off"] = "UNRAID_URL / UNRAID_API_KEY aren't set."
        else:
            out["why_off"] = "UNRAID_AUTO_UPDATE=0 in .env."
        if _running:
            out["running_now"] = True
        try:
            go, skipped = await updater.candidates()
            out["would_update_next"] = [_container_name(c) for c in go]
            out["updates_waiting_but_skipped"] = skipped
        except UnraidError as exc:
            out["update_check_error"] = str(exc)
        return out
