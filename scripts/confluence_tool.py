#!/usr/bin/env python3
"""Confluence Cloud CLI — read/write with a mandatory write-approval interlock.

Invocation contract (used by agent tooling and directly):

    set -a; source "$CONFLUENCE_ENV_FILE"; set +a
    uv run --with 'httpx==0.29.0' python3 confluence_tool.py \
        <operation> --params-json '<json>'

The Confluence REST response is printed verbatim as JSON on stdout. Errors go
to stderr and exit non-zero. Credentials are never printed intentionally, but
page content returned by Confluence may itself be sensitive.

Backends (chosen automatically):

    API token   CONFLUENCE_HOST + CONFLUENCE_EMAIL + CONFLUENCE_TOKEN set in
                the sourced env file -> HTTP Basic auth against /wiki/rest/api.
                Preferred. Legacy JIRA_HOST/JIRA_EMAIL/JIRA_TOKEN names are
                accepted for compatibility.

    Browser     no token -> the persistent Playwright Chrome profile
                (CONFLUENCE_BROWSER_PROFILE, legacy JIRA_BROWSER_PROFILE, or
                ~/.confluence-cloud-cli/browser-profile) is reused headlessly
                and the Confluence REST API is called through in-page fetch()
                with the session cookie.

THE WRITE-APPROVAL INTERLOCK. Read operations run freely. Every write operation
(confluence_create_page, confluence_update_page, confluence_upload_attachment,
confluence_set_property) is DRY-RUN BY DEFAULT: it validates the params, reads
the target page where applicable, and prints the exact request it WOULD send as
{"dry_run": true, "would_execute": ...} — performing no write. A write only
executes when the params contain BOTH:

    "dry_run": false  AND  "confirm_write": true

These flags are a safety interlock, not proof of human approval or an
authorization boundary. Callers and agents must present the dry-run plan to a
human and obtain explicit approval before setting them. dry_run=false without
confirm_write=true is a hard error, not a write. Write operations are
single-attempt: a transport or server failure may occur after Confluence has
applied the write, so the caller must read the target before deciding whether
to retry.

Operations:

    READ
    confluence_myself              {}
    confluence_get_page            {"page_id": "123", "expand": "body.storage,version,ancestors,space"}
    confluence_find_page           {"space_key": "DOCS", "title": "exact title", "expand": "..."}
    confluence_search              {"cql": "space=DOCS AND type=page", "limit": 25, "start": 0,
                                    "expand": "version"}
    confluence_get_children        {"page_id": "123", "limit": 50, "start": 0}
    confluence_get_attachments     {"page_id": "123", "limit": 50}
    confluence_download_attachment {"download_path": "/download/attachments/123/file.png",
                                    "output": "/protected/dir/file.png"}
    confluence_get_property        {"page_id": "123", "key": "content-appearance-published"}

    WRITE (dry-run by default; need dry_run=false + confirm_write=true)
    confluence_create_page         {"space_key": "DOCS", "parent_id": "123" (optional),
                                    "title": "...", "body": "<storage-format XHTML>",
                                    "dry_run": true}
    confluence_update_page         {"page_id": "123", "title": "..." (optional; unchanged if absent),
                                    "body": "<storage-format XHTML>", "minor_edit": false,
                                    "version_message": "..." (optional), "dry_run": true}
    confluence_upload_attachment   {"page_id": "123", "file": "/path/to/image.png",
                                    "filename": "image.png" (optional; basename of file),
                                    "comment": "..." (optional),
                                    "overwrite": false, "dry_run": true}
    confluence_set_property        {"page_id": "123", "key": "content-appearance-published",
                                    "value": "full-width", "dry_run": true}

    AUTH
    confluence_login               {"timeout_seconds": 300}  (browser backend only)
"""
from __future__ import annotations

import argparse
import base64
import json
import mimetypes
import os
import posixpath
import re
import shutil
import stat
import sys
import time
import urllib.parse

API_PREFIX = "/wiki/rest/api"
MAX_ATTEMPTS = 3
RETRY_BASE_MS = 400
MAX_RETRY_AFTER_S = 30
DEFAULT_PROFILE = os.path.expanduser("~/.confluence-cloud-cli/browser-profile")
BOOTSTRAP_FLAG = "CONFLUENCE_TOOL_BOOTSTRAPPED"
MAX_UPLOAD_BYTES = 20 * 1024 * 1024  # in-page base64 transport is memory-heavy; attachments are diagrams
HTTPX_REQUIREMENT = "httpx==0.29.0"
PLAYWRIGHT_REQUIREMENT = "playwright==1.66.0"
SAFE_RETRY_METHODS = {"GET", "HEAD", "OPTIONS"}
PAGE_ID_PATTERN = re.compile(r"^\d{1,12}$")
SPACE_KEY_PATTERN = re.compile(r"^[A-Za-z0-9_~]{1,255}$")
HOST_LABEL_PATTERN = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


