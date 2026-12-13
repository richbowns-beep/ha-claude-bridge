"""Unraid actions that change the server: restarting and updating Docker
containers, and starting/pausing/resuming/cancelling parity checks.

These need more than the read-only Viewer role: Docker -> Update
(DOCKER: UPDATE_ANY) for containers, Array -> Update (ARRAY: UPDATE_ANY)
for parity checks.

An update pulls a new image and recreates the container using Unraid's own
updater (the Docker tab's "Update" button), which can take minutes: longer
than a chat tool call or the Cloudflare tunnel will wait. So each action
runs as a background job inside the bridge; the tool waits a short while
and returns the result if it's done, otherwise a job id to check with
unraid_container_jobs.
"""

from __future__ import annotations

import asyncio
import itertools
import os
from datetime import datetime, timezone
from typing import Any

from mcp.server.fastmcp import FastMCP

from .unraid_client import UnraidError
from .unraid_tools import (
    Q_CONTAINER_UPDATES,
    Q_CONTAINERS,
    _container_name,
    _shape_parity,
    get_unraid,
)

_FIELDS = "id names state status"
M_RESTART = f"mutation ($id: PrefixedID!) {{ docker {{ restart(id: $id) {{ {_FIELDS} }} }} }}"
M_START = f"mutation ($id: PrefixedID!) {{ docker {{ start(id: $id) {{ {_FIELDS} }} }} }}"
M_STOP = f"mutation ($id: PrefixedID!) {{ docker {{ stop(id: $id) {{ {_FIELDS} }} }} }}"
M_UPDATE = f"mutation ($id: PrefixedID!) {{ docker {{ updateContainer(id: $id) {{ {_FIELDS} }} }} }}"

Q_PARITY_STATUS = """
query { array { state parityCheckStatus { status progress running paused correcting errors date duration speed } } }
"""
M_PARITY = {
    "start": "mutation ($correct: Boolean!) { parityCheck { start(correct: $correct) } }",
    "pause": "mutation { parityCheck { pause } }",
    "resume": "mutation { parityCheck { resume } }",
    "cancel": "mutation { parityCheck { cancel } }",
}

RESTART_TIMEOUT = 120.0
UPDATE_TIMEOUT = 900.0
# How long a tool call waits for its job before handing back a job id.
# Comfortably under Cloudflare's 100 s limit on a tunnelled request.
INLINE_WAIT = 45.0

_job_ids = itertools.count(1)
_jobs: dict[int, dict] = {}
_tasks: dict[int, asyncio.Task] = {}
_MAX_JOBS = 20


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _protected_names() -> set[str]:
    raw = os.environ.get("UNRAID_PROTECTED_CONTAINERS", "ha-claude-bridge,cloudflared")
    return {n.strip().lower() for n in raw.split(",") if n.strip()}


def _is_self(container: dict) -> bool:
    """The bridge's own container: Docker sets HOSTNAME to the short id."""
    hostname = os.environ.get("HOSTNAME", "")
    docker_id = str(container.get("id", "")).split(":")[-1]
    return len(hostname) >= 12 and docker_id.startswith(hostname)


def _friendly(exc: Exception) -> str:
    msg = str(exc)
    if "forbidden" in msg.lower() or "permission" in msg.lower():
        return (
            "The Unraid API key isn't allowed to change containers. In the "
            "Unraid web UI go to Settings -> Management Access -> API Keys, "
            "edit the bridge's key and add the permission Docker -> Update "
            f"(keep the Viewer role). Detail: {msg}"
        )
    if "Cannot query field" in msg and "updateContainer" in msg:
        return (
            "This Unraid API version can't update containers yet (added in "
            "API 4.32); updating Unraid OS adds it. Until then use the Docker "
            "tab's Update button."
        )
    return msg


