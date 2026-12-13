"""Thin async wrapper around the Unraid API (GraphQL).

The Unraid API ships with Unraid OS 7.2 and later, and is available as the
"Unraid Connect" plugin on earlier versions. It's served by the Unraid web
UI itself at <web UI address>/graphql and authenticated with an API key in
the `x-api-key` header (Settings -> Management Access -> API Keys).

Schema: https://github.com/unraid/api/blob/main/api/generated-schema.graphql
"""

from __future__ import annotations

import os
from typing import Any

import httpx


class UnraidError(RuntimeError):
    """Raised when the Unraid API is unreachable or returns an error."""


class UnraidNotConfigured(UnraidError):
    pass


def unraid_configured() -> bool:
    return bool(
        os.environ.get("UNRAID_URL", "").strip() and os.environ.get("UNRAID_API_KEY", "").strip()
    )


class UnraidClient:
    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        verify_ssl: bool | None = None,
    ) -> None:
        # Strip stray spaces/quotes: Docker's --env-file keeps them as part
        # of the value (e.g. "UNRAID_API_KEY= abc" gives " abc").
        base_url = (base_url or os.environ.get("UNRAID_URL") or "").strip().strip("'\"")
        api_key = (api_key or os.environ.get("UNRAID_API_KEY") or "").strip().strip("'\"")
        if not base_url or not api_key:
            raise UnraidNotConfigured(
                "The Unraid tools aren't set up yet: add UNRAID_URL and "
                "UNRAID_API_KEY to the bridge's .env file and recreate the "
                "container (see the Unraid section of README.md)."
            )
        if verify_ssl is None:
            verify_ssl = os.environ.get("UNRAID_VERIFY_SSL", "true").lower() not in (
                "0", "false", "no",
            )
        base_url = base_url.rstrip("/")
        if base_url.endswith("/graphql"):
            base_url = base_url[: -len("/graphql")]
        self._base = base_url
        self._client = httpx.AsyncClient(
            base_url=base_url,
            headers={"x-api-key": api_key, "Content-Type": "application/json"},
            timeout=20.0,
            verify=verify_ssl,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def query(
        self, query: str, variables: dict | None = None, timeout: float | None = None
    ) -> dict:
        """Run a GraphQL query/mutation and return its `data`.

        Raises UnraidError if the request fails or the response carries any
        GraphQL errors."""
        payload: dict[str, Any] = {"query": query}
        if variables:
            payload["variables"] = variables
        try:
            if timeout is None:
                resp = await self._client.post("/graphql", json=payload)
            else:
                resp = await self._client.post("/graphql", json=payload, timeout=timeout)
        except httpx.TimeoutException:
            raise UnraidError(
                f"Unraid ({self._base}) didn't answer within {timeout or 20:.0f} s"
            ) from None
        except httpx.HTTPError as exc:
            raise UnraidError(
                f"Couldn't reach Unraid at {self._base}: {type(exc).__name__}: {exc}"
            ) from None
        if resp.status_code in (301, 302, 303, 307, 308):
            raise UnraidError(
                f"Unraid redirected the request to {resp.headers.get('location')!r}. "
                "Set UNRAID_URL to that address (the one your browser ends up "
                "on when you open the Unraid web UI) instead."
            )
        if resp.status_code in (401, 403):
            raise UnraidError(
                f"Unraid refused the API key ({resp.status_code}). Check "
                "UNRAID_API_KEY, and that the key still exists under Settings -> "
                f"Management Access -> API Keys. Detail: {resp.text[:300]}"
            )
        try:
            body = resp.json()
        except ValueError:
            raise UnraidError(
                f"POST /graphql -> {resp.status_code}: not a GraphQL response "
                f"(is the Unraid API installed and running?): {resp.text[:300]}"
            ) from None
        errors = body.get("errors") if isinstance(body, dict) else None
        if errors:
            msgs = "; ".join(str(e.get("message", e)) for e in errors[:5])
            raise UnraidError(f"Unraid API error: {msgs}")
        if resp.status_code >= 400:
            raise UnraidError(f"POST /graphql -> {resp.status_code}: {resp.text[:500]}")
        return body.get("data") or {}

    async def try_query(self, query: str, variables: dict | None = None) -> tuple[dict | None, str | None]:
        """Like query(), but returns (None, error message) instead of
        raising. Used for optional sections so that a field an older Unraid
        version doesn't have, or a permission the key lacks, doesn't sink a
        whole report."""
        try:
            return await self.query(query, variables), None
        except UnraidNotConfigured:
            raise
        except UnraidError as exc:
            return None, str(exc)
