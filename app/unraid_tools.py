"""Read-only Unraid server tools, served by the same bridge as the Home
Assistant tools.

Everything here only reads from the server. Every query asks for fields
that exist in the Unraid API since it first shipped with Unraid 7.2;
fields added later (container update flags, deduplicated warnings) are
fetched in separate, optional queries so an older server still gives a
report, with the missing section listed under "unavailable".
"""

from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone
from typing import Any

from mcp.server.fastmcp import FastMCP

from .unraid_client import UnraidClient, UnraidError

_client: UnraidClient | None = None


def get_unraid() -> UnraidClient:
    global _client
    if _client is None:
        _client = UnraidClient()
    return _client


# ---- Helpers --------------------------------------------------------------


def _int(value: Any) -> int | None:
    """BigInt fields arrive as strings or numbers; temps can be NaN."""
    if value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if f != f:  # NaN
        return None
    return int(f)


def _human(nbytes: int | None) -> str | None:
    if nbytes is None:
        return None
    size = float(nbytes)
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if abs(size) < 1000 or unit == "PB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1000
    return None


def _kb(value: Any) -> int | None:
    kb = _int(value)
    return None if kb is None else kb * 1000


def _pct(used: int | None, total: int | None) -> float | None:
    if not used or not total:
        return None if total in (None, 0) else 0.0
    return round(100 * used / total, 1)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def _container_name(c: dict) -> str:
    names = c.get("names") or []
    return (names[0] if names else c.get("id", "?")).lstrip("/")


def _uptime(boot_time: str | None) -> str | None:
    """info.os.uptime is the boot time as an ISO timestamp."""
    if not boot_time:
        return None
    if str(boot_time).replace(".", "", 1).isdigit():  # seconds since boot
        secs = int(float(boot_time))
        return f"{secs // 86400}d {secs % 86400 // 3600}h"
    try:
        booted = datetime.fromisoformat(boot_time.replace("Z", "+00:00"))
    except ValueError:
        return boot_time
    delta = datetime.now(timezone.utc) - booted
    days, rem = divmod(int(delta.total_seconds()), 86400)
    hours = rem // 3600
    return f"{days}d {hours}h (booted {booted.strftime('%Y-%m-%d %H:%M')} UTC)"


def _age_days(iso: str | None) -> int | None:
    if not iso:
        return None
    try:
        when = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - when).days


# ---- Queries --------------------------------------------------------------

_ARRAY_DISK_FIELDS = """
  id idx name device size status rotational temp numErrors
  fsSize fsFree fsUsed fsType type warning critical isSpinning comment
"""

Q_OVERVIEW = """
query {
  info { os { hostname distro release kernel uptime } system { manufacturer model } }
  vars { version }
}
"""

Q_METRICS = """
query { metrics { cpu { percentTotal } memory { total used available percentTotal swapTotal swapUsed } } }
"""

Q_ARRAY = f"""
query {{
  array {{
    state
    capacity {{ kilobytes {{ free used total }} disks {{ free used total }} }}
    parityCheckStatus {{ status progress running paused correcting errors date duration speed }}
    parities {{ {_ARRAY_DISK_FIELDS} }}
    disks {{ {_ARRAY_DISK_FIELDS} }}
    caches {{ {_ARRAY_DISK_FIELDS} }}
    boot {{ {_ARRAY_DISK_FIELDS} }}
  }}
}}
"""

Q_PHYSICAL_DISKS = """
query { disks { id device name vendor size serialNum smartStatus temperature isSpinning interfaceType } }
"""

Q_NOTIFICATION_COUNTS = """
query { notifications { overview { unread { info warning alert total } archive { total } } } }
"""

Q_NOTIFICATIONS = """
query ($filter: NotificationFilter!) {
  notifications { list(filter: $filter) { id title subject description importance timestamp formattedTimestamp } }
}
"""

Q_CONTAINERS = """
query { docker { containers { id names image state status autoStart } } }
"""

Q_CONTAINER_UPDATES = """
query { docker { containerUpdateStatuses { name updateStatus } } }
"""

Q_CONTAINER_LOGS = """
query ($id: PrefixedID!, $tail: Int) {
  docker { logs(id: $id, tail: $tail) { lines { timestamp message } } }
}
"""