class OperationError(SystemExit):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


def die(message: str):
    raise SystemExit(message)


def die_status(message: str, status_code: int):
    raise OperationError(message, status_code)


def env_value(*names: str) -> str:
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return ""


def credential_token() -> str:
    # An explicitly empty CONFLUENCE_TOKEN selects the browser backend even when
    # a legacy JIRA_TOKEN is also present in the environment.
    if "CONFLUENCE_TOKEN" in os.environ:
        return os.environ.get("CONFLUENCE_TOKEN", "").strip()
    return os.environ.get("JIRA_TOKEN", "").strip()


def browser_profile() -> str:
    return env_value("CONFLUENCE_BROWSER_PROFILE", "JIRA_BROWSER_PROFILE") or DEFAULT_PROFILE


def quote_path_segment(value: str) -> str:
    return urllib.parse.quote(value, safe="")


def host() -> str:
    value = env_value("CONFLUENCE_HOST", "JIRA_HOST")
    if not value:
        die("Missing CONFLUENCE_HOST (or legacy JIRA_HOST) in the sourced credential env file.")
    value = re.sub(r"^https?://", "", value, flags=re.IGNORECASE).strip().rstrip("/").lower()
    labels = value.split(".")
    if (
        len(value) > 253
        or len(labels) < 2
        or any(not HOST_LABEL_PATTERN.fullmatch(label) for label in labels)
    ):
        die(
            "Invalid Confluence host: expected a bare fully-qualified hostname such as "
            "your-site.atlassian.net, without scheme, path, port, or user info."
        )
    return value


def retry_attempts(method: str) -> int:
    """Reads may be retried. Writes are intentionally single-attempt because a
    transport or server failure can occur after Confluence has applied them."""
    return MAX_ATTEMPTS if method.upper() in SAFE_RETRY_METHODS else 1


def write_outcome_uncertain(method: str) -> str:
    if method.upper() in SAFE_RETRY_METHODS:
        return ""
    return (" The write may or may not have been applied; read the target before "
            "deciding whether to retry.")


def bootstrap_playwright():
    """Re-exec under `uv run --with playwright` when the browser backend is
    needed but playwright is not importable (callers inject only httpx). The
    BOOTSTRAP_FLAG guards against re-exec loops."""
    try:
        import playwright  # noqa: F401
        return
    except ImportError:
        pass
    if os.environ.get(BOOTSTRAP_FLAG):
        return
    uv = shutil.which("uv") or os.environ.get("CONFLUENCE_TOOL_UV_BIN") or ""
    if not uv:
        die(
            "Browser backend needs playwright but `uv` was not found on PATH. "
            "Install playwright where this interpreter can import it, or put uv on PATH."
        )
    env = dict(os.environ)
    env[BOOTSTRAP_FLAG] = "1"
    argv = [
        uv, "run",
        "--with", HTTPX_REQUIREMENT,
        "--with", PLAYWRIGHT_REQUIREMENT,
        "python3", os.path.abspath(__file__),
    ] + sys.argv[1:]
    os.execvpe(uv, argv, env)


def retry_delay_seconds(attempt: int, retry_after: str | None) -> float:
    fallback = RETRY_BASE_MS * 2 ** (attempt - 1) / 1000
    if retry_after is None:
        return fallback
    try:
        secs = float(retry_after)
    except ValueError:
        return fallback
    if 0 < secs <= MAX_RETRY_AFTER_S:
        return secs
    return fallback


def require_page_id(params: dict, name: str = "page_id") -> str:
    value = str(params.get(name) or "").strip()
    if not PAGE_ID_PATTERN.match(value):
        die(f"Invalid {name}: {params.get(name)!r} (numeric page id expected)")
    return value


def require_space_key(params: dict) -> str:
    value = str(params.get("space_key") or "").strip()
    if not SPACE_KEY_PATTERN.match(value):
        die(f"Invalid space_key: {params.get('space_key')!r}")
    return value


def csv(params: dict, name: str) -> str | None:
    value = params.get(name)
    if value is None or str(value).strip() == "":
        return None
    return str(value).strip()


def is_retryable(status: int) -> bool:
    return status == 429 or status >= 500


# ---------------------------------------------------------------- API backend