def _friendly_parity(exc: Exception) -> str:
    msg = str(exc)
    if "forbidden" in msg.lower() or "permission" in msg.lower():
        return (
            "The Unraid API key isn't allowed to control parity checks. In the "
            "Unraid web UI go to Settings -> Management Access -> API Keys, "
            "edit the bridge's key and add the permission Array -> Update "
            f"(keep the Viewer role). Detail: {msg}"
        )
    if "Cannot query field" in msg and "parityCheck" in msg:
        return (
            "This Unraid API version can't control parity checks; updating "
            "Unraid OS (or the Unraid Connect plugin) adds it. Until then use "
            f"Main -> Array Operation -> Check. Detail: {msg}"
        )
    return msg


async def _parity_status() -> tuple[str | None, dict]:
    data = await get_unraid().query(Q_PARITY_STATUS)
    array = data.get("array") or {}
    return array.get("state"), array.get("parityCheckStatus") or {}


def _parity_state(p: dict) -> str:
    """running / paused / idle, from parityCheckStatus."""
    if p.get("paused") or p.get("status") == "PAUSED":
        return "paused"
    if p.get("running") or p.get("status") == "RUNNING":
        return "running"
    return "idle"


async def _resolve(names: list[str]) -> tuple[list[dict], list[str]]:
    """Match names to containers; returns (containers, problems)."""
    data = await get_unraid().query(Q_CONTAINERS)
    containers = (data.get("docker") or {}).get("containers") or []
    by_name = {_container_name(c).lower(): c for c in containers}
    found: list[dict] = []
    problems: list[str] = []
    protected = _protected_names()
    for raw in names:
        wanted = raw.strip().lstrip("/").lower()
        c = by_name.get(wanted)
        if c is None:
            partial = [x for n, x in by_name.items() if wanted in n]
            if len(partial) == 1:
                c = partial[0]
            else:
                options = sorted(_container_name(x) for x in (partial or containers))
                problems.append(
                    f"{'Several' if partial else 'No'} containers match {raw!r}: {', '.join(options)}"
                )
                continue
        name = _container_name(c)
        if name.lower() in protected or _is_self(c):
            problems.append(
                f"{name} is protected: it's the bridge or its tunnel, so doing this "
                "from a chat would cut that chat off (and the bridge's image is "
                "built locally, so it is updated with update.sh instead). Use the "
                "Unraid Docker tab for it."
            )
            continue
        if c not in found:
            found.append(c)
    return found, problems


async def _restart_one(c: dict) -> dict:
    client = get_unraid()
    name = _container_name(c)
    try:
        data = await client.query(M_RESTART, {"id": c["id"]}, timeout=RESTART_TIMEOUT)
        after = (data.get("docker") or {}).get("restart") or {}
    except UnraidError as exc:
        if 'Cannot query field "restart"' not in str(exc) and "Cannot query field 'restart'" not in str(exc):
            raise
        # Older API without restart: stop (if running), then start.
        if c.get("state") == "RUNNING":
            await client.query(M_STOP, {"id": c["id"]}, timeout=RESTART_TIMEOUT)
        data = await client.query(M_START, {"id": c["id"]}, timeout=RESTART_TIMEOUT)
        after = (data.get("docker") or {}).get("start") or {}
    return {"container": name, "ok": after.get("state") == "RUNNING",
            "state": after.get("state"), "status": after.get("status")}


def _gave_up_waiting(exc: Exception) -> bool:
    """Unraid's web server (nginx) stops waiting for the API after about a
    minute and answers 504, but the update carries on behind it. Big images
    hit this routinely."""
    msg = str(exc)
    return "-> 504" in msg or "-> 502" in msg or "didn't answer within" in msg


async def _wait_for_update(name: str, wait: float = 900.0) -> dict | None:
    """After a 504: wait for Unraid to report the container running on the
    newest image. Returns the result, or None if it never does."""
    client = get_unraid()
    deadline = asyncio.get_running_loop().time() + wait
    while asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(15)
        try:
            ups = (await client.query(Q_CONTAINER_UPDATES)).get("docker") or {}
            cons = ((await client.query(Q_CONTAINERS)).get("docker") or {}).get("containers") or []
        except UnraidError:
            continue  # Unraid busy; try again
        status = {s["name"].lstrip("/").lower(): s.get("updateStatus")
                  for s in ups.get("containerUpdateStatuses") or []}
        now = next((x for x in cons if _container_name(x).lower() == name.lower()), None)
        if now and now.get("state") == "RUNNING" and status.get(name.lower()) == "UP_TO_DATE":
            return {"container": name, "ok": True, "state": now.get("state"),
                    "status": now.get("status"),
                    "note": "Unraid's web server timed out, but the update finished."}
    return None


