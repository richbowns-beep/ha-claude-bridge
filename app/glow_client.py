"""Small async client for the Glow (Hildebrand) API behind the Bright app.

Only what the late-readings import needs: sign in, find the meters, ask Glow
to catch up with the smart meter network, and read hourly usage and cost.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

import httpx

BASE_URL = "https://api.glowmarkt.com/api/v0-1"
# The Bright app's own public application id (not a secret).
APPLICATION_ID = "b0f1b774-a586-4f72-9edd-27ead8aa7a8d"
CHUNK = timedelta(days=28)  # Glow allows at most 31 days of hourly readings per call


class GlowError(RuntimeError):
    """A Glow problem, worded so it can be shown to Rich. Never contains the
    username, password or token."""


def glow_configured() -> bool:
    return bool(os.environ.get("GLOW_USERNAME") and os.environ.get("GLOW_PASSWORD"))


class GlowClient:
    def __init__(self, base_url: str | None = None) -> None:
        self._url = (base_url or os.environ.get("GLOW_API_URL") or BASE_URL).rstrip("/")
        self._http = httpx.AsyncClient(timeout=60, headers={"applicationId": APPLICATION_ID})

    async def __aenter__(self) -> "GlowClient":
        return self

    async def __aexit__(self, *exc) -> None:
        await self._http.aclose()

    async def _json(self, method: str, path: str, **kwargs):
        try:
            resp = await self._http.request(method, f"{self._url}{path}", **kwargs)
        except httpx.HTTPError as exc:
            raise GlowError(f"Couldn't reach Glow ({type(exc).__name__}).") from None
        if resp.status_code in (400, 401, 403) and path == "/auth":
            raise GlowError("Glow didn't accept the username or password.")
        if resp.status_code != 200:
            raise GlowError(f"Glow answered with an error (HTTP {resp.status_code}).")
        try:
            return resp.json()
        except ValueError:
            raise GlowError("Glow sent an answer that couldn't be read.") from None

    async def sign_in(self) -> None:
        body = await self._json(
            "POST",
            "/auth",
            json={"username": os.environ["GLOW_USERNAME"], "password": os.environ["GLOW_PASSWORD"]},
        )
        if not body.get("valid") or not body.get("token"):
            raise GlowError("Glow didn't accept the username or password.")
        self._http.headers["token"] = body["token"]

    async def resources(self) -> list[dict[str, str]]:
        """Every resource on the account, in Glow's order: [{"entity":
        virtual entity id, "entity_name": its name, "classifier": e.g.
        "gas.consumption.cost", "id": resource id}]. An account can hold more
        than one meter of a kind (e.g. an old entry left behind when a meter
        was re-registered), so callers must not assume one per classifier."""
        found: list[dict[str, str]] = []
        for entity in await self._json("GET", "/virtualentity"):
            body = await self._json("GET", f"/virtualentity/{entity['veId']}/resources")
            for res in body.get("resources") or []:
                found.append(
                    {
                        "entity": entity["veId"],
                        "entity_name": entity.get("name") or "",
                        "classifier": res.get("classifier", ""),
                        "id": res["resourceId"],
                    }
                )
        return found

    async def catch_up(self, resource_id: str) -> None:
        """Ask Glow to fetch the latest from the smart meter network."""
        await self._json("GET", f"/resource/{resource_id}/catchup")

    async def hourly(self, resource_id: str, start: datetime, end: datetime) -> dict[datetime, float]:
        """Hourly totals keyed by the hour's start (UTC). Hours Glow has no
        reading for are left out. Costs are converted from pence to pounds."""
        out: dict[datetime, float] = {}
        at = start.astimezone(timezone.utc)
        end = end.astimezone(timezone.utc)
        while at < end:
            to = min(at + CHUNK, end)
            body = await self._json(
                "GET",
                f"/resource/{resource_id}/readings",
                params={
                    "from": at.strftime("%Y-%m-%dT%H:%M:%S"),
                    "to": to.strftime("%Y-%m-%dT%H:%M:%S"),
                    "period": "PT1H",
                    "offset": 0,
                    "function": "sum",
                    "nulls": 1,
                },
            )
            scale = 0.01 if body.get("units") == "pence" else 1.0
            for stamp, value in body.get("data") or []:
                if value is None:
                    continue
                hour = datetime.fromtimestamp(stamp, timezone.utc).replace(minute=0, second=0, microsecond=0)
                if at <= hour < to:
                    out[hour] = float(value) * scale
            at = to
        return out