class ApiBackend:
    def __init__(self):
        import httpx

        email = env_value("CONFLUENCE_EMAIL", "JIRA_EMAIL")
        token = credential_token()
        missing = [n for n, v in (
            ("CONFLUENCE_EMAIL (or legacy JIRA_EMAIL)", email),
            ("CONFLUENCE_TOKEN (or legacy JIRA_TOKEN)", token),
        ) if not v]
        if missing:
            die("Missing " + ", ".join(missing) + " in the sourced credential env file.")
        auth = "Basic " + base64.b64encode(f"{email}:{token}".encode()).decode()
        self._client = httpx.Client(
            base_url=f"https://{host()}",
            headers={"Authorization": auth, "Accept": "application/json"},
            timeout=httpx.Timeout(60.0, connect=10.0),
            follow_redirects=True,
        )

    def close(self):
        self._client.close()

    def request(self, method: str, path: str, operation: str, params: dict | None = None,
                json_body: dict | None = None, files: dict | None = None,
                extra_headers: dict | None = None):
        import httpx

        response = None
        attempts = retry_attempts(method)
        uncertainty = write_outcome_uncertain(method)
        for attempt in range(1, attempts + 1):
            try:
                response = self._client.request(
                    method, path, params=params, json=json_body, files=files,
                    headers=extra_headers or {},
                )
            except httpx.TransportError as exc:
                if attempt == attempts:
                    die(f"{operation}: transport failed after {attempts} attempt(s) — {exc}.{uncertainty}")
                time.sleep(retry_delay_seconds(attempt, None))
                continue
            if is_retryable(response.status_code):
                if attempt == attempts:
                    die(
                        f"{operation}: {response.status_code} after {attempts} attempt(s) — "
                        f"{response.text[:300]}.{uncertainty}"
                    )
                time.sleep(retry_delay_seconds(attempt, response.headers.get("retry-after")))
                continue
            if not response.is_success:
                die_status(f"{operation}: {response.status_code} — {response.text[:300]}", response.status_code)
            return response
        die(f"{operation}: unreachable")

    def get_json(self, path: str, params: dict, operation: str) -> dict:
        response = self.request("GET", path, operation, params=params)
        try:
            return response.json()
        except ValueError:
            die(f"{operation}: non-JSON response — {response.text[:300]}")

    def write_json(self, method: str, path: str, body: dict, operation: str,
                   extra_headers: dict | None = None) -> dict:
        response = self.request(method, path, operation, json_body=body,
                                extra_headers=extra_headers)
        try:
            return response.json()
        except ValueError:
            die(f"{operation}: non-JSON response — {response.text[:300]}")

    def upload(self, method: str, path: str, file_path: str, filename: str,
               comment: str | None, operation: str) -> dict:
        mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        with open(file_path, "rb") as handle:
            files = {"file": (filename, handle, mime)}
            if comment:
                # Confluence reads 'comment' as a form field alongside the file part.
                files["comment"] = (None, comment)
            files["minorEdit"] = (None, "true")
            response = self.request(
                method, path, operation, files=files,
                extra_headers={"X-Atlassian-Token": "nocheck"},
            )
        try:
            return response.json()
        except ValueError:
            die(f"{operation}: non-JSON response — {response.text[:300]}")


# ------------------------------------------------------------ Browser backend

FETCH_JS = """
async (a) => {
  const init = {
    method: a.method || 'GET',
    headers: {Accept: 'application/json'},
    credentials: 'include'
  };
  if (a.body !== undefined && a.body !== null) {
    init.body = a.body;
    if (a.contentType) init.headers['Content-Type'] = a.contentType;
  }
  if (a.extraHeaders) Object.assign(init.headers, a.extraHeaders);
  const res = await fetch(a.path, init);
  const text = await res.text();
  return {status: res.status, redirected: res.redirected, url: res.url,
          retryAfter: res.headers.get('retry-after'), body: text};
}
"""

UPLOAD_JS = """
async (a) => {
  const bytes = Uint8Array.from(atob(a.fileB64), c => c.charCodeAt(0));
  const fd = new FormData();
  fd.append('file', new Blob([bytes], {type: a.mime || 'application/octet-stream'}), a.filename);
  fd.append('minorEdit', 'true');
  if (a.comment) fd.append('comment', a.comment);
  const res = await fetch(a.path, {
    method: a.method || 'POST',
    body: fd,
    credentials: 'include',
    headers: {'X-Atlassian-Token': 'nocheck', Accept: 'application/json'}
  });
  const text = await res.text();
  return {status: res.status, redirected: res.redirected, url: res.url,
          retryAfter: res.headers.get('retry-after'), body: text};
}
"""