async def _update_one(c: dict) -> dict:
    name = _container_name(c)
    try:
        data = await get_unraid().query(M_UPDATE, {"id": c["id"]}, timeout=UPDATE_TIMEOUT)
    except UnraidError as exc:
        if not _gave_up_waiting(exc):
            raise
        result = await _wait_for_update(name)
        if result is None:
            raise UnraidError(
                "Unraid's web server timed out and the container still isn't "
                "running on the new image after 15 minutes; check the Docker tab."
            ) from None
        return result
    after = (data.get("docker") or {}).get("updateContainer") or {}
    return {"container": name, "ok": after.get("state") == "RUNNING",
            "state": after.get("state"), "status": after.get("status")}


async def _run_job(job: dict, containers: list[dict], action) -> None:
    for c in containers:
        name = _container_name(c)
        job["current"] = name
        try:
            result = await action(c)
        except Exception as exc:  # noqa: BLE001 - reported back to the user
            result = {"container": name, "ok": False, "error": _friendly(exc)}
        job["results"].append(result)
    job["current"] = None
    job["finished_at"] = _now()
    job["state"] = "done" if all(r["ok"] for r in job["results"]) else "done with problems"


def _new_job(action_name: str, containers: list[dict], problems: list[str]) -> dict:
    """Record a job so unraid_container_jobs can report on it."""
    job_id = next(_job_ids)
    job = {
        "job_id": job_id,
        "action": action_name,
        "containers": [_container_name(c) for c in containers],
        "started_at": _now(),
        "finished_at": None,
        "state": "running",
        "current": None,
        "results": [],
    }
    if problems:
        job["skipped"] = problems
    _jobs[job_id] = job
    for old in sorted(_jobs)[:-_MAX_JOBS]:
        _jobs.pop(old, None)
    return job


async def _start_job(action_name: str, containers: list[dict], action, problems: list[str]) -> dict:
    job = _new_job(action_name, containers, problems)
    job_id = job["job_id"]
    task = asyncio.create_task(_run_job(job, containers, action))
    _tasks[job_id] = task
    task.add_done_callback(lambda _t, j=job_id: _tasks.pop(j, None))
    # shield: if the tool call is cancelled, the job keeps running.
    done, _ = await asyncio.wait({asyncio.shield(task)}, timeout=INLINE_WAIT)
    out = dict(job)
    if not done:
        out["note"] = (
            f"Still {action_name.rstrip('e')}ing{' ' + job['current'] if job['current'] else ''}. "
            f"Check back with unraid_container_jobs(job_id={job_id}) in a minute or two."
        )
    return out