Q_PARITY_HISTORY = """
query { parityHistory { date duration speed status errors correcting } }
"""

Q_SHARES = """
query { shares { name comment free used size cache include exclude allocator } }
"""

Q_VMS = """
query { vms { domains { id name state } } }
"""

Q_UPS = """
query { upsDevices { name model status battery { chargeLevel estimatedRuntime health } power { loadPercentage } } }
"""

Q_LOG_FILES = """
query { logFiles { name path size modifiedAt } }
"""

Q_LOG_FILE = """
query ($path: String!, $lines: Int) { logFile(path: $path, lines: $lines) { path content totalLines startLine } }
"""


# ---- Shaping ----------------------------------------------------------------


def _shape_array_disk(d: dict) -> dict:
    size = _kb(d.get("size"))
    fs_size = _kb(d.get("fsSize"))
    fs_used = _kb(d.get("fsUsed"))
    fs_free = _kb(d.get("fsFree"))
    if fs_used is None and fs_size is not None and fs_free is not None:
        fs_used = fs_size - fs_free
    out = {
        "name": d.get("name"),
        "slot_type": d.get("type"),
        "device": d.get("device"),
        "status": d.get("status"),
        "size": _human(size),
        "temp_c": _int(d.get("temp")),
        "spinning": d.get("isSpinning"),
        "errors": _int(d.get("numErrors")),
        "ssd": d.get("rotational") is False,
    }
    if fs_size:
        out.update(
            {
                "filesystem": d.get("fsType"),
                "used": _human(fs_used),
                "free": _human(fs_free),
                "used_pct": _pct(fs_used, fs_size),
            }
        )
    if d.get("comment"):
        out["comment"] = d["comment"]
    return out


def _array_members(array: dict) -> list[tuple[dict, dict]]:
    """(raw, shaped) for every occupied slot: parity, data, cache, boot."""
    raws: list[dict] = []
    for key in ("parities", "disks", "caches"):
        raws.extend(array.get(key) or [])
    if array.get("boot"):
        raws.append(array["boot"])
    return [(r, _shape_array_disk(r)) for r in raws if r.get("status") != "DISK_NP"]


def _shape_parity(p: dict | None) -> dict | None:
    if not p:
        return None
    out = {
        "status": p.get("status"),
        "date": p.get("date"),
        "errors": p.get("errors"),
        "duration_s": p.get("duration"),
        "speed": p.get("speed"),
        "correcting": p.get("correcting"),
    }
    if p.get("running") or p.get("paused"):
        out["progress_pct"] = p.get("progress")
        out["paused"] = p.get("paused")
    return {k: v for k, v in out.items() if v is not None}


# ---- Health checks -------------------------------------------------------------


def _issue(severity: str, area: str, item: str, detail: str) -> dict:
    return {"severity": severity, "area": area, "item": item, "detail": detail}