class BrowserBackend:
    """Calls the Confluence REST API via in-page fetch() inside a persistent,
    already-authenticated Chrome profile. Same-origin, so the Atlassian Cloud
    session cookie rides along; no token anywhere."""

    def __init__(self):
        bootstrap_playwright()
        from playwright.sync_api import Error as PWError
        from playwright.sync_api import sync_playwright

        profile = browser_profile()
        if not os.path.isdir(profile):
            die(
                f"Browser profile not found: {profile}\n"
                "Run the login op once to create it: "
                "confluence_tool.py confluence_login --params-json '{}'"
            )
        require_private_directory(profile, "Confluence browser profile")
        self._pw = sync_playwright().start()
        headless = os.environ.get("ATLASSIAN_HEADFUL", "") != "1"
        try:
            self._context = self._pw.chromium.launch_persistent_context(
                profile,
                channel="chrome",
                headless=headless,
                args=["--disable-blink-features=AutomationControlled"],
            )
        except PWError as exc:  # system chrome missing -> bundled chromium
            try:
                self._context = self._pw.chromium.launch_persistent_context(
                    profile,
                    headless=headless,
                    args=["--disable-blink-features=AutomationControlled"],
                )
            except PWError as exc2:
                die(f"Could not launch Chrome/Chromium: {exc2}\n(first attempt: {exc})")
        self._page = self._context.pages[0] if self._context.pages else self._context.new_page()
        self._page.goto(f"https://{host()}/wiki/", wait_until="domcontentloaded", timeout=45000)
        self._check_session()

    def close(self):
        try:
            self._context.close()
        finally:
            self._pw.stop()

    def _probe_user(self) -> dict:
        return self._page.evaluate(FETCH_JS, {"path": f"{API_PREFIX}/user/current"})

    @staticmethod
    def _json_ok(result: dict) -> bool:
        try:
            return isinstance(json.loads(result.get("body") or ""), dict)
        except ValueError:
            return False

    def _check_session(self):
        probe = self._probe_user()
        status = int(probe.get("status") or 0)
        hint = "run: confluence_tool.py confluence_login --params-json '{}'"
        if status == 200 and not probe.get("redirected") and self._json_ok(probe):
            return
        if status in (401, 403) or probe.get("redirected"):
            die(f"Confluence session is not authenticated ({status}). {hint}")
        url = self._page.url
        if "login" in url or "id.atlassian.com" in url:
            die(f"Browser landed on a login page ({url}). {hint}")
        die(f"Confluence session check returned {status} on {url}. {hint}")

    def _fetch(self, script: str, payload: dict, operation: str,
               check_redirect: bool = False) -> dict:
        from playwright.sync_api import Error as PWError

        method = str(payload.get("method") or "GET")
        attempts = retry_attempts(method)
        uncertainty = write_outcome_uncertain(method)
        for attempt in range(1, attempts + 1):
            try:
                result = self._page.evaluate(script, payload)
            except PWError as exc:
                if attempt == attempts:
                    die(
                        f"{operation}: browser fetch failed after {attempts} attempt(s) — "
                        f"{exc}.{uncertainty}"
                    )
                time.sleep(RETRY_BASE_MS * 2 ** (attempt - 1) / 1000)
                continue
            status = int(result.get("status") or 0)
            if status in (401, 403) or (check_redirect and result.get("redirected")):
                die(
                    f"{operation}: {status} — Confluence session expired or was rejected. "
                    "Run: confluence_tool.py confluence_login --params-json '{}'"
                )
            if is_retryable(status):
                if attempt == attempts:
                    die(
                        f"{operation}: {status} after {attempts} attempt(s) — "
                        f"{result.get('body', '')[:300]}.{uncertainty}"
                    )
                time.sleep(retry_delay_seconds(attempt, result.get("retryAfter")))
                continue
            if status < 200 or status >= 300:
                die_status(f"{operation}: {status} — {str(result.get('body', ''))[:300]}", status)
            return result
        die(f"{operation}: unreachable")

    @staticmethod
    def _query(path: str, params: dict) -> str:
        query = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        return f"{path}?{query}" if query else path

    def get_json(self, path: str, params: dict, operation: str) -> dict:
        result = self._fetch(FETCH_JS, {"path": self._query(path, params)},
                             operation, check_redirect=True)
        try:
            return json.loads(result["body"])
        except (ValueError, TypeError):
            die(f"{operation}: non-JSON response — {str(result.get('body', ''))[:300]}")

    def write_json(self, method: str, path: str, body: dict, operation: str,
                   extra_headers: dict | None = None) -> dict:
        payload = {
            "path": path,
            "method": method,
            "body": json.dumps(body),
            "contentType": "application/json",
        }
        if extra_headers:
            payload["extraHeaders"] = extra_headers
        result = self._fetch(FETCH_JS, payload, operation, check_redirect=True)
        try:
            return json.loads(result["body"])
        except (ValueError, TypeError):
            die(f"{operation}: non-JSON response — {str(result.get('body', ''))[:300]}")

    def upload(self, method: str, path: str, file_path: str, filename: str,
               comment: str | None, operation: str) -> dict:
        with open(file_path, "rb") as handle:
            raw = handle.read()
        payload = {
            "path": path,
            "method": method,
            "fileB64": base64.b64encode(raw).decode(),
            "filename": filename,
            "mime": mimetypes.guess_type(filename)[0] or "application/octet-stream",
        }
        if comment:
            payload["comment"] = comment
        result = self._fetch(UPLOAD_JS, payload, operation, check_redirect=True)
        try:
            return json.loads(result["body"])
        except (ValueError, TypeError):
            die(f"{operation}: non-JSON response — {str(result.get('body', ''))[:300]}")

    def get_binary(self, path: str, operation: str) -> tuple[bytes, dict]:
        """Binary download via the browser context's own request stack — in-page
        fetch() cannot follow the cross-origin media redirect (CORS)."""
        from playwright.sync_api import Error as PWError

        url = f"https://{host()}{path}"
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                response = self._context.request.get(url, max_redirects=10)
            except PWError as exc:
                if attempt == MAX_ATTEMPTS:
                    die(f"{operation}: browser request failed after {MAX_ATTEMPTS} attempts — {exc}")
                time.sleep(RETRY_BASE_MS * 2 ** (attempt - 1) / 1000)
                continue
            status = response.status
            if status in (401, 403):
                die(
                    f"{operation}: {status} — Confluence session expired or was rejected. "
                    "Run: confluence_tool.py confluence_login --params-json '{}'"
                )
            if is_retryable(status):
                if attempt == MAX_ATTEMPTS:
                    die(f"{operation}: {status} after {MAX_ATTEMPTS} attempts")
                time.sleep(retry_delay_seconds(attempt, response.headers.get("retry-after")))
                continue
            if status < 200 or status >= 300:
                die(f"{operation}: {status} — {response.text()[:300]}")
            return response.body(), {
                "mime": response.headers.get("content-type", ""),
                "disposition": response.headers.get("content-disposition", ""),
            }
        die(f"{operation}: unreachable")


