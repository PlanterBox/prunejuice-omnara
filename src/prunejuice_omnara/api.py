"""Minimal Omnara Memory store client: bounded retries, no redirects, token never surfaced."""

from __future__ import annotations

import contextvars
import hashlib
import ipaddress
import json
import os
import re
import time
import unicodedata
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from . import __version__
from .errors import Failure

DEFAULT_BASE = "https://api.omnara.com/v1"
ATTEMPTS = 4
MAX_DELAY = 60.0
PAGE = 100
STORE_ID_RE = re.compile(r"mst_[A-Za-z0-9_-]+")
DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")


class ApiError(Exception):
    """An API or transport failure. `code` is the API's stable error code."""

    def __init__(self, message: str, *, status: int = 0, code: str = "", current_digest: str | None = None):
        super().__init__(message)
        self.status, self.code, self.current_digest = status, code, current_digest
        self.retried = False  # set when this answers a re-sent request


def digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_base(base: str) -> str:
    """Return the base URL without a trailing slash; ValueError unless https or loopback http."""
    parts = urlsplit(base)
    host = parts.hostname or ""
    secure = parts.scheme == "https" or (parts.scheme == "http" and is_loopback(host))
    if not host or not secure or parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("OMNARA_API must be a plain https URL (http is allowed for loopback only)")
    return base.rstrip("/")


def _retry_after(response: httpx.Response) -> float | None:
    value = response.headers.get("Retry-After", "").strip()
    if not value:
        return None
    if value.isdigit():
        return float(value)
    try:
        return max(0.0, parsedate_to_datetime(value).timestamp() - time.time())
    except (TypeError, ValueError):
        return None


def _unprintable(char: str) -> bool:
    category = unicodedata.category(char)
    return category[0] == "C" or category in ("Zl", "Zp")


def check_name(value: object, token: str, what: str) -> str:
    """A server-chosen display name (Omnara's ResourceName) that is safe to print: 1-64 characters, no
    surrounding whitespace, no control, format or separator characters (no terminal escapes, no line
    breaks), and never the token. ApiError otherwise."""
    ok = (
        isinstance(value, str)
        and 0 < len(value) <= 64
        and value == value.strip()
        and not any(_unprintable(c) for c in value)
        and not (token and token in value)
    )
    if not ok:
        raise ApiError(f"API returned a malformed {what} name")
    return value


