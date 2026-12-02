"""Test doubles shared by the pipeline and server tests."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import httpx

from backend.lark_auth import AuthConfig, LarkLogin
from backend.lark_base import (
    FIELD_ATTACHMENT,
    FIELD_DATE,
    FIELD_NLU_INGESTION,
    FIELD_OUTPUT,
    FIELD_PROCESS,
    FIELD_STATUS,
    FIELD_SUBCAMPAIGN,
)

# 2026-03-01 00:00 at UTC+8
MARCH_1_MS = 1772294400000

_DEFAULT = object()


def record(record_id: str, *, ticked: bool = True, status: str | None = "Not Processed",
           sub_campaign: str | None = "Class A", date_ms: int | None = MARCH_1_MS,
           attachments: Any = _DEFAULT, output: Any = None,
           nlu_ingestion: str | None = None) -> dict[str, Any]:
    """A record shaped like the list-records response (empty fields are omitted).

    `attachments` defaults to one PDF; pass None for a row without an attachment cell.
    `output` is the "Output CSV for NLU" cell, e.g. [attachment("t", "x.csv")].
    """
    fields: dict[str, Any] = {}
    if attachments is _DEFAULT:
        attachments = [attachment(f"tok-{record_id}", f"{record_id}.pdf")]
    if date_ms is not None:
        fields[FIELD_DATE] = date_ms
    if sub_campaign is not None:
        fields[FIELD_SUBCAMPAIGN] = sub_campaign
    if attachments is not None:
        fields[FIELD_ATTACHMENT] = attachments
    if ticked:
        fields[FIELD_PROCESS] = True
    if status is not None:
        fields[FIELD_STATUS] = status
    if output is not None:
        fields[FIELD_OUTPUT] = output
    if nlu_ingestion is not None:
        fields[FIELD_NLU_INGESTION] = nlu_ingestion
    return {"record_id": record_id, "fields": fields}


def attachment(token: str = "boxA", name: str = "guide.pdf", size: int = 1234,
               mime: str = "application/pdf") -> dict[str, Any]:
    return {"file_token": token, "name": name, "size": size, "type": mime,
            "url": f"https://example.invalid/{token}", "tmp_url": f"https://example.invalid/tmp/{token}"}


class FakeClient:
    """In-memory stand-in for BaseClient. Records every update, download and upload."""

    def __init__(self, records: list[dict[str, Any]], fail_updates_for: set[str] | None = None,
                 fail_downloads_for: set[str] | None = None, fail_uploads: bool = False,
                 contents: dict[str, bytes] | None = None):
        self.records = {r["record_id"]: r for r in records}
        self.updates: list[tuple[str, dict[str, Any]]] = []
        self.downloads: list[str] = []
        self.uploads: dict[str, tuple[str, bytes]] = {}  # file token -> (file name, content)
        self.contents = contents or {}  # file token -> bytes returned by download_media
        self.fail_updates_for = fail_updates_for or set()
        self.fail_downloads_for = fail_downloads_for or set()
        self.fail_uploads = fail_uploads
        self.app_token = "APP"

    def list_records(self, **_: Any) -> list[dict[str, Any]]:
        result = []
        for r in self.records.values():
            fields = dict(r["fields"])
            if isinstance(fields.get(FIELD_OUTPUT), list):
                enriched = []
                for item in fields[FIELD_OUTPUT]:
                    if isinstance(item, dict) and "name" not in item and item.get("file_token") in self.uploads:
                        name, content = self.uploads[item["file_token"]]
                        enriched.append({**item, "name": name, "size": len(content), "type": "text/csv"})
                    else:
                        enriched.append(item)
                fields[FIELD_OUTPUT] = enriched
            result.append({**r, "fields": fields})
        return result

    def update_record(self, record_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        if record_id in self.fail_updates_for:
            raise RuntimeError(f"update refused for {record_id}")
        self.updates.append((record_id, dict(fields)))
        self.records[record_id]["fields"].update(fields)
        return self.records[record_id]

    def download_media(self, file_token: str, dest: Path, extra: str | None = None) -> Path:
        if file_token in self.fail_downloads_for:
            raise RuntimeError(f"download refused for {file_token}")
        self.downloads.append(file_token)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if file_token in self.contents:
            content = self.contents[file_token]
        elif file_token in self.uploads:
            content = self.uploads[file_token][1]
        else:
            content = f"bytes of {file_token}".encode()
        dest.write_bytes(content)
        return dest

    def upload_media(self, file_name: str, content: bytes) -> str:
        if self.fail_uploads:
            raise RuntimeError("upload refused")
        token = f"up{len(self.uploads) + 1}"
        self.uploads[token] = (file_name, content)
        return token


class FakePhoenix:
    """In-memory stand-in for Phoenix's rule replacement endpoint."""

    def __init__(self, response: dict[str, Any] | None = None, error: Exception | None = None):
        self.calls: list[list[dict[str, Any]]] = []
        self.response = response or {"replaced": [{"rule_name": "test", "inserted": 1}]}
        self.error = error

    def replace_rules(self, rules):
        self.calls.append([dict(rule) for rule in rules])
        if self.error is not None:
            raise self.error
        return self.response


# -- sign-in -----------------------------------------------------------------

TENANT = "tenant-1"
REDIRECT_URI = "http://localhost:8000/oauth/callback"


class FakeLark:
    """Stands in for Lark's token and user_info endpoints (use as an httpx.MockTransport handler)."""

    def __init__(self, tenant_key: str | None = TENANT, open_id: str = "ou_ann", name: str = "Ann",
                 token_reply: dict[str, Any] | None = None, user_reply: dict[str, Any] | None = None):
        self.token_reply = token_reply or {"code": "0", "access_token": "u-token", "token_type": "Bearer",
                                           "expires_in": 7200}
        data: dict[str, Any] = {"open_id": open_id, "name": name}
        if tenant_key is not None:
            data["tenant_key"] = tenant_key
        self.user_reply = user_reply or {"code": 0, "msg": "success", "data": data}
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/open-apis/authen/v2/oauth/token":
            return httpx.Response(200, json=self.token_reply)
        if request.url.path == "/open-apis/authen/v1/user_info":
            if request.headers.get("authorization") != "Bearer u-token":
                return httpx.Response(200, json={"code": 20005, "msg": "invalid token"})
            return httpx.Response(200, json=self.user_reply)
        return httpx.Response(404)


def make_login(lark: FakeLark | None = None, tenant_key: str = TENANT, clock=None, **overrides: Any) -> LarkLogin:
    config = AuthConfig(**{
        "app_id": "cli_test", "app_secret": "app-secret", "domain": "https://open.larksuite.com",
        "redirect_uri": REDIRECT_URI, "session_secret": "s" * 40, "tenant_key": tenant_key, **overrides})
    http = httpx.Client(transport=httpx.MockTransport(lark or FakeLark()))
    return LarkLogin(config, http=http, clock=clock or time.time)