# ------------------------------------------------------------- shared helpers

def parse_params(args) -> dict:
    try:
        params = json.loads(args.params_json)
    except json.JSONDecodeError as exc:
        die(f"--params-json is not valid JSON: {exc}")
    if not isinstance(params, dict):
        die("--params-json must decode to a JSON object")
    return params


def write_output(path: str, content: bytes):
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, mode=0o700, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
        os.chmod(path, 0o600)
    except OSError as exc:
        die(f"Could not write download output safely at {path!r}: {exc}")
    return os.path.abspath(path)


def require_private_directory(path: str, description: str):
    try:
        info = os.stat(path)
    except OSError as exc:
        die(f"Could not inspect {description} at {path!r}: {exc}")
    if hasattr(os, "getuid") and info.st_uid != os.getuid():
        die(f"{description} must be owned by the current user: {path}")
    mode = stat.S_IMODE(info.st_mode)
    if mode & 0o077:
        die(
            f"{description} has insecure permissions {mode:03o}: {path}. "
            "It contains session credentials; run: chmod 700 " + repr(path)
        )


def filename_from_disposition(disposition: str) -> str:
    match = re.search(r"filename\*?=(?:UTF-8'')?\"?([^\";]+)", disposition or "")
    return match.group(1).strip() if match else ""


def page_link(page: dict) -> str:
    base = (page.get("_links") or {}).get("base") or f"https://{host()}/wiki"
    web = (page.get("_links") or {}).get("webui") or ""
    return base + web


def write_gate(params: dict, operation: str, plan: dict):
    """The human-approval gate for every write op.

    Returns None when the write may proceed (dry_run is explicitly false AND
    confirm_write is explicitly true). Otherwise either returns the dry-run
    plan dict to print, or dies when the caller tried to write without the
    second factor."""
    dry_run = params.get("dry_run", True)
    confirm = params.get("confirm_write", False)
    if dry_run is not False:
        return {"dry_run": True, "operation": operation,
                "note": "No write performed. To execute, re-run with "
                        "\"dry_run\": false AND \"confirm_write\": true — only after "
                        "the human has approved this exact plan.",
                "would_execute": plan}
    if confirm is not True:
        die(
            f"{operation}: dry_run=false but confirm_write is not true. Refusing to write. "
            "Both \"dry_run\": false AND \"confirm_write\": true are required, and only "
            "after explicit human approval of the exact write plan."
        )
    return None


# --------------------------------------------------------------- read ops

def op_confluence_myself(backend, params: dict) -> dict:
    return backend.get_json(f"{API_PREFIX}/user/current", {}, "confluence_myself")


def op_confluence_get_page(backend, params: dict) -> dict:
    page_id = require_page_id(params)
    expand = csv(params, "expand") or "body.storage,version,ancestors,space"
    return backend.get_json(f"{API_PREFIX}/content/{page_id}",
                            {"expand": expand}, "confluence_get_page")


def op_confluence_find_page(backend, params: dict) -> dict:
    space_key = require_space_key(params)
    title = str(params.get("title") or "").strip()
    if not title:
        die("confluence_find_page requires params.title (exact match)")
    query = {"spaceKey": space_key, "title": title,
             "expand": csv(params, "expand") or "version,ancestors,space"}
    return backend.get_json(f"{API_PREFIX}/content", query, "confluence_find_page")