class Client:
    def __init__(
        self,
        base: str,
        token: str,
        org: str,
        project: str,
        *,
        transport=None,
        sleep=time.sleep,
        attempts: int = ATTEMPTS,
        timeout: float = 30.0,
    ):
        base = check_base(base)
        self._token = token
        self._sleep = sleep
        self._attempts = attempts
        self._base, self._org, self._project = base, org, project
        self._root = f"{base}/orgs/{org}/projects/{project}/memory-stores"
        self._http = httpx.Client(
            headers={"Authorization": f"Bearer {token}", "User-Agent": f"prunejuice-omnara/{__version__}"},
            follow_redirects=False,
            timeout=timeout,
            transport=transport,
            # An environment proxy must never carry a plain-http loopback request (and its token) away.
            trust_env=not is_loopback(urlsplit(base).hostname or ""),
        )

    def close(self) -> None:
        self._http.close()

    def _send(self, method: str, url: str, **kwargs) -> tuple[httpx.Response, bool]:
        """Send with retries on 424, 429, 5xx and transport errors. Returns (2xx response, retried)."""
        for attempt in range(self._attempts):
            last = attempt == self._attempts - 1
            delay = 0.5 * 2**attempt
            try:
                response = self._http.request(method, url, **kwargs)
            except httpx.TransportError as exc:
                if last:
                    raise ApiError(f"{method} failed: {type(exc).__name__}", code="transport") from None
            else:
                status = response.status_code
                if 200 <= status < 300:
                    return response, attempt > 0
                if last or not (status in (424, 429) or status >= 500):
                    error = self._error(method, response)
                    error.retried = attempt > 0
                    raise error
                after = _retry_after(response)
                if after is not None:
                    delay = max(delay, after)
            self._sleep(min(delay, MAX_DELAY))
        raise AssertionError("unreachable")

    def _error(self, method: str, response: httpx.Response) -> ApiError:
        status = response.status_code
        if 300 <= status < 400:
            return ApiError(f"{method} answered a redirect ({status}); not followed", status=status)
        try:
            body = response.json()
            code, message = str(body.get("code", "")), str(body.get("error", ""))
            current = body.get("current_digest")
        except (ValueError, AttributeError):
            code, message, current = "", "non-JSON error body", None
        # redact everything the server controls that reaches output, not only the message
        code = code.replace(self._token, "[token]")[:100]
        message = message.replace(self._token, "[token]")[:300]
        if not (isinstance(current, str) and DIGEST_RE.fullmatch(current)):
            current = None
        return ApiError(
            f"{method} failed: HTTP {status} {code}: {message}",
            status=status,
            code=code,
            current_digest=current,
        )

    def _json(self, response: httpx.Response):
        try:
            return response.json()
        except ValueError:
            raise ApiError("API returned a non-JSON response", status=response.status_code) from None

    def _pages(self, url: str, params: dict):
        cursor, seen = None, set()
        while True:
            query = {**params, "limit": PAGE, **({"cursor": cursor} if cursor else {})}
            body = self._json(self._send("GET", url, params=query)[0])
            if not isinstance(body, dict) or not isinstance(body.get("data"), list):
                raise ApiError("unexpected list response")
            yield from body["data"]
            cursor = body.get("next_cursor")
            if not cursor:
                return
            if cursor in seen:
                raise ApiError("pagination cursor repeated")
            seen.add(cursor)

    def org_name(self) -> str | None:
        """Display name of the destination organization, or None if this token does not see it. `GET /orgs`
        is the one read that works for personal and org API keys alike, and it is not paginated."""
        body = self._json(self._send("GET", f"{self._base}/orgs")[0])
        if not isinstance(body, dict) or not isinstance(body.get("data"), list):
            raise ApiError("unexpected organization list")
        for org in body["data"]:
            if isinstance(org, dict) and org.get("id") == self._org:
                return check_name(org.get("name"), self._token, "organization")
        return None

    def project_name(self) -> str:
        """Display name of the destination project."""
        body = self._json(self._send("GET", f"{self._base}/orgs/{self._org}/projects/{self._project}")[0])
        if not isinstance(body, dict) or body.get("id") != self._project:
            raise ApiError("API returned a different project")
        return check_name(body.get("name"), self._token, "project")

    def find_store(self, name: str) -> dict | None:
        for store in self._pages(self._root, {"name": name}):
            if store.get("name") == name:
                self._check_store_id(store)
                return store
        return None

    def create_store(self, name: str, description: str) -> dict:
        body = {"name": name, "description": description, "agent_access": "read"}
        try:
            store = self._json(self._send("POST", self._root, json=body)[0])
        except ApiError as exc:
            if not (exc.retried and exc.status == 409):
                raise
            # An earlier attempt may have landed, or someone else took the name: do not guess.
            raise ApiError(
                f"a store named {name!r} now exists; nothing was uploaded. Run again to review it",
                status=exc.status,
                code=exc.code,
            ) from None
        if not isinstance(store, dict):
            raise ApiError("could not create the memory store")
        self._check_store_id(store)
        return store

    def _check_store_id(self, store: dict) -> None:
        """A server-chosen id ends up in URLs, output and the manifest: it must be well formed and never
        carry the token."""
        store_id = str(store.get("id", ""))
        if not STORE_ID_RE.fullmatch(store_id) or (self._token and self._token in store_id):
            raise ApiError("API returned a malformed store id")

    def list_files(self, store_id: str) -> set[str]:
        """Every file path in the store, walking directories (the API lists one level at a time)."""
        url = f"{self._root}/{store_id}/files"
        files: set[str] = set()
        pending, visited = [""], {""}
        while pending:
            directory = pending.pop()
            for entry in self._pages(url, {"path": directory} if directory else {}):
                path = entry["path"]
                if entry["type"] != "directory":
                    files.add(path)
                elif path not in visited:
                    visited.add(path)
                    pending.append(path)
        return files

    def get_digest(self, store_id: str, path: str) -> str | None:
        """Digest of a remote file, or None if it does not exist."""
        try:
            response, _ = self._send("GET", f"{self._root}/{store_id}/file", params={"path": path})
        except ApiError as exc:
            if exc.status == 404 and exc.code in ("path_not_found", "not_found"):
                return None
            raise
        return response.headers.get("X-Omnara-File-Digest") or digest(response.content)

    def put(self, store_id: str, path: str, data: bytes, expected: str | None) -> str | None:
        """Upload and return the confirmed digest, or None if the remote has these bytes unconfirmed."""
        new = digest(data)
        params = {"path": path, **({"expected_digest": expected} if expected else {})}
        try:
            response, _ = self._send(
                "PUT",
                f"{self._root}/{store_id}/file",
                params=params,
                content=data,
                headers={"Content-Type": "application/octet-stream"},
            )
        except ApiError as exc:
            if exc.retried and exc.status == 409 and exc.current_digest == new:
                return None  # an earlier attempt or another writer: we cannot tell which
            raise
        if response.status_code != 200:
            raise ApiError(f"upload not confirmed: HTTP {response.status_code}", status=response.status_code)
        body = self._json(response)
        if not isinstance(body, dict) or body.get("path") != path or body.get("digest") != new:
            raise ApiError("upload not confirmed: the API named a different path or digest")
        return new

    def delete(self, store_id: str, path: str, expected: str) -> None:
        params = {"path": path, "expected_digest": expected}
        try:
            self._send("DELETE", f"{self._root}/{store_id}/file", params=params)
        except ApiError as exc:
            if not (exc.retried and exc.status == 404):
                raise


