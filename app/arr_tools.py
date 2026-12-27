"""Sonarr and Radarr: add series and films from a watchlist.

Both apps share the same v3 HTTP API, authenticated with an API key in the
`X-Api-Key` header (Settings -> General -> Security). Series go to Sonarr,
films to Radarr. Either app can be left unconfigured.

Titles are matched with the apps' own lookup, and only a clear match on
title and year is ever added; anything else comes back as "not_sure" with
the candidates. Nothing starts downloading unless start_search is passed.
"""

from __future__ import annotations

import asyncio
import difflib
import os
import re
import unicodedata
from collections import Counter
from typing import Any

import httpx
from mcp.server.fastmcp import FastMCP

MAX_ITEMS = 25  # keeps a call well under Cloudflare's 100 s limit
_CONCURRENT = 4

APPS = {
    "sonarr": {"name": "Sonarr", "resource": "series", "id": "tvdbId", "prefix": "tvdb"},
    "radarr": {"name": "Radarr", "resource": "movie", "id": "tmdbId", "prefix": "tmdb"},
}


class ArrError(RuntimeError):
    """Raised when Sonarr or Radarr is unreachable or refuses a request."""


def _env(name: str) -> str:
    # Docker's --env-file keeps stray spaces and quotes as part of the value.
    return (os.environ.get(name) or "").strip().strip("'\"")