def op_confluence_search(backend, params: dict) -> dict:
    cql = str(params.get("cql") or "").strip()
    if not cql:
        die("confluence_search requires params.cql")
    query = {"cql": cql, "limit": int(params.get("limit", 25)),
             "start": int(params.get("start", 0))}
    expand = csv(params, "expand")
    if expand:
        query["expand"] = expand
    return backend.get_json(f"{API_PREFIX}/content/search", query, "confluence_search")


def op_confluence_get_children(backend, params: dict) -> dict:
    page_id = require_page_id(params)
    query = {"limit": int(params.get("limit", 50)), "start": int(params.get("start", 0))}
    expand = csv(params, "expand")
    if expand:
        query["expand"] = expand
    return backend.get_json(f"{API_PREFIX}/content/{page_id}/child/page",
                            query, "confluence_get_children")


def op_confluence_get_attachments(backend, params: dict) -> dict:
    page_id = require_page_id(params)
    query = {"limit": int(params.get("limit", 50)), "start": int(params.get("start", 0))}
    return backend.get_json(f"{API_PREFIX}/content/{page_id}/child/attachment",
                            query, "confluence_get_attachments")


def op_confluence_download_attachment(backend, params: dict) -> dict:
    download_path = str(params.get("download_path") or "").strip()
    parsed_download = urllib.parse.urlsplit(download_path)
    decoded_path = urllib.parse.unquote(parsed_download.path)
    path_parts = decoded_path.split("/")
    if (
        parsed_download.scheme
        or parsed_download.netloc
        or parsed_download.query
        or parsed_download.fragment
        or not decoded_path.startswith("/download/")
        or "\\" in decoded_path
        or any(part in (".", "..") for part in path_parts)
        or posixpath.normpath(decoded_path) != decoded_path
        or any(ord(char) < 32 for char in decoded_path)
    ):
        die(
            "confluence_download_attachment requires params.download_path to be a simple "
            "/download/... URL path copied from _links.download, without scheme, host, "
            "query, fragment, traversal, or control characters"
        )
    # Validate the decoded form for traversal, but send the original URL path so
    # percent-encoded characters in attachment filenames remain encoded.
    download_path = parsed_download.path
    output = str(params.get("output") or "").strip()
    if not output:
        die("confluence_download_attachment requires params.output (a file path to write)")
    operation = "confluence_download_attachment"
    if isinstance(backend, BrowserBackend):
        content, meta = backend.get_binary(download_path, operation)
        written = write_output(output, content)
        return {"output": written,
                "filename": filename_from_disposition(meta.get("disposition", "")),
                "mimeType": meta.get("mime", ""), "size": len(content)}
    response = backend.request("GET", download_path, operation)
    written = write_output(output, response.content)
    return {"output": written,
            "filename": filename_from_disposition(response.headers.get("content-disposition", "")),
            "mimeType": response.headers.get("content-type", ""), "size": len(response.content)}


def op_confluence_get_property(backend, params: dict) -> dict:
    page_id = require_page_id(params)
    key = str(params.get("key") or "").strip()
    if not key:
        die("confluence_get_property requires params.key")
    return backend.get_json(f"{API_PREFIX}/content/{page_id}/property/{quote_path_segment(key)}",
                            {}, "confluence_get_property")


# --------------------------------------------------------------- write ops

def op_confluence_create_page(backend, params: dict) -> dict:
    space_key = require_space_key(params)
    title = str(params.get("title") or "").strip()
    body = params.get("body")
    if not title:
        die("confluence_create_page requires params.title")
    if not isinstance(body, str) or not body.strip():
        die("confluence_create_page requires params.body (storage-format XHTML)")
    parent_id = csv(params, "parent_id")
    if parent_id is not None and not PAGE_ID_PATTERN.match(parent_id):
        die(f"Invalid parent_id: {parent_id!r} (numeric page id expected)")

    payload = {
        "type": "page",
        "title": title,
        "space": {"key": space_key},
        "body": {"storage": {"value": body, "representation": "storage"}},
    }
    if parent_id:
        payload["ancestors"] = [{"id": parent_id}]

    plan = {"method": "POST", "path": f"{API_PREFIX}/content", "payload": payload,
            "title": title, "space_key": space_key, "parent_id": parent_id,
            "body_chars": len(body)}
    gate = write_gate(params, "confluence_create_page", plan)
    if gate is not None:
        return gate

    result = backend.write_json("POST", f"{API_PREFIX}/content", payload,
                                "confluence_create_page")
    page_id = result.get("id")
    readback = backend.get_json(f"{API_PREFIX}/content/{page_id}",
                                {"expand": "version,ancestors,space"},
                                "confluence_create_page(readback)")
    return {"written": True, "page": result, "link": page_link(result),
            "readback_version": (readback.get("version") or {}).get("number"),
            "readback_title": readback.get("title")}