def register(mcp: FastMCP) -> None:
    @mcp.tool()
    async def unraid_restart_container(containers: list[str]) -> dict:
        """Restart one or more Docker containers on the Unraid server (a
        stopped container is started). The app in it goes offline for a
        few seconds to a minute. Always name the containers to Rich and get
        an explicit yes first. The bridge itself and its cloudflared tunnel
        are refused.

        Args:
            containers: names as unraid_list_containers shows them, e.g.
                ["plex"] (case-insensitive).
        """
        found, problems = await _resolve(containers)
        if not found:
            return {"restarted": [], "skipped": problems}
        return await _start_job("restart", found, _restart_one, problems)

    @mcp.tool()
    async def unraid_update_containers(
        containers: list[str] | None = None, all_with_updates: bool = False
    ) -> dict:
        """Update Docker containers to their newest image, using Unraid's own
        updater (the Docker tab's "Update" button): it pulls the image and
        recreates the container from its template, keeping its settings.
        Each container is offline for a minute or more. Always list the
        containers to Rich and get an explicit yes first; check
        unraid_list_containers for which have updates. For Home Assistant,
        suggest a backup first (backup.create_automatic via call_service).
        The bridge itself and its cloudflared tunnel are refused.

        Runs in the background: if it isn't finished within ~45 s the
        result says so, with a job id for unraid_container_jobs.

        Args:
            containers: names as unraid_list_containers shows them.
            all_with_updates: instead of naming them, update every container
                Unraid says has an update available.
        """
        names = list(containers or [])
        if all_with_updates:
            data = await get_unraid().query(Q_CONTAINER_UPDATES)
            names += [
                s["name"].lstrip("/")
                for s in (data.get("docker") or {}).get("containerUpdateStatuses") or []
                if s.get("updateStatus") == "UPDATE_AVAILABLE"
            ]
        if not names:
            return {"updated": [], "note": "Nothing to update: no containers named, "
                    "and none have an update available." if all_with_updates
                    else "Name the containers, or pass all_with_updates=true."}
        found, problems = await _resolve(names)
        if not found:
            return {"updated": [], "skipped": problems}
        return await _start_job("update", found, _update_one, problems)

    @mcp.tool()
    async def unraid_parity_check(action: str, correct: bool = False) -> dict:
        """Start, pause, resume or cancel a parity check on the Unraid
        array: the same as Main -> Array Operation in the web UI. A check
        reads every disk for several hours (often 12+ on big arrays) and
        slows the server down meanwhile, so suggest starting it in the
        evening or overnight. Always tell Rich what you're about to do and
        get an explicit yes first.

        Args:
            action: "start", "pause", "resume" or "cancel".
            correct: only for "start". False (the default, and what to use
                for routine checks) only reports parity errors. True also
                rewrites parity to fix them: use it only if Rich asks, e.g.
                after an unclean shutdown has been looked into.
        """
        action = action.strip().lower()
        if action not in M_PARITY:
            raise ValueError('action must be "start", "pause", "resume" or "cancel".')
        try:
            array_state, before = await _parity_status()
        except UnraidError as exc:
            raise UnraidError(_friendly_parity(exc)) from None
        state = _parity_state(before)
        refuse = None
        if action == "start" and array_state and array_state != "STARTED":
            refuse = f"The array isn't started (it's {array_state}), so a parity check can't run."
        elif action == "start" and state != "idle":
            refuse = f"A parity check is already {state} ({before.get('progress')}% done)."
        elif action == "pause" and state != "running":
            refuse = "No parity check is running, so there's nothing to pause."
        elif action == "resume" and state != "paused":
            refuse = "No parity check is paused, so there's nothing to resume."
        elif action == "cancel" and state == "idle":
            refuse = "No parity check is running or paused, so there's nothing to cancel."
        if refuse:
            return {"done": False, "reason": refuse, "parity_check": _shape_parity(before)}

        variables = {"correct": bool(correct)} if action == "start" else None
        try:
            await get_unraid().query(M_PARITY[action], variables, timeout=60.0)
        except UnraidError as exc:
            raise UnraidError(_friendly_parity(exc)) from None

        # Unraid takes a moment to report the new state.
        expected = {"start": "running", "pause": "paused", "resume": "running", "cancel": "idle"}[action]
        after = before
        for _ in range(10):
            await asyncio.sleep(1.5)
            _, after = await _parity_status()
            if _parity_state(after) == expected:
                break
        result = {
            "done": True,
            "action": action,
            "parity_check": _shape_parity(after),
        }
        if action == "start":
            result["correcting"] = bool(correct)
        if _parity_state(after) != expected:
            result["note"] = (
                f"Unraid accepted the request but still reports the check as "
                f"{_parity_state(after)}; check again with unraid_status in a minute."
            )
        return result

    @mcp.tool()
    async def unraid_container_jobs(job_id: int | None = None) -> Any:
        """Report on container restarts/updates started by
        unraid_restart_container, unraid_update_containers or the nightly
        automatic update: which are
        still running, and each container's result. Omit job_id for the
        recent jobs, newest first. Jobs are forgotten when the bridge
        restarts."""
        if job_id is not None:
            job = _jobs.get(job_id)
            if job is None:
                raise ValueError(f"No job {job_id} (jobs are forgotten when the bridge restarts).")
            return job
        return [_jobs[j] for j in sorted(_jobs, reverse=True)]