class ArrClient:
    def __init__(self, app: str, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.app = app
        self.info = APPS[app]
        self.name = self.info["name"]
        up = app.upper()
        url, key = _env(f"{up}_URL").rstrip("/"), _env(f"{up}_API_KEY")
        if not url or not key:
            raise ArrError(
                f"{self.name} isn't set up on the bridge yet: add {up}_URL and "
                f"{up}_API_KEY to its .env file and recreate the container "
                "(see the Sonarr and Radarr section of README.md)."
            )
        self._http = httpx.AsyncClient(
            base_url=f"{url}/api/v3",
            headers={"X-Api-Key": key},
            timeout=25.0,
            transport=transport,
        )

    async def request(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            resp = await self._http.request(method, path, **kwargs)
        except httpx.TimeoutException:
            raise ArrError(f"{self.name} didn't answer in time.") from None
        except httpx.HTTPError as exc:
            raise ArrError(
                f"Couldn't reach {self.name}; check {self.app.upper()}_URL ({type(exc).__name__})."
            ) from None
        if resp.status_code in (401, 403):
            raise ArrError(f"{self.name} refused the API key; check {self.app.upper()}_API_KEY.")
        if resp.status_code >= 300:
            raise ArrError(f"{self.name}: {_error_text(resp)}")
        try:
            return resp.json()
        except ValueError:
            raise ArrError(
                f"{self.name} didn't return its API; check {self.app.upper()}_URL "
                "(include the URL base if it has one)."
            ) from None

    async def defaults(self) -> dict:
        """Where new titles go and at what quality: the .env setting if there
        is one, otherwise whatever most of the existing library uses."""
        up = self.app.upper()
        roots, profiles, library = await asyncio.gather(
            self.request("GET", "/rootfolder"),
            self.request("GET", "/qualityprofile"),
            self.request("GET", f"/{self.info['resource']}"),
        )
        if not roots:
            raise ArrError(f"{self.name} has no root folder yet; add one in its settings first.")
        if not profiles:
            raise ArrError(f"{self.name} has no quality profile yet.")

        paths = [r["path"] for r in roots]
        root = _env(f"{up}_ROOT_FOLDER")
        if root:
            match = [p for p in paths if p.rstrip("/") == root.rstrip("/")]
            if not match:
                raise ArrError(f"{up}_ROOT_FOLDER is {root!r}, but {self.name} has {paths}.")
            root = match[0]
        else:
            used = Counter(
                p for item in library for p in paths
                if str(item.get("path", "")).startswith(p.rstrip("/") + "/")
            )
            root = used.most_common(1)[0][0] if used else paths[0]

        by_id = {p["id"]: p["name"] for p in profiles}
        wanted = _env(f"{up}_QUALITY_PROFILE")
        if wanted:
            ids = [i for i, n in by_id.items() if n.lower() == wanted.lower()]
            if not ids:
                raise ArrError(
                    f"{up}_QUALITY_PROFILE is {wanted!r}, but {self.name} has {sorted(by_id.values())}."
                )
            profile = ids[0]
        else:
            used = Counter(i.get("qualityProfileId") for i in library if i.get("qualityProfileId") in by_id)
            profile = used.most_common(1)[0][0] if used else profiles[0]["id"]
        return {
            "root_folder": root,
            "quality_profile_id": profile,
            "quality_profile": by_id[profile],
            "library": {item.get(self.info["id"]) for item in library},
        }


def _error_text(resp: httpx.Response) -> str:
    try:
        body = resp.json()
    except ValueError:
        return f"error {resp.status_code}"
    if isinstance(body, list):
        text = "; ".join(str(e.get("errorMessage", e)) for e in body[:3] if isinstance(e, dict))
    elif isinstance(body, dict):
        text = str(body.get("message") or body.get("title") or "")
    else:
        text = ""
    return (text or f"error {resp.status_code}")[:300]


def _norm(title: str) -> str:
    text = unicodedata.normalize("NFD", str(title).lower())
    text = "".join(c for c in text if not unicodedata.combining(c)).replace("&", " and ")
    text = re.sub(r"['’]", "", text)
    text = re.sub(r"\s*\((?:19|20)\d\d\)\s*$", "", text)  # TVDB: "Paradise (2025)"
    text = re.sub(r"[^a-z0-9]+", " ", text).strip()
    return re.sub(r"^the ", "", text)


def _pick(title: str, year: int | None, candidates: list[dict]) -> dict | None:
    """The one clear match, or None. The title must be the same (or, with the
    very same year, all but the same: "Honour"/"Honor") and the year within
    one, since release years differ between countries."""
    want = _norm(title)

    def names(c: dict) -> set[str]:
        alts = [a.get("title") for a in c.get("alternateTitles") or [] if isinstance(a, dict)]
        return {_norm(n) for n in [c.get("title"), c.get("originalTitle"), *alts] if n}

    same = [c for c in candidates if want in names(c)]
    if year:
        near = [c for c in same if c.get("year") and abs(c["year"] - year) <= 1]
        exact = [c for c in near if c["year"] == year]
        near = exact or near
        if not near:
            near = [
                c for c in candidates
                if c.get("year") == year
                and any(difflib.SequenceMatcher(None, want, n).ratio() >= 0.92 for n in names(c))
            ]
    else:
        near = same
    return near[0] if len(near) == 1 else None


def _brief(c: dict, id_field: str) -> dict:
    return {"title": c.get("title"), "year": c.get("year"), "id": c.get(id_field)}


def _app_for(kind: str) -> str:
    k = str(kind or "").strip().lower()
    if k in ("film", "movie"):
        return "radarr"
    if k in ("series", "show", "tv"):
        return "sonarr"
    raise ArrError('kind must be "film" or "series".')


async def _handle(client: ArrClient, defaults: dict, item: dict, dry_run: bool, search: bool) -> dict:
    info, id_field = client.info, client.info["id"]
    title = str(item.get("title") or "").strip()
    year = int(item["year"]) if str(item.get("year") or "").isdigit() else None
    known = int(item["id"]) if str(item.get("id") or "").isdigit() else None
    out: dict[str, Any] = {"title": title, "year": year, "app": client.name}

    term = f"{info['prefix']}:{known}" if known else title
    found = await client.request("GET", f"/{info['resource']}/lookup", params={"term": term})
    if known:
        match = next((c for c in found if c.get(id_field) == known), None)
    else:
        match = _pick(title, year, found)
        if match is None and year and client.app == "radarr":
            # Radarr puts the right film first more often when given the year.
            found = await client.request(
                "GET", "/movie/lookup", params={"term": f"{title} {year}"}
            ) or found
            match = _pick(title, year, found)
    if match is None:
        if not found:
            return {**out, "status": "not_found"}
        want = _norm(title)
        found.sort(key=lambda c: -difflib.SequenceMatcher(None, want, _norm(c.get("title") or "")).ratio())
        return {**out, "status": "not_sure", "candidates": [_brief(c, id_field) for c in found[:4]]}

    out["match"] = _brief(match, id_field)
    if match.get(id_field) in defaults["library"]:
        return {**out, "status": "already_there"}
    if dry_run:
        return {**out, "status": "ready"}

    body = {
        **match,
        "qualityProfileId": defaults["quality_profile_id"],
        "rootFolderPath": defaults["root_folder"],
        "monitored": True,
    }
    if client.app == "radarr":
        body["minimumAvailability"] = "released"
        body["addOptions"] = {"searchForMovie": search}
    else:
        body["seasonFolder"] = True
        body["addOptions"] = {"monitor": "all", "searchForMissingEpisodes": search}
        if defaults.get("language_profile_id"):
            body["languageProfileId"] = defaults["language_profile_id"]
    await client.request("POST", f"/{info['resource']}", json=body)
    defaults["library"].add(match.get(id_field))  # the same title twice in one list
    return {**out, "status": "added"}


async def _prepare(app: str) -> tuple[ArrClient, dict]:
    client = _get(app)
    defaults = await client.defaults()
    if app == "sonarr":
        version = str((await client.request("GET", "/system/status")).get("version", ""))
        if version.startswith("3."):  # v4 dropped language profiles
            langs = await client.request("GET", "/languageprofile")
            if langs:
                defaults["language_profile_id"] = langs[0]["id"]
    return client, defaults


_clients: dict[str, ArrClient] = {}


def _get(app: str) -> ArrClient:
    if app not in _clients:
        _clients[app] = ArrClient(app)
    return _clients[app]


async def send_watchlist(items: list[dict], dry_run: bool = True, start_search: bool = False) -> dict:
    if not items:
        raise ArrError("The list is empty.")
    if len(items) > MAX_ITEMS:
        raise ArrError(f"Send at most {MAX_ITEMS} titles at a time.")

    results: list[dict | None] = [None] * len(items)
    groups: dict[str, list[int]] = {}
    for i, item in enumerate(items):
        try:
            groups.setdefault(_app_for(item.get("kind")), []).append(i)
        except ArrError as exc:
            results[i] = {"title": item.get("title"), "status": "error", "detail": str(exc)}

    goes_to: dict[str, dict] = {}

    async def run(app: str, indexes: list[int]) -> None:
        try:
            client, defaults = await _prepare(app)
        except ArrError as exc:
            for i in indexes:
                results[i] = {"title": items[i].get("title"), "app": APPS[app]["name"],
                              "status": "error", "detail": str(exc)}
            return
        goes_to[APPS[app]["name"]] = {k: defaults[k] for k in ("root_folder", "quality_profile")}
        gate = asyncio.Semaphore(_CONCURRENT if dry_run else 1)

        async def one(i: int) -> None:
            async with gate:
                try:
                    results[i] = await _handle(client, defaults, items[i], dry_run, start_search)
                except (ArrError, ValueError, TypeError) as exc:
                    results[i] = {"title": items[i].get("title"), "app": client.name,
                                  "status": "error", "detail": str(exc)}

        await asyncio.gather(*(one(i) for i in indexes))

    await asyncio.gather(*(run(app, idx) for app, idx in groups.items()))
    return {
        "dry_run": dry_run,
        "start_search": start_search and not dry_run,
        "new_titles_go_to": goes_to,
        "counts": dict(Counter(r["status"] for r in results if r)),
        "results": results,
    }


async def status() -> dict:
    async def one(app: str) -> dict:
        try:
            client = _get(app)
            info, defaults = await asyncio.gather(
                client.request("GET", "/system/status"), client.defaults()
            )
        except ArrError as exc:
            return {"ok": False, "detail": str(exc)}
        return {
            "ok": True,
            "version": info.get("version"),
            "titles": len(defaults["library"]),
            "new_titles_go_to": {k: defaults[k] for k in ("root_folder", "quality_profile")},
        }

    sonarr, radarr = await asyncio.gather(one("sonarr"), one("radarr"))
    return {"sonarr": sonarr, "radarr": radarr}


def register(mcp: FastMCP) -> None:
    @mcp.tool()
    async def arr_status() -> dict:
        """Check the bridge can reach Sonarr (series) and Radarr (films), and
        which folder and quality profile new titles would get. Read-only."""
        return await status()

    @mcp.tool()
    async def arr_send_watchlist(
        items: list[dict], dry_run: bool = True, start_search: bool = False
    ) -> dict:
        """Add series to Sonarr and films to Radarr, e.g. from Rich's "What
        to watch" app. Call it with dry_run=true first: that changes nothing
        and shows what each title matched. Show Rich the matches and get an
        explicit yes, then call again with dry_run=false, sending only the
        titles marked "ready", each with the `id` from its match.

        Result statuses: ready, added, already_there, not_sure (no single
        clear match; `candidates` lists what was found), not_found, error.

        Args:
            items: up to 25 of {"title", "year", "kind": "film" or "series",
                "id": optional, from an earlier match}.
            dry_run: true (the default) only looks titles up.
            start_search: true also makes Sonarr/Radarr start searching for
                the new titles straight away. Only if Rich asks for that.
        """
        return await send_watchlist(items, dry_run, start_search)
