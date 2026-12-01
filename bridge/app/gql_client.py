"""HTTP access to Money S4: token (client_credentials, scope S5Api), GraphQL and REST (MONEY_API §1–§2).

- Token cached until `expires_in − 60 s`, single-flight refresh, one retry on 401.
- Responses are parsed with `parse_float=Decimal` — no float ever holds a Money amount.
- Mutations (`create_article`, `create_received_delivery_note`) go through `graphql` too and are never retried
  automatically (a 401 before the call is sent again once — Money did not run it).
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from decimal import Decimal
from functools import cache
from pathlib import Path
from typing import Any

import httpx

from app.backend import MoneyError, MoneyUnavailable

QUERIES = Path(__file__).parent / "queries"
# pilot 2026-12-01: for these writes a 500 carrying Money's own error text is a refusal (`MoneyError`), not an outage
REFUSAL_500 = frozenset({"create_received_delivery_note"})
TIMEOUT = httpx.Timeout(20.0, connect=5.0)


def unwrap(body: Any, what: str) -> Any:
    """Money S4 API wraps answers: `{"PageCount", "RowCount", "Data": {...}, "Status": 1, "Message", "StackTrace"}`
    (TEST agenda 2026-10-31, API 1.15.11). `Status` 1 = OK. Plain GraphQL `{"data", "errors"}` and unwrapped REST
    bodies pass through unchanged. Message/StackTrace are never logged (they may echo payload values)."""
    if isinstance(body, dict) and "Status" in body and ("Data" in body or "Message" in body):
        if body.get("Status") != 1:
            raise MoneyError(f"{what}: Money status {body.get('Status')}", reasons=refusal_reasons(body))
        return body.get("Data")
    return body


MAX_REASONS = 5
MAX_REASON_CHARS = 300
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")


def refusal_reasons(body: Any) -> tuple[str, ...]:
    """Money's own error texts of a refused call (pilot 2026-12-01: „Money zápis odmietlo“ without a reason): the
    envelope `Message` and GraphQL `errors[].message` — never `StackTrace`. Shortened, control characters removed; the
    caller shows them only to the person who approved the write and never logs them (they may echo payload values)."""
    texts: list[Any] = []
    if isinstance(body, dict):
        texts.append(body.get("Message") or body.get("message"))
        errors = body.get("errors") or body.get("Errors")
        if isinstance(errors, list):
            texts.extend(e.get("message") or e.get("Message") if isinstance(e, dict) else e for e in errors)
    out: list[str] = []
    for text in texts:
        if not isinstance(text, str):
            continue
        clean = " ".join(_CONTROL.sub(" ", text).split())
        if len(clean) > MAX_REASON_CHARS:
            clean = clean[: MAX_REASON_CHARS - 1] + "…"
        if clean and clean not in out:
            out.append(clean)
    return tuple(out[:MAX_REASONS])


def _json_or_none(resp: httpx.Response) -> Any:
    try:
        return _json(resp)
    except ValueError:
        return None


@cache
def load_query(name: str) -> str:
    return (QUERIES / f"{name}.graphql").read_text(encoding="utf-8")


_DEC = "\u0000dec:"


def dumps(value: Any) -> bytes:
    """JSON for Money with every `Decimal` as a JSON number (Money's GraphQL `Decimal` takes number literals) — written
    from the Decimal's own digits, never through a float."""

    marked = 0

    def mark(obj: Any) -> str:
        nonlocal marked
        if isinstance(obj, Decimal):
            if not obj.is_finite():
                raise ValueError("non-finite decimal")
            marked += 1
            return f"{_DEC}{format(obj, 'f')}"
        raise TypeError(f"not JSON serializable: {type(obj).__name__}")

    text = json.dumps(value, default=mark, ensure_ascii=False, separators=(",", ":"))
    out, replaced = re.subn(r'"\\u0000dec:(-?[0-9]+(?:\.[0-9]+)?)"', r"\1", text)
    if replaced != marked:  # a text value imitating the marker — never let a string turn into a number
        raise ValueError("decimal marker in a text value")
    return out.encode("utf-8")


def _json(resp: httpx.Response) -> Any:
    return json.loads(resp.content, parse_float=Decimal)


MAX_PDF_BYTES = 20 * 1024 * 1024  # #222: a print report is a few hundred kB; never buffer more than this


class TokenProvider:
    def __init__(self, http: httpx.AsyncClient, base_url: str, client_id: str, client_secret: str, scope: str) -> None:
        self._http = http
        self._url = base_url.rstrip("/") + "/connect/token"
        self._form = {
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
            "scope": scope,
        }
        self._token: str | None = None
        self._valid_until = 0.0
        self._lock = asyncio.Lock()

    async def get(self) -> str:
        if self._token and time.monotonic() < self._valid_until:
            return self._token
        async with self._lock:  # single flight: concurrent callers wait for one refresh
            if self._token and time.monotonic() < self._valid_until:
                return self._token
            try:
                resp = await self._http.post(self._url, data=self._form)
            except httpx.HTTPError as exc:
                raise MoneyUnavailable("token request failed") from exc
            if resp.status_code != 200:
                raise MoneyUnavailable(f"token request answered {resp.status_code}")
            body = _json(resp)
            self._token = str(body["access_token"])
            self._valid_until = time.monotonic() + max(int(body.get("expires_in", 300)) - 60, 0)
            return self._token

    def invalidate(self, token: str) -> None:
        if self._token == token:
            self._token = None
            self._valid_until = 0.0


class MoneyHttp:
    def __init__(self, http: httpx.AsyncClient, tokens: TokenProvider, base_url: str, rest_version: str) -> None:
        self._http = http
        self._tokens = tokens
        self._base = base_url.rstrip("/")
        self._rest = rest_version.strip("/")

    async def _send(
        self,
        method: str,
        url: str,
        headers_extra: dict[str, str] | None = None,
        *,
        answered_500_is_error: bool = False,
        **kwargs: Any,
    ) -> httpx.Response:
        for attempt in (1, 2):
            token = await self._tokens.get()
            headers = {"Authorization": f"Bearer {token}", **(headers_extra or {})}
            try:
                resp = await self._http.request(method, url, headers=headers, **kwargs)
            except httpx.HTTPError as exc:
                raise MoneyUnavailable(f"{method} failed") from exc
            if resp.status_code == 401 and attempt == 1:
                self._tokens.invalidate(token)
                continue
            if resp.status_code == 500 and answered_500_is_error:
                reasons = refusal_reasons(_json_or_none(resp))
                if reasons:  # a mutation Money finished with its own error text — an answer, not an outage
                    raise MoneyError("Money answered 500", reasons=reasons)
            if resp.status_code >= 500 or resp.status_code == 401:
                raise MoneyUnavailable(f"Money answered {resp.status_code}")
            return resp
        raise MoneyUnavailable("unreachable")  # pragma: no cover

    async def graphql(self, name: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        """Run `queries/<name>.graphql` (read queries only) and return `data`."""
        resp = await self._send(
            "POST",
            f"{self._base}/graphql",
            content=dumps({"query": load_query(name), "variables": variables or {}}),
            headers_extra={"Content-Type": "application/json"},
            answered_500_is_error=name in REFUSAL_500,
        )
        if resp.status_code != 200:
            raise MoneyError(
                f"graphql {name} answered {resp.status_code}", reasons=refusal_reasons(_json_or_none(resp))
            )
        body = _json(resp)
        if isinstance(body, dict) and "Status" in body and "data" not in body:
            body = {"data": unwrap(body, f"graphql {name}")}
        if body.get("errors"):
            # never log the payload — Money's texts travel only in `reasons`
            raise MoneyError(f"graphql {name}: {len(body['errors'])} error(s)", reasons=refusal_reasons(body))
        data = body.get("data")
        if not isinstance(data, dict):
            raise MoneyError(f"graphql {name}: no data")
        return data

    async def rest_json(self, path: str, params: dict[str, str] | None = None) -> Any:
        resp = await self._send("GET", f"{self._base}/{self._rest}/{path.lstrip('/')}", params=params)
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise MoneyError(f"REST {path.split('/')[0]} answered {resp.status_code}")
        return unwrap(_json(resp), f"REST {path.split('/')[0]}")

    async def pdfreport(
        self, objectname: str, record_id: uuid.UUID, report_id: str, design_id: str | None
    ) -> bytes | None:
        """#222 Money's generic print endpoint `GET [API]/pdfreport?objectname=&id=&reportid=&designid=` — the same
        PDF as „tlač do PDF“ in Money; it stores nothing (read only). The answer must be a PDF."""
        params = {"objectname": objectname, "id": str(record_id), "reportid": report_id}
        if design_id:
            params["designid"] = design_id
        resp = await self._send("GET", f"{self._base}/pdfreport", params=params)
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise MoneyError(f"pdfreport answered {resp.status_code}")
        content_type = resp.headers.get("content-type", "").split(";")[0].strip().lower()
        if content_type != "application/pdf" or not resp.content.startswith(b"%PDF"):
            raise MoneyError("pdfreport did not return a PDF")
        if len(resp.content) > MAX_PDF_BYTES:
            raise MoneyError("pdfreport PDF too large")
        return resp.content

    async def rest_bytes(self, path: str) -> bytes | None:
        resp = await self._send("GET", f"{self._base}/{self._rest}/{path.lstrip('/')}")
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise MoneyError(f"REST report answered {resp.status_code}")
        return resp.content