def op_confluence_update_page(backend, params: dict) -> dict:
    page_id = require_page_id(params)
    body = params.get("body")
    if not isinstance(body, str) or not body.strip():
        die("confluence_update_page requires params.body (storage-format XHTML)")

    current = backend.get_json(f"{API_PREFIX}/content/{page_id}",
                               {"expand": "version,ancestors,space"},
                               "confluence_update_page(read)")
    current_version = int((current.get("version") or {}).get("number") or 0)
    if current_version < 1:
        die(f"confluence_update_page: could not read the current version of page {page_id}")
    title = csv(params, "title") or current.get("title")
    expected = params.get("expected_version")
    if expected is not None and int(expected) != current_version:
        die(
            f"confluence_update_page: page {page_id} is at version {current_version}, "
            f"not the expected {expected}. Re-read the page and rebuild the write plan."
        )

    payload = {
        "id": page_id,
        "type": "page",
        "title": title,
        "version": {"number": current_version + 1,
                    "minorEdit": bool(params.get("minor_edit", False))},
        "body": {"storage": {"value": body, "representation": "storage"}},
    }
    if csv(params, "version_message"):
        payload["version"]["message"] = csv(params, "version_message")

    plan = {"method": "PUT", "path": f"{API_PREFIX}/content/{page_id}",
            "payload": payload, "page_id": page_id, "current_title": current.get("title"),
            "current_version": current_version, "new_version": current_version + 1,
            "body_chars": len(body),
            "ancestors": current.get("ancestors") or [],
            "note": "ancestors, labels and restrictions are not touched by this payload"}
    gate = write_gate(params, "confluence_update_page", plan)
    if gate is not None:
        return gate

    result = backend.write_json("PUT", f"{API_PREFIX}/content/{page_id}", payload,
                                "confluence_update_page")
    readback = backend.get_json(f"{API_PREFIX}/content/{page_id}",
                                {"expand": "version,ancestors,space"},
                                "confluence_update_page(readback)")
    return {"written": True, "page": result, "link": page_link(result),
            "readback_version": (readback.get("version") or {}).get("number"),
            "readback_title": readback.get("title")}


def op_confluence_upload_attachment(backend, params: dict) -> dict:
    page_id = require_page_id(params)
    supplied_file_path = str(params.get("file") or "").strip()
    file_path = os.path.realpath(supplied_file_path) if supplied_file_path else ""
    if not file_path or not os.path.isfile(file_path):
        die(f"confluence_upload_attachment: file not found: {supplied_file_path!r}")
    filename = csv(params, "filename") or os.path.basename(file_path)
    size = os.path.getsize(file_path)
    if size > MAX_UPLOAD_BYTES:
        die(f"confluence_upload_attachment: {filename} is {size} bytes; the limit is {MAX_UPLOAD_BYTES}")
    comment = csv(params, "comment")
    overwrite = params.get("overwrite", False) is True

    existing = backend.get_json(
        f"{API_PREFIX}/content/{page_id}/child/attachment",
        {"filename": filename, "limit": 1}, "confluence_upload_attachment(check)")
    results = existing.get("results") or []
    existing_id = results[0].get("id") if results else None

    if existing_id and not overwrite:
        die(
            f"confluence_upload_attachment: '{filename}' already exists on page {page_id} "
            f"(attachment {existing_id}). Re-run with \"overwrite\": true to replace it, "
            "or choose another filename."
        )

    if existing_id:
        method, path = "POST", f"{API_PREFIX}/content/{page_id}/child/attachment/{existing_id}/data"
    else:
        method, path = "POST", f"{API_PREFIX}/content/{page_id}/child/attachment"

    plan = {"method": method, "path": path, "page_id": page_id, "file": file_path,
            "filename": filename, "size_bytes": size, "comment": comment,
            "replaces_attachment": existing_id}
    if os.path.abspath(supplied_file_path) != file_path:
        plan["supplied_file"] = os.path.abspath(supplied_file_path)
        plan["note"] = "file is the resolved upload source; supplied_file was a symlink or indirect path"
    gate = write_gate(params, "confluence_upload_attachment", plan)
    if gate is not None:
        return gate

    result = backend.upload(method, path, file_path, filename, comment,
                            "confluence_upload_attachment")
    entry = (result.get("results") or [result])[0] if isinstance(result, dict) else result
    return {"written": True, "attachment": result,
            "attachment_id": entry.get("id") if isinstance(entry, dict) else None,
            "filename": filename,
            "replaced": bool(existing_id)}