# ---------- credentials ----------


def config_path() -> Path:
    return Path.home() / ".config" / "omnara" / "config.json"


MIN_TOKEN = 20  # shorter is refused as malformed: redacting a short string would corrupt the output

# (token, source) read once per invocation (see `snapshot_token`); None outside one
_SNAPSHOT: contextvars.ContextVar[tuple[str, str] | None] = contextvars.ContextVar(
    "omnara_token", default=None
)


def _read_token() -> tuple[str, str]:
    """(token as configured, source), unvalidated; ("", source) when there is none."""
    token, source = os.environ.get("OMNARA_TOKEN"), "OMNARA_TOKEN"
    if not token:
        source = str(config_path())
        try:
            token = json.loads(config_path().read_text(encoding="utf-8"))["token"]
        except (OSError, ValueError, KeyError, TypeError):
            token = None
    return (token.strip() if isinstance(token, str) else ""), source


def snapshot_token() -> contextvars.Token:
    """Read the token once and pin it: from here the client's auth and the output redaction use the same
    value, even if the config file changes mid-run. Reset the returned token with `_SNAPSHOT.reset`."""
    return _SNAPSHOT.set(_read_token())


def release_token(pinned: contextvars.Token) -> None:
    _SNAPSHOT.reset(pinned)


def _current() -> tuple[str, str]:
    return _SNAPSHOT.get() or _read_token()


def raw_token() -> str:
    """The token as pinned or configured, or "" (no validation): for redaction."""
    return _current()[0]


def find_token() -> tuple[str, str]:
    """(token, where it came from: "OMNARA_TOKEN" or the config file path). Never printed by callers.

    Only `token` is read from the config file: its org_id/project_id must never pick a destination.
    """
    token, source = _current()
    if not token:
        raise Failure("no Omnara token: set OMNARA_TOKEN or add `token` to ~/.config/omnara/config.json", 3)
    if not re.fullmatch(r"[!-~]+", token):  # an illegal header value would be quoted in an exception
        raise Failure("the Omnara token contains characters that are not allowed in a header", 3)
    if len(token) < MIN_TOKEN:
        raise Failure(f"the Omnara token is malformed (shorter than {MIN_TOKEN} characters)", 3)
    return token, source


def load_token() -> str:
    return find_token()[0]
