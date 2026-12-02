"""Small server-to-server client for Phoenix AI 3 rule ingestion."""

from __future__ import annotations

import os
from typing import Any, Mapping, Sequence

import httpx

from .lark_base import ConfigError


class PhoenixApiError(RuntimeError):
    """Phoenix rejected an ingestion request or could not be reached."""


class PhoenixClient:
    endpoint = "/api/v3/rules/bulk_replace/"

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ):
        if not base_url.strip():
            raise ValueError("Phoenix base URL must not be empty")
        if not api_key.strip():
            raise ValueError("Phoenix ingestion API key must not be empty")
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key
        self.timeout = timeout
        self.transport = transport

    @classmethod
    def from_env(cls) -> "PhoenixClient | None":
        base_url = os.environ.get("PHOENIX_API_BASE_URL", "").strip()
        api_key = os.environ.get("PHOENIX_INGEST_API_KEY", "").strip()
        if not base_url and not api_key:
            return None
        if not base_url or not api_key:
            raise ConfigError(
                "PHOENIX_API_BASE_URL and PHOENIX_INGEST_API_KEY must be set together"
            )
        return cls(base_url, api_key)

    def replace_rules(self, rules: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        """Replace the complete rule groups represented by ``rules``."""
        payload = {"rules": list(rules)}
        try:
            with httpx.Client(timeout=self.timeout, transport=self.transport) as client:
                response = client.post(
                    f"{self.base_url}{self.endpoint}",
                    headers={"Authorization": f"Bearer {self._api_key}"},
                    json=payload,
                )
        except httpx.HTTPError as exc:
            raise PhoenixApiError(f"Phoenix request failed: {type(exc).__name__}") from exc

        try:
            body = response.json()
        except ValueError:
            body = None

        if response.is_error:
            detail = body.get("detail") if isinstance(body, dict) else None
            suffix = f": {detail}" if detail else ""
            raise PhoenixApiError(f"Phoenix returned HTTP {response.status_code}{suffix}")
        if not isinstance(body, dict):
            raise PhoenixApiError("Phoenix returned an invalid response")
        return body