def _check_array(array: dict, issues: list[dict]) -> None:
    state = array.get("state")
    if state != "STARTED":
        issues.append(_issue("alert", "array", "array", f"Array state is {state}, not STARTED."))

    hdd_warn = _env_int("UNRAID_HDD_TEMP_WARN", 45)
    hdd_crit = _env_int("UNRAID_HDD_TEMP_CRIT", 55)
    ssd_warn = _env_int("UNRAID_SSD_TEMP_WARN", 60)
    ssd_crit = _env_int("UNRAID_SSD_TEMP_CRIT", 70)

    for raw, disk in _array_members(array):
        name = disk["name"] or disk["device"] or "?"
        status = disk["status"]
        if status and status != "DISK_OK":
            issues.append(
                _issue("alert", "disk", name, f"Disk status is {status} (disabled, missing or invalid).")
            )
        if disk["errors"]:
            issues.append(
                _issue("warning", "disk", name, f"{disk['errors']} read/write errors since the counters were last cleared.")
            )
        temp = disk["temp_c"]
        if temp is not None:
            warn, crit = (ssd_warn, ssd_crit) if disk["ssd"] else (hdd_warn, hdd_crit)
            if temp >= crit:
                issues.append(_issue("alert", "disk", name, f"Temperature {temp}°C (critical at {crit}°C)."))
            elif temp >= warn:
                issues.append(_issue("warning", "disk", name, f"Temperature {temp}°C (warning at {warn}°C)."))
        used_pct = disk.get("used_pct")
        if used_pct is not None:
            # Unraid's per-disk utilisation thresholds; 0 disables, unset
            # means Unraid's defaults (70% / 90%).
            warn = _int(raw.get("warning"))
            crit = _int(raw.get("critical"))
            warn = 70 if warn is None else warn
            crit = 90 if crit is None else crit
            if crit and used_pct >= crit:
                issues.append(_issue("alert", "space", name, f"{used_pct}% full, {disk['free']} free (critical at {crit}%)."))
            elif warn and used_pct >= warn:
                issues.append(_issue("warning", "space", name, f"{used_pct}% full, {disk['free']} free (warning at {warn}%)."))

    parity = array.get("parityCheckStatus") or {}
    has_parity = any(r.get("status") != "DISK_NP" for r in array.get("parities") or [])
    status = parity.get("status")
    if parity.get("running") or status == "RUNNING":
        issues.append(_issue("info", "parity", "parity check", f"Parity check running: {parity.get('progress')}% done."))
    elif status == "PAUSED" or parity.get("paused"):
        issues.append(_issue("warning", "parity", "parity check", f"Parity check is paused at {parity.get('progress')}%."))
    elif has_parity:
        if status == "NEVER_RUN":
            issues.append(_issue("warning", "parity", "parity check", "No parity check has ever been run."))
        elif status in ("FAILED", "CANCELLED"):
            issues.append(_issue("warning", "parity", "parity check", f"Last parity check {status.lower()} ({parity.get('date')})."))
        if parity.get("errors"):
            issues.append(_issue("warning", "parity", "parity check", f"Last parity check found {parity['errors']} errors ({parity.get('date')})."))
        age = _age_days(parity.get("date"))
        max_age = _env_int("UNRAID_PARITY_MAX_AGE_DAYS", 45)
        if age is not None and age > max_age:
            issues.append(_issue("warning", "parity", "parity check", f"Last parity check was {age} days ago."))


def _check_physical_disks(disks: list[dict], issues: list[dict]) -> None:
    for d in disks:
        smart = d.get("smartStatus")
        if smart and smart != "OK" and d.get("isSpinning") is not False:
            # The API only reports OK or UNKNOWN; UNKNOWN covers both a
            # failed check and drives that don't report SMART (USB, some
            # NVMe), so it's flagged for a look rather than as a warning.
            issues.append(
                _issue("info", "smart", d.get("name") or d.get("device") or "?",
                       f"SMART status is {smart}; check its SMART report in the web UI "
                       f"({d.get('vendor', '')} {d.get('serialNum', '')}).".replace("  ", " "))
            )


def _check_containers(containers: list[dict], issues: list[dict]) -> None:
    for c in containers:
        if c.get("autoStart") and c.get("state") != "RUNNING":
            issues.append(
                _issue("warning", "docker", _container_name(c),
                       f"Set to autostart but is {str(c.get('state')).lower()} ({c.get('status')}).")
            )


def _check_memory(metrics: dict, issues: list[dict]) -> None:
    mem = (metrics or {}).get("memory") or {}
    pct = mem.get("percentTotal")
    if pct is not None and pct >= _env_int("UNRAID_MEMORY_WARN_PCT", 90):
        issues.append(_issue("warning", "memory", "RAM", f"Memory is {pct:.0f}% used."))
    swap_total = _int(mem.get("swapTotal"))
    swap_used = _int(mem.get("swapUsed"))
    if swap_total and swap_used and swap_used / swap_total > 0.5:
        issues.append(_issue("info", "memory", "swap", f"Swap is {100 * swap_used / swap_total:.0f}% used."))


def _check_ups(devices: list[dict], issues: list[dict]) -> None:
    for u in devices:
        status = u.get("status") or ""
        if status and "online" not in status.lower():
            issues.append(_issue("alert", "ups", u.get("name", "UPS"), f"UPS status is {status}."))
        health = (u.get("battery") or {}).get("health")
        if health and health.lower() == "replace":
            issues.append(_issue("warning", "ups", u.get("name", "UPS"), "UPS battery needs replacing."))