def op_confluence_set_property(backend, params: dict) -> dict:
    page_id = require_page_id(params)
    key = str(params.get("key") or "").strip()
    value = params.get("value")
    if not key:
        die("confluence_set_property requires params.key")
    if value is None or isinstance(value, (dict, list)):
        die("confluence_set_property requires params.value as a scalar (string/number/bool)")

    quoted = quote_path_segment(key)
    operation = "confluence_set_property"
    property_path = f"{API_PREFIX}/content/{page_id}/property/{quoted}"
    try:
        existing = backend.get_json(property_path, {}, operation + "(read)")
    except OperationError as exc:
        if exc.status_code != 404:
            raise
        existing = None

    if existing is None:
        action = "create"
        method = "POST"
        request_path = f"{API_PREFIX}/content/{page_id}/property"
        payload = {"key": key, "value": value}
        current_version = None
        existing_value = None
    else:
        action = "update"
        method = "PUT"
        request_path = property_path
        current_version = int((existing.get("version") or {}).get("number") or 0)
        if current_version < 1:
            die(f"confluence_set_property: could not read the current version of property {key!r}")
        existing_value = existing.get("value")
        payload = {"key": key, "value": value,
                   "version": {"number": current_version + 1, "minorEdit": True}}

    plan = {"page_id": page_id, "key": key, "value": value, "action": action,
            "method": method, "path": request_path, "payload": payload,
            "current_version": current_version, "existing_value": existing_value}
    gate = write_gate(params, "confluence_set_property", plan)
    if gate is not None:
        return gate

    result = backend.write_json(method, request_path, payload, operation)
    readback = backend.get_json(property_path, {}, "confluence_set_property(readback)")
    return {"written": True, "property": result,
            "readback_value": readback.get("value"), "key": key}


# -------------------------------------------------------------------- auth op

def op_confluence_login(_backend, params: dict) -> dict:
    """Headful-only op: opens the persistent profile, waits for a manual
    Confluence login to succeed, then reports the authenticated user."""
    bootstrap_playwright()
    from playwright.sync_api import Error as PWError
    from playwright.sync_api import sync_playwright

    profile = browser_profile()
    os.makedirs(profile, exist_ok=True)
    os.chmod(profile, 0o700)
    timeout_ms = int(params.get("timeout_seconds", 300)) * 1000
    with sync_playwright() as pw:
        try:
            context = pw.chromium.launch_persistent_context(
                profile, channel="chrome", headless=False,
                args=["--disable-blink-features=AutomationControlled"],
            )
        except PWError:
            context = pw.chromium.launch_persistent_context(
                profile, headless=False,
                args=["--disable-blink-features=AutomationControlled"],
            )
        page = context.pages[0] if context.pages else context.new_page()
        page.goto(f"https://{host()}/wiki/", wait_until="domcontentloaded", timeout=60000)
        print(
            f"Complete the Atlassian login in the opened window "
            f"(waiting up to {timeout_ms // 1000}s)...",
            file=sys.stderr,
        )
        deadline = time.time() + timeout_ms / 1000
        while time.time() < deadline:
            try:
                result = page.evaluate(FETCH_JS, {"path": f"{API_PREFIX}/user/current"})
            except PWError as exc:
                if "closed" in str(exc).lower():
                    context.close()
                    die("Login window was closed before authentication completed.")
                print(f"probe during navigation: {str(exc)[:120]} — retrying", file=sys.stderr)
                time.sleep(2)
                continue
            if (
                int(result.get("status") or 0) == 200
                and not result.get("redirected")
                and BrowserBackend._json_ok(result)
            ):
                context.close()
                return {"authenticated": True, "profile": profile,
                        "user": json.loads(result["body"])}
            time.sleep(3)
        context.close()
        die(f"Confluence login was not completed within {timeout_ms // 1000}s.")


OPERATIONS = {
    # read
    "confluence_myself": op_confluence_myself,
    "confluence_get_page": op_confluence_get_page,
    "confluence_find_page": op_confluence_find_page,
    "confluence_search": op_confluence_search,
    "confluence_get_children": op_confluence_get_children,
    "confluence_get_attachments": op_confluence_get_attachments,
    "confluence_download_attachment": op_confluence_download_attachment,
    "confluence_get_property": op_confluence_get_property,
    # write (gated)
    "confluence_create_page": op_confluence_create_page,
    "confluence_update_page": op_confluence_update_page,
    "confluence_upload_attachment": op_confluence_upload_attachment,
    "confluence_set_property": op_confluence_set_property,
    # auth
    "confluence_login": op_confluence_login,
}

WRITE_OPERATIONS = {
    "confluence_create_page", "confluence_update_page",
    "confluence_upload_attachment", "confluence_set_property",
}


def main() -> int:
    parser = argparse.ArgumentParser(description="Confluence Cloud CLI (gated writes)")
    parser.add_argument("operation", choices=sorted(OPERATIONS))
    parser.add_argument("--params-json", default="{}")
    args = parser.parse_args()
    params = parse_params(args)
    if args.operation == "confluence_login":
        print(json.dumps(op_confluence_login(None, params), indent=2))
        return 0
    if credential_token():
        backend = ApiBackend()
    else:
        backend = BrowserBackend()
    try:
        result = OPERATIONS[args.operation](backend, params)
    finally:
        backend.close()
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
