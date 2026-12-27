"""Async wrapper around Home Assistant's WebSocket API.

Used for the device/entity registry — data Home Assistant's REST API does
not expose at all. Opens a short-lived connection per call rather than
holding one open, since these tools are used occasionally (audits, cleanup)
rather than on a hot path.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import os
from typing import Any

import websockets


class HAWebSocketError(RuntimeError):
    """Raised when Home Assistant's WebSocket API returns an error. `code` is
    Home Assistant's own error code (e.g. "not_found"), if it gave one."""

    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


class HAWebSocketClient:
    def __init__(self, base_url: str | None = None, token: str | None = None) -> None:
        base_url = (base_url or os.environ["HA_URL"]).rstrip("/")
        self._token = token or os.environ["HA_TOKEN"]
        if base_url.startswith("https://"):
            ws_base = "wss://" + base_url[len("https://"):]
        elif base_url.startswith("http://"):
            ws_base = "ws://" + base_url[len("http://"):]
        else:
            ws_base = base_url
        self._url = f"{ws_base}/api/websocket"
        self._id_counter = itertools.count(1)

    async def _call(self, msg_type: str, **kwargs: Any) -> Any:
        async with websockets.connect(self._url, open_timeout=15, close_timeout=5) as ws:
            await ws.recv()  # auth_required
            await ws.send(json.dumps({"type": "auth", "access_token": self._token}))
            auth_resp = json.loads(await ws.recv())
            if auth_resp.get("type") != "auth_ok":
                raise HAWebSocketError(f"WebSocket auth failed: {auth_resp}")
            msg_id = next(self._id_counter)
            await ws.send(json.dumps({"id": msg_id, "type": msg_type, **kwargs}))
            while True:
                resp = json.loads(await ws.recv())
                if resp.get("id") != msg_id:
                    continue
                if not resp.get("success", False):
                    error = resp.get("error") or {}
                    detail = error.get("message") if isinstance(error, dict) else None
                    raise HAWebSocketError(
                        f"{msg_type} failed: {detail}" if detail else f"{msg_type} -> {error}",
                        code=error.get("code") if isinstance(error, dict) else None,
                    )
                return resp.get("result")

    async def list_todo_items(self, entity_id: str) -> list[dict]:
        """Items on one to-do list. REST can only return these through a
        service call with a response, so use the todo WebSocket command."""
        result = await self._call("todo/item/list", entity_id=entity_id)
        return (result or {}).get("items", [])

    async def call_service(
        self,
        domain: str,
        service: str,
        entity_id: str | None = None,
        data: dict | None = None,
        timeout: float = 60.0,
    ) -> Any:
        """Call a service over the WebSocket API. Unlike REST, which answers
        a failed call with a bare 500 (and whose 15 s client timeout expires
        before a slow Zigbee command fails), this returns Home Assistant's
        own error message, e.g. "Failed to send request: device did not
        respond"."""
        kwargs: dict[str, Any] = {"domain": domain, "service": service}
        if data:
            kwargs["service_data"] = data
        if entity_id:
            kwargs["target"] = {"entity_id": entity_id}
        try:
            return await asyncio.wait_for(self._call("call_service", **kwargs), timeout)
        except asyncio.TimeoutError:
            raise HAWebSocketError(
                f"{domain}.{service} got no answer from Home Assistant within "
                f"{timeout:.0f} s. The device may not be responding; check "
                "get_error_log in a minute."
            ) from None

    async def list_devices(self) -> list[dict]:
        return await self._call("config/device_registry/list")

    async def get_error_log(self) -> list[dict]:
        """Return Home Assistant's structured system/error log (the same
        feed behind Settings -> System -> Logs), via the built-in system_log
        integration's WebSocket command. Each entry: name (Python logger),
        message (list of up to 5 recent message strings, newest last),
        level, source ([file, line]), timestamp (unix time of the most
        recent occurrence), first_occurred (unix time), exception (full
        traceback text, if any), count (total occurrences). This is the
        real error/traceback behind an otherwise-generic REST failure."""
        return await self._call("system_log/list")

    async def get_device(self, device_id: str) -> dict:
        """Return the raw device registry entry (including `connections`,
        which carries the Zigbee IEEE address for ZHA devices) — unlike the
        server's list_devices tool, which trims the fields down."""
        devices = await self.list_devices()
        device = next((d for d in devices if d.get("id") == device_id), None)
        if device is None:
            raise HAWebSocketError(f"No device with id {device_id!r} found in the registry")
        return device

    async def list_registry_entities(self) -> list[dict]:
        return await self._call("config/entity_registry/list")

    async def get_registry_entity(self, entity_id: str) -> dict:
        """Return one full entity registry entry, including `options` (where
        per-assistant voice exposure settings such as `cloud.alexa` live),
        which the registry list call leaves out."""
        return await self._call("config/entity_registry/get", entity_id=entity_id)

    async def list_exposed_entities(self) -> dict[str, dict[str, bool]]:
        """Return {entity_id: {assistant: True, ...}} for every entity
        explicitly exposed to a voice assistant (Settings -> Voice assistants
        -> Expose). Entities with no stored setting are not listed, even if
        the assistant's "expose new entities" default would expose them."""
        result = await self._call("homeassistant/expose_entity/list")
        return (result or {}).get("exposed_entities", {})

    async def get_expose_new_entities(self, assistant: str) -> bool:
        """Whether new entities are exposed to `assistant` by default."""
        result = await self._call("homeassistant/expose_new_entities/get", assistant=assistant)
        return bool((result or {}).get("expose_new"))

    async def expose_entities(
        self, entity_ids: list[str], assistants: list[str], should_expose: bool
    ) -> dict:
        """Expose or unexpose entities to voice assistants — the same call
        as the toggles in Settings -> Voice assistants -> Expose."""
        return await self._call(
            "homeassistant/expose_entity",
            assistants=assistants,
            entity_ids=entity_ids,
            should_expose=should_expose,
        )

    async def set_expose_new_entities(self, assistant: str, expose_new: bool) -> Any:
        """Turn an assistant's "expose new entities" default on or off."""
        return await self._call(
            "homeassistant/expose_new_entities/set", assistant=assistant, expose_new=expose_new
        )

    async def update_entity_options(
        self, entity_id: str, options_domain: str, options: dict[str, Any]
    ) -> dict:
        """Replace one domain's options on an entity registry entry (e.g.
        options_domain="sensor", options={"unit_of_measurement": "°C"}) —
        what the unit picker in an entity's settings dialog sets."""
        return await self._call(
            "config/entity_registry/update",
            entity_id=entity_id,
            options_domain=options_domain,
            options=options,
        )

    async def get_backup_config(self) -> dict:
        """Return the automatic-backup settings (Settings -> System -> Backups)."""
        return await self._call("backup/config/info")

    async def get_backup_agents(self) -> dict:
        """Return the backup locations (agents) HA can write to."""
        return await self._call("backup/agents/info")

    async def list_zha_devices(self) -> list[dict]:
        """Return ZHA's own view of every Zigbee device (zha/devices): its
        role (Coordinator/Router/EndDevice), link quality (lqi/rssi), when it
        was last heard from, whether ZHA considers it available, and the
        neighbour table each router reports."""
        return await self._call("zha/devices")

    async def reconfigure_zha_device(self, ieee: str, timeout: float = 60.0) -> dict:
        """Re-interview and reconfigure a ZHA device: the same websocket
        command the "Reconfigure" button on a ZHA device page sends. ZHA has
        no reconfigure *service*, so this cannot go through the REST API.

        HA acknowledges the command at once, then streams progress events
        (one per cluster bind / reporting setup, then "zha_channel_cfg_done").
        Collect them until done or `timeout` seconds pass. HA carries on with
        the reconfiguration even if we stop listening earlier."""
        async with websockets.connect(self._url, open_timeout=15, close_timeout=5) as ws:
            await ws.recv()  # auth_required
            await ws.send(json.dumps({"type": "auth", "access_token": self._token}))
            auth_resp = json.loads(await ws.recv())
            if auth_resp.get("type") != "auth_ok":
                raise HAWebSocketError(f"WebSocket auth failed: {auth_resp}")
            msg_id = next(self._id_counter)
            await ws.send(json.dumps({"id": msg_id, "type": "zha/devices/reconfigure", "ieee": ieee}))

            binds: list[dict] = []
            reporting: list[dict] = []
            completed = False
            loop = asyncio.get_running_loop()
            deadline = loop.time() + timeout
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                try:
                    resp = json.loads(await asyncio.wait_for(ws.recv(), remaining))
                except asyncio.TimeoutError:
                    break
                if resp.get("id") != msg_id:
                    continue
                if resp.get("type") == "result":
                    if not resp.get("success", False):
                        raise HAWebSocketError(f"zha/devices/reconfigure -> {resp.get('error')}")
                    continue
                event = resp.get("event") or {}
                data = event.get("zha_channel_msg_data") or {}
                if event.get("type") == "zha_channel_bind":
                    binds.append(data)
                elif event.get("type") == "zha_channel_configure_reporting":
                    reporting.append(data)
                elif event.get("type") == "zha_channel_cfg_done":
                    completed = True
                    break
            return {"completed": completed, "binds": binds, "reporting": reporting}

    async def get_energy_prefs(self) -> dict:
        """Return the Energy dashboard settings (Settings -> Dashboards ->
        Energy): energy_sources (grid, solar, battery, gas, water) and the
        individual devices tracked. Until the dashboard is first set up, Home
        Assistant answers with a not_found error ("No prefs"); return empty
        settings then, so it can be read and set up from here."""
        try:
            return await self._call("energy/get_prefs")
        except HAWebSocketError as err:
            if err.code != "not_found":
                raise
            return {"energy_sources": [], "device_consumption": []}

    async def save_energy_prefs(self, **prefs: Any) -> dict:
        """Save Energy dashboard settings — the same call the HA UI's Energy
        configuration page makes. Each key passed (energy_sources,
        device_consumption, ...) replaces that whole list."""
        return await self._call("energy/save_prefs", **prefs)

    async def validate_energy(self) -> dict:
        """Home Assistant's own check of the Energy dashboard settings: the
        same warnings the Energy configuration page shows (wrong units,
        statistics missing, and so on)."""
        return await self._call("energy/validate")

    async def get_statistics(
        self, statistic_id: str, start: Any, end: Any, period: str, types: list[str]
    ) -> list[dict]:
        """One statistic's rows (oldest first; `start` in ms) between two
        datetimes, or up to now if `end` is None."""
        kwargs: dict[str, Any] = {} if end is None else {"end_time": end.isoformat()}
        result = await self._call(
            "recorder/statistics_during_period",
            start_time=start.isoformat(),
            statistic_ids=[statistic_id],
            period=period,
            types=types,
            **kwargs,
        )
        return (result or {}).get(statistic_id) or []

    async def import_statistics(self, metadata: dict, stats: list[dict]) -> None:
        """Write hourly long-term statistics (e.g. past energy use). Rows for
        hours already stored are replaced."""
        for i in range(0, len(stats), 1000):
            await self._call(
                "recorder/import_statistics", metadata=metadata, stats=stats[i : i + 1000]
            )

    async def update_backup_config(self, **changes: Any) -> Any:
        """Update the automatic-backup settings — the same call the HA UI's
        backup settings page makes."""
        return await self._call("backup/config/update", **changes)

    async def update_core_config(self, **changes: Any) -> Any:
        """Update Home Assistant's core configuration (unit system,
        location, time zone, currency, ...) — the same call the HA UI's
        Settings -> System -> General page makes. Requires an admin token."""
        return await self._call("config/core/update", **changes)

    async def update_device(self, device_id: str, **changes: Any) -> dict:
        """Update a device registry entry (e.g. name_by_user, area_id) —
        the same call the HA UI's device "Edit" dialog makes."""
        result = await self._call(
            "config/device_registry/update", device_id=device_id, **changes
        )
        return result

    async def update_entity(self, entity_id: str, **changes: Any) -> dict:
        """Update an entity registry entry (e.g. name, new_entity_id) —
        the same call the HA UI's entity settings dialog makes."""
        return await self._call(
            "config/entity_registry/update", entity_id=entity_id, **changes
        )

    async def list_dashboards(self) -> list[dict]:
        """The dashboards added under Settings -> Dashboards. The default
        "Overview" dashboard is not in this list."""
        return await self._call("lovelace/dashboards/list")

    async def get_dashboard_config(self, url_path: str | None) -> dict:
        """A dashboard's full config (views and cards). url_path None means
        the default dashboard. Raises HAWebSocketError (config_not_found)
        for a dashboard Home Assistant generates automatically."""
        return await self._call("lovelace/config", url_path=url_path, force=False)

    async def save_dashboard_config(self, url_path: str | None, config: dict) -> Any:
        """Replace a dashboard's whole config. Fails for YAML-mode dashboards,
        which Home Assistant only reads from files."""
        return await self._call("lovelace/config/save", url_path=url_path, config=config)

    async def remove_device(self, device_id: str) -> dict:
        """Remove a device from the registry by detaching it from every
        config entry it belongs to. This is how the HA UI's "Delete device"
        button works for devices that aren't tied to a live integration
        connection (e.g. a Zigbee device that's gone, or a leftover helper
        device) — for devices still actively provided by an integration, HA
        may recreate them on the next data refresh.
        """
        device = await self.get_device(device_id)
        config_entries = device.get("config_entries") or []
        if not config_entries:
            raise HAWebSocketError(
                f"Device {device_id!r} has no config_entries to detach from; "
                "cannot remove via this method"
            )
        last_result = None
        for entry_id in config_entries:
            last_result = await self._call(
                "config/device_registry/remove_config_entry",
                device_id=device_id,
                config_entry_id=entry_id,
            )
        return last_result or {"removed": True, "device_id": device_id}