# ---- Tools ------------------------------------------------------------------


def register(mcp: FastMCP) -> None:  # noqa: C901 - one place for all the tools
    @mcp.tool()
    async def unraid_check_health() -> dict:
        """Check the Unraid server for anything that needs attention and
        return a list of issues, worst first: array not started, disabled
        or missing disks, disk errors, hot disks, full disks, SMART
        problems, overdue/failed parity checks, autostart containers that
        aren't running, unread Unraid warnings/alerts, high memory use, and
        UPS problems. Also lists containers with updates waiting. Use this
        for "is the server OK?" and for routine maintenance checks.
        Read-only."""
        c = get_unraid()
        (
            (array, array_err),
            (phys, phys_err),
            (cont, cont_err),
            (upd, upd_err),
            (metrics, metrics_err),
            (ups, ups_err),
            (alerts, alerts_err),
            (warns, warns_err),
        ) = await asyncio.gather(
            c.try_query(Q_ARRAY),
            c.try_query(Q_PHYSICAL_DISKS),
            c.try_query(Q_CONTAINERS),
            c.try_query(Q_CONTAINER_UPDATES),
            c.try_query(Q_METRICS),
            c.try_query(Q_UPS),
            c.try_query(Q_NOTIFICATIONS, {"filter": {"type": "UNREAD", "importance": "ALERT", "offset": 0, "limit": 20}}),
            c.try_query(Q_NOTIFICATIONS, {"filter": {"type": "UNREAD", "importance": "WARNING", "offset": 0, "limit": 20}}),
        )

        issues: list[dict] = []
        unavailable: dict[str, str] = {}
        checked: list[str] = []

        if array:
            _check_array(array.get("array") or {}, issues)
            checked += ["array", "disks", "parity"]
        else:
            unavailable["array"] = array_err
        if phys:
            _check_physical_disks(phys.get("disks") or [], issues)
            checked.append("smart")
        else:
            unavailable["smart"] = phys_err
        containers = ((cont or {}).get("docker") or {}).get("containers") or []
        if cont:
            _check_containers(containers, issues)
            checked.append("docker")
        else:
            unavailable["docker"] = cont_err
        if metrics:
            _check_memory(metrics.get("metrics") or {}, issues)
            checked.append("memory")
        else:
            unavailable["memory"] = metrics_err
        if ups:
            _check_ups(ups.get("upsDevices") or [], issues)
            if ups.get("upsDevices"):
                checked.append("ups")
        # No UPS / no UPS daemon is normal; don't report it as unavailable.

        for sev, data, err in (("alert", alerts, alerts_err), ("warning", warns, warns_err)):
            if data is None:
                unavailable[f"{sev} notifications"] = err
                continue
            for n in (data.get("notifications") or {}).get("list") or []:
                issues.append(
                    _issue(sev, "notification", n.get("subject") or n.get("title") or "",
                           f"{n.get('description', '').strip()} ({n.get('formattedTimestamp') or n.get('timestamp')})")
                )
        if alerts is not None or warns is not None:
            checked.append("notifications")

        updates: list[str] | None = None
        if upd:
            updates = sorted(
                s["name"].lstrip("/")
                for s in (upd.get("docker") or {}).get("containerUpdateStatuses") or []
                if s.get("updateStatus") == "UPDATE_AVAILABLE"
            )
        else:
            unavailable["container updates"] = upd_err

        order = {"alert": 0, "warning": 1, "info": 2}
        issues.sort(key=lambda i: order.get(i["severity"], 3))
        counts = {s: sum(1 for i in issues if i["severity"] == s) for s in order}
        if counts["alert"] or counts["warning"]:
            summary = f"{counts['alert']} alert(s), {counts['warning']} warning(s) need attention."
        else:
            summary = "No problems found."
        result: dict[str, Any] = {"summary": summary, "issues": issues, "checked": checked}
        if updates is not None:
            result["container_updates_available"] = updates
        if unavailable:
            result["unavailable"] = unavailable
        return result

    @mcp.tool()
    async def unraid_status() -> dict:
        """Overview of the Unraid server: version, uptime, CPU and memory
        use, array state and capacity, the current/last parity check,
        unread notification counts, running containers and VMs, and UPS
        status. Read-only. For a list of problems use unraid_check_health."""
        c = get_unraid()
        results = await asyncio.gather(
            c.try_query(Q_OVERVIEW),
            c.try_query(Q_METRICS),
            c.try_query(Q_ARRAY),
            c.try_query(Q_NOTIFICATION_COUNTS),
            c.try_query(Q_CONTAINERS),
            c.try_query(Q_VMS),
            c.try_query(Q_UPS),
        )
        (ov, ov_err), (met, met_err), (arr, arr_err), (notes, notes_err), (cont, cont_err), (vms, vms_err), (ups, _) = results
        if all(r[0] is None for r in results[:3]):
            # Nothing core worked: surface the (shared) reason rather than an empty report.
            raise RuntimeError(ov_err or arr_err or met_err)

        out: dict[str, Any] = {}
        unavailable: dict[str, str] = {}
        if ov:
            info = ov.get("info") or {}
            os_ = info.get("os") or {}
            system = info.get("system") or {}
            out["server"] = {
                "hostname": os_.get("hostname"),
                "unraid_version": (ov.get("vars") or {}).get("version") or os_.get("release"),
                "kernel": os_.get("kernel"),
                "uptime": _uptime(os_.get("uptime")),
                "hardware": " ".join(x for x in (system.get("manufacturer"), system.get("model")) if x) or None,
            }
        else:
            unavailable["server"] = ov_err
        if met:
            m = met.get("metrics") or {}
            mem = m.get("memory") or {}
            out["load"] = {
                "cpu_pct": round((m.get("cpu") or {}).get("percentTotal") or 0, 1),
                "memory_pct": round(mem.get("percentTotal") or 0, 1),
                "memory_used": _human(_int(mem.get("used"))),
                "memory_total": _human(_int(mem.get("total"))),
                "swap_used": _human(_int(mem.get("swapUsed"))) if _int(mem.get("swapTotal")) else None,
            }
        else:
            unavailable["load"] = met_err
        if arr:
            a = arr.get("array") or {}
            kb = (a.get("capacity") or {}).get("kilobytes") or {}
            total, used, free = _kb(kb.get("total")), _kb(kb.get("used")), _kb(kb.get("free"))
            members = [d for _, d in _array_members(a)]
            out["array"] = {
                "state": a.get("state"),
                "capacity": _human(total),
                "used": _human(used),
                "free": _human(free),
                "used_pct": _pct(used, total),
                "disks": {
                    t: sum(1 for d in members if d["slot_type"] == t)
                    for t in ("PARITY", "DATA", "CACHE")
                },
                "disks_not_ok": [d["name"] for d in members if d["status"] != "DISK_OK"],
                "parity_check": _shape_parity(a.get("parityCheckStatus")),
            }
        else:
            unavailable["array"] = arr_err
        if notes:
            ovw = (notes.get("notifications") or {}).get("overview") or {}
            out["unread_notifications"] = ovw.get("unread")
        else:
            unavailable["notifications"] = notes_err
        if cont:
            cs = (cont.get("docker") or {}).get("containers") or []
            out["docker"] = {
                "running": sum(1 for x in cs if x.get("state") == "RUNNING"),
                "stopped": sorted(_container_name(x) for x in cs if x.get("state") != "RUNNING"),
                "total": len(cs),
            }
        else:
            unavailable["docker"] = cont_err
        if vms:
            doms = (vms.get("vms") or {}).get("domains") or []
            out["vms"] = [{"name": d.get("name"), "state": d.get("state")} for d in doms]
        # An error here usually just means the VM manager is turned off.
        if ups and ups.get("upsDevices"):
            out["ups"] = ups["upsDevices"]
        if unavailable:
            out["unavailable"] = unavailable
        return out

    @mcp.tool()
    async def unraid_list_disks() -> dict:
        """List every disk: the array's parity, data and cache slots and the
        boot device (status, size, temperature, spun up/down, error count,
        filesystem use), plus every physical disk's SMART status, model and
        serial number. Read-only."""
        c = get_unraid()
        (arr, arr_err), (phys, phys_err) = await asyncio.gather(
            c.try_query(Q_ARRAY), c.try_query(Q_PHYSICAL_DISKS)
        )
        if arr is None and phys is None:
            raise RuntimeError(arr_err)
        out: dict[str, Any] = {}
        if arr:
            a = arr.get("array") or {}
            out["array_state"] = a.get("state")
            out["array_disks"] = [d for _, d in _array_members(a)]
        else:
            out["array_disks_unavailable"] = arr_err
        if phys:
            out["physical_disks"] = [
                {
                    "device": d.get("device"),
                    "model": " ".join(x for x in (d.get("vendor"), d.get("name")) if x),
                    "serial": d.get("serialNum"),
                    "interface": d.get("interfaceType"),
                    "size": _human(_int(d.get("size"))),
                    "smart": d.get("smartStatus"),
                    "temp_c": _int(d.get("temperature")),
                    "spinning": d.get("isSpinning"),
                }
                for d in phys.get("disks") or []
            ]
        else:
            out["physical_disks_unavailable"] = phys_err
        return out

    @mcp.tool()
    async def unraid_list_containers(search: str | None = None) -> list[dict]:
        """List Docker containers on the Unraid server with their state,
        status text (e.g. "Up 3 days"), image, autostart setting and whether
        an update is available. Read-only.

        Args:
            search: case-insensitive substring match on container name or image.
        """
        c = get_unraid()
        (cont, cont_err), (upd, _) = await asyncio.gather(
            c.try_query(Q_CONTAINERS), c.try_query(Q_CONTAINER_UPDATES)
        )
        if cont is None:
            raise RuntimeError(cont_err)
        update_status = {
            s["name"].lstrip("/"): s.get("updateStatus")
            for s in ((upd or {}).get("docker") or {}).get("containerUpdateStatuses") or []
        }
        out = []
        for x in (cont.get("docker") or {}).get("containers") or []:
            name = _container_name(x)
            if search and search.lower() not in name.lower() and search.lower() not in (x.get("image") or "").lower():
                continue
            entry = {
                "name": name,
                "state": x.get("state"),
                "status": x.get("status"),
                "image": x.get("image"),
                "autostart": x.get("autoStart"),
            }
            if update_status:
                entry["update"] = update_status.get(name, "UNKNOWN")
            out.append(entry)
        out.sort(key=lambda e: e["name"].lower())
        return out

    @mcp.tool()
    async def unraid_container_logs(container: str, lines: int = 100) -> dict:
        """Show the last lines of a Docker container's log on the Unraid
        server, e.g. to find out why it stopped or keeps restarting.
        Read-only.

        Args:
            container: container name as unraid_list_containers shows it
                (case-insensitive).
            lines: how many lines from the end, 1-1000.
        """
        lines = max(1, min(int(lines), 1000))
        c = get_unraid()
        data = await c.query(Q_CONTAINERS)
        containers = (data.get("docker") or {}).get("containers") or []
        wanted = container.lower().lstrip("/")
        match = [x for x in containers if _container_name(x).lower() == wanted]
        if not match:
            match = [x for x in containers if wanted in _container_name(x).lower()]
        if len(match) != 1:
            names = sorted(_container_name(x) for x in (match or containers))
            raise ValueError(
                f"{'Several' if match else 'No'} containers match {container!r}: {', '.join(names)}"
            )
        target = match[0]
        try:
            logs = await c.query(Q_CONTAINER_LOGS, {"id": target["id"], "tail": lines})
        except UnraidError as exc:
            if "Cannot query field" in str(exc):
                raise UnraidError(
                    "This Unraid API version can't read container logs yet "
                    "(added in API 4.32). Updating Unraid OS, or the Unraid "
                    "Connect plugin on older Unraid versions, adds it."
                ) from None
            raise
        log_lines = ((logs.get("docker") or {}).get("logs") or {}).get("lines") or []
        return {
            "container": _container_name(target),
            "state": target.get("state"),
            "status": target.get("status"),
            "log": "\n".join(
                f"{ln.get('timestamp', '')} {ln.get('message', '')}".rstrip() for ln in log_lines
            ),
        }

    @mcp.tool()
    async def unraid_list_notifications(
        importance: str | None = None, archived: bool = False, limit: int = 20
    ) -> list[dict]:
        """List Unraid's own notifications (the bell in the web UI): disk
        warnings, parity results, plugin/OS updates, array events.
        Read-only: nothing is marked read or archived.

        Args:
            importance: "alert", "warning" or "info"; omit for all.
            archived: list archived notifications instead of unread ones.
            limit: maximum to return, 1-100.
        """
        variables: dict[str, Any] = {
            "filter": {
                "type": "ARCHIVE" if archived else "UNREAD",
                "offset": 0,
                "limit": max(1, min(int(limit), 100)),
            }
        }
        if importance:
            imp = importance.upper()
            if imp not in ("ALERT", "WARNING", "INFO"):
                raise ValueError("importance must be 'alert', 'warning' or 'info'.")
            variables["filter"]["importance"] = imp
        data = await get_unraid().query(Q_NOTIFICATIONS, variables)
        return [
            {
                "importance": n.get("importance"),
                "subject": n.get("subject"),
                "title": n.get("title"),
                "description": n.get("description"),
                "when": n.get("formattedTimestamp") or n.get("timestamp"),
            }
            for n in (data.get("notifications") or {}).get("list") or []
        ]

    @mcp.tool()
    async def unraid_parity_history(limit: int = 10) -> list[dict]:
        """List past parity checks, newest first: date, duration, speed,
        result and errors found. Read-only."""
        data = await get_unraid().query(Q_PARITY_HISTORY)
        hist = data.get("parityHistory") or []
        hist.sort(key=lambda p: p.get("date") or "", reverse=True)
        return [_shape_parity(p) for p in hist[: max(1, int(limit))]]

    @mcp.tool()
    async def unraid_list_shares() -> list[dict]:
        """List user shares with their space use, comment, cache setting and
        which disks they're allowed on. Read-only."""
        data = await get_unraid().query(Q_SHARES)
        out = []
        for s in data.get("shares") or []:
            used, free = _kb(s.get("used")), _kb(s.get("free"))
            out.append(
                {
                    "name": s.get("name"),
                    "comment": s.get("comment") or None,
                    "used": _human(used),
                    "free": _human(free),
                    "cache": s.get("cache"),
                    "include_disks": s.get("include") or None,
                    "exclude_disks": s.get("exclude") or None,
                    "allocator": s.get("allocator"),
                }
            )
        return out

    @mcp.tool()
    async def unraid_list_vms() -> list[dict]:
        """List virtual machines on the Unraid server and their state.
        Read-only."""
        data = await get_unraid().query(Q_VMS)
        return [
            {"name": d.get("name"), "state": d.get("state")}
            for d in (data.get("vms") or {}).get("domains") or []
        ]

    @mcp.tool()
    async def unraid_list_logs() -> list[dict]:
        """List the server's log files (syslog and others under /var/log)
        that unraid_read_log can read. Read-only."""
        data = await get_unraid().query(Q_LOG_FILES)
        files = data.get("logFiles") or []
        files.sort(key=lambda f: f.get("modifiedAt") or "", reverse=True)
        return [
            {"path": f.get("path"), "size": _human(_int(f.get("size"))), "modified": f.get("modifiedAt")}
            for f in files
        ]

    @mcp.tool()
    async def unraid_read_log(
        path: str = "/var/log/syslog", lines: int = 200, search: str | None = None
    ) -> dict:
        """Read the end of a log file on the Unraid server, by default the
        system log. Use it to investigate errors, disk problems, crashes or
        unexpected reboots. Read-only.

        Args:
            path: a path from unraid_list_logs, e.g. "/var/log/syslog".
            lines: how many lines from the end, 1-2000.
            search: only return lines containing this text (case-insensitive),
                searched within those last lines.
        """
        lines = max(1, min(int(lines), 2000))
        data = await get_unraid().query(Q_LOG_FILE, {"path": path, "lines": lines})
        log = data.get("logFile") or {}
        content = log.get("content") or ""
        if search:
            needle = search.lower()
            content = "\n".join(ln for ln in content.splitlines() if needle in ln.lower())
        return {"path": log.get("path", path), "total_lines": log.get("totalLines"), "content": content}
