# Copyright (C) 2025 ArmaVita LLC
# SPDX-License-Identifier: AGPL-3.0-only

"""Shared Graph API client and MCP tool decorator helpers."""


import asyncio
import contextvars
import copy
import functools
import json
import os
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from . import auth_state as auth
from . import http_mode
from . import id_validation
from .auth_state import auth_manager
from .graph_constants import META_GRAPH_API_BASE, META_GRAPH_API_VERSION
from .media_helpers import USER_AGENT, logger


class McpToolError(Exception):
    """Base error type surfaced as MCP tool errors."""

def _log_rate_headers(headers: dict, endpoint: str) -> None:
    usage_headers = {
        "x-app-usage": headers.get("x-app-usage"),
        "x-business-use-case-usage": headers.get("x-business-use-case-usage"),
        "x-ad-account-usage": headers.get("x-ad-account-usage"),
    }
    used = {k: v for k, v in usage_headers.items() if v}
    if used:
        logger.info("meta_rate_usage endpoint=%s data=%s", endpoint, json.dumps(used))



# Transient-failure retry policy for Graph requests.
_MAX_RETRY_ATTEMPTS = 3
# Meta rate-limit error codes (app / user / page / custom). The request was rejected
# without being applied, so these are safe to retry for ANY method.
_RETRYABLE_GRAPH_CODES = frozenset({4, 17, 32, 613})
# Server-side errors and network failures are AMBIGUOUS for writes (the request may
# have been applied), so they are retried only for idempotent methods to avoid
# duplicate side effects (e.g. double-creating a campaign/ad).
_SERVER_ERROR_STATUS = frozenset({500, 502, 503, 504})
_IDEMPOTENT_METHODS = frozenset({"GET", "DELETE"})
# Meta's per-object write limit: one change to the same ad set (etc.) every 30 seconds.
_PER_OBJECT_WRITE_LIMIT_SUBCODE = 4841018
# Transport errors raised before the request left: no connection, or none free in the pool.
_NEVER_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
_MAY_HAVE_BEEN_APPLIED = (
    "This change may have been applied even though no success reply came back. "
    "Read the object back (or list the account's objects) before retrying, so nothing is created twice."
)


def _backoff_seconds(attempt: int) -> float:
    """Exponential backoff: 1s, 2s, 4s … capped at 8s."""
    return min(8.0, 1.0 * (2 ** attempt))


def _retry_after_seconds(response: "httpx.Response") -> Optional[float]:
    raw = response.headers.get("retry-after")
    if not raw:
        return None
    try:
        return min(30.0, float(raw))
    except (TypeError, ValueError):
        return None


def _remap_graph_keys(value: Any) -> Any:
    """Translate the MCP's ergonomic parameter names to Graph API field names.

    Applied recursively so the alias map also covers nested specs the tools build
    (e.g. creative={"ad_creative_id": ...} -> creative={"creative_id": ...}, or
    link_data primary_text -> message). The alias *source* names are this MCP's own
    parameter names, so translating them at any depth is intended. NOTE: this means
    a caller-supplied nested dict that reuses one of these source names as a literal
    key will also be translated; pass already-JSON-encoded strings to opt out.
    """
    key_aliases = {
        "meta_access_token": "access_token",
        "page_size": "limit",
        "page_cursor": "after",
        "date_range": "time_range",
        "ad_set_id": "adset_id",
        "ad_creative_id": "creative_id",
        "facebook_page_id": "page_id",
        "ad_image_hash": "image_hash",
        "ad_image_hashes": "image_hashes",
        "ad_video_id": "video_id",
        "lead_form_id": "lead_gen_form_id",
        "primary_text": "message",
        "description_text": "description",
        "description_variants": "descriptions",
        "image_source_url": "image_url",
        "meta_user_id": "user_id",
    }

    if isinstance(value, dict):
        remapped: Dict[str, Any] = {}
        for key, item in value.items():
            remapped_key = key_aliases.get(key, key)
            remapped[remapped_key] = _remap_graph_keys(item)
        return remapped

    if isinstance(value, list):
        return [_remap_graph_keys(item) for item in value]

    return value


def _normalize_request_params(params: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Graph parameters for the query string (GET/DELETE) or form body (POST).

    The access token is never one of them: it travels only in the
    Authorization header (ADS-44), so it can't land in a URL, a proxy log or an
    exception message. Any token-named key a caller slipped into `params` is dropped.
    """
    payload: Dict[str, Any] = _remap_graph_keys(dict(params or {}))
    for key in [k for k in payload if str(k).lower() in ("access_token", "meta_access_token")]:
        payload.pop(key)
    # ADS-299: an offset-paged edge hands out "offset:N" as its next_cursor.
    cursor = payload.get("after")
    if isinstance(cursor, str) and cursor.startswith(OFFSET_CURSOR_PREFIX):
        offset = cursor[len(OFFSET_CURSOR_PREFIX):]
        if offset.isdigit():
            payload.pop("after")
            payload["offset"] = int(offset)
    normalized: Dict[str, Any] = {}
    for key, value in payload.items():
        if isinstance(value, (dict, list)):
            normalized[key] = json.dumps(value)
        else:
            normalized[key] = value
    return normalized


OFFSET_CURSOR_PREFIX = "offset:"
MAX_CURSOR_CHARS = 2048


def _next_cursor(paging: Dict[str, Any]) -> Optional[str]:
    """The cursor for the next page, only when Meta says there is one."""
    link = paging.get("next")
    if not isinstance(link, str) or not link:
        return None
    cursors = paging.get("cursors")
    cursor = cursors.get("after") if isinstance(cursors, dict) else None
    if not cursor:
        query = parse_qs(urlsplit(link).query)
        if query.get("after"):
            cursor = query["after"][0]
        elif query.get("offset") and query["offset"][0].isdigit():
            cursor = OFFSET_CURSOR_PREFIX + query["offset"][0]
    if not isinstance(cursor, str) or not cursor or len(cursor) > MAX_CURSOR_CHARS:
        return None
    return cursor


def _strip_paging_links(value: Any) -> Any:
    """Drop Meta's paging URLs anywhere in a payload; cursors stay (ADS-299)."""
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if key == "paging" and isinstance(item, dict):
                out[key] = {k: _strip_paging_links(v) for k, v in item.items() if k not in ("next", "previous")}
            else:
                out[key] = _strip_paging_links(item)
        return out
    if isinstance(value, list):
        return [_strip_paging_links(item) for item in value]
    return value


def _normalize_paging(payload: Any) -> Any:
    """ADS-299: a list reply carries `next_cursor`, never Meta's paging URLs.

    Pass `next_cursor` back as `page_cursor` with the same arguments to get the next page.
    No `next_cursor` means this is the last page. Nested edges keep their cursors but lose
    their URLs too, since a URL carries the Graph version, the query and possibly more.
    """
    if not isinstance(payload, dict):
        return payload
    paging = payload.get("paging")
    out = _strip_paging_links({k: v for k, v in payload.items() if k != "paging"})
    if isinstance(paging, dict):
        next_cursor = _next_cursor(paging)
        if next_cursor:
            out["next_cursor"] = next_cursor
    return out


def _sanitize_url(raw_url: str) -> str:
    try:
        parts = urlsplit(raw_url)
        query_pairs = parse_qsl(parts.query, keep_blank_values=True)
        filtered_pairs = [(key, value) for key, value in query_pairs if key.lower() != "access_token"]
        sanitized_query = urlencode(filtered_pairs, doseq=True)
        cleaned = urlunsplit((parts.scheme, parts.netloc, parts.path, sanitized_query, parts.fragment))
    except Exception:  # noqa: BLE001
        cleaned = raw_url
    # Also an encoded access_token%3D... nested in another parameter, and plain text that
    # isn't a URL at all (ADS-63).
    from .log_redaction import redact

    return redact(cleaned)


def _sanitize_response_payload(value: Any) -> Any:
    """Recursively strip access tokens from responses.

    Removes `access_token=` from URL-like strings, and redacts any field whose
    name contains `access_token` (e.g. Page tokens from `me/accounts`), so a
    token never reaches a tool result or the transcript.
    """
    if isinstance(value, dict):
        return {
            key: ("***REDACTED***" if "access_token" in str(key).lower() else _sanitize_response_payload(item))
            for key, item in value.items()
        }

    if isinstance(value, list):
        return [_sanitize_response_payload(item) for item in value]

    if isinstance(value, str) and "access_token=" in value.lower():
        return _sanitize_url(value)

    return value


# Write plans (ADS-292): while a plan is being built or checked, every write a tool makes is
# recorded here and sent to Meta as a dry run (execution_options=["validate_only"]), so the
# tool's own guards and reads run as usual but nothing in Meta changes. DELETEs and uploads
# are refused outright in that mode: a plan never deletes or uploads.
_plan_capture: contextvars.ContextVar[Optional[List[Dict[str, Any]]]] = contextvars.ContextVar("plan_capture", default=None)


def start_plan_capture() -> contextvars.Token:
    """Begin recording writes as dry runs in this task. Pass the result to stop_plan_capture."""
    return _plan_capture.set([])


def stop_plan_capture(token: contextvars.Token) -> List[Dict[str, Any]]:
    """Stop recording and return the writes recorded since start_plan_capture."""
    captured = _plan_capture.get() or []
    _plan_capture.reset(token)
    return captured


async def make_api_request(
    endpoint: str,
    meta_access_token: str,
    params: Optional[Dict[str, Any]] = None,
    method: str = "GET",
    files: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Execute a Meta Graph API request and return normalized JSON payload.

    Transient failures (HTTP 429/5xx and Meta rate-limit error codes 4/17/32/613)
    are retried with exponential backoff, honoring a `Retry-After` header when present.
    """
    if not meta_access_token:
        return {
            "error": {
                "message": "Not authenticated",
                "details": "This tool cannot call the Meta API without a valid access token",
                "action_required": "Run the login flow (or set META_ACCESS_TOKEN) and retry",
            }
        }

    path_problem = id_validation.endpoint_problem(endpoint)
    if path_problem:
        # Backstop for ADS-53: never let ?, #, &, . or .. in an ID reshape the request.
        return {"error": {"message": path_problem}}

    params_problem = id_validation.write_params_problem(params) if method != "GET" else None
    if params_problem:
        return {"error": {"message": params_problem, "write_outcome": "not_sent"}}

    captured = _plan_capture.get()
    if captured is not None and method != "GET":
        if method != "POST" or files:
            return {"error": {"message": "This change can't go in a write plan: plans don't delete or upload.", "write_outcome": "not_sent"}}
        captured.append({"endpoint": endpoint, "params": copy.deepcopy(params or {})})
        params = dict(params or {})
        params["execution_options"] = ["validate_only"]

    url = f"{META_GRAPH_API_BASE}/{endpoint}"
    request_params = _normalize_request_params(params)
    # The token goes in the Authorization header only, never in the URL or body (ADS-44).
    headers = {"User-Agent": USER_AGENT, "Authorization": f"Bearer {meta_access_token}"}

    logger.debug("Graph request method=%s url=%s params=%s", method, url, request_params)

    # A DELETE retried after a try that may have landed (5xx, or sent with no reply) can't
    # later report "not_applied": the first try may have done it (Errata's Low on ADS-100).
    earlier_try_may_have_landed = False
    async with httpx.AsyncClient(timeout=30.0) as client:
        for attempt in range(_MAX_RETRY_ATTEMPTS + 1):
            try:
                if method == "GET":
                    response = await client.get(url, params=request_params, headers=headers)
                elif method == "POST":
                    if files:
                        response = await client.post(
                            url,
                            data=request_params,
                            files=files,
                            headers=headers,
                        )
                    else:
                        response = await client.post(url, data=request_params, headers=headers)
                elif method == "DELETE":
                    response = await client.delete(url, params=request_params, headers=headers)
                else:
                    return {"error": {"message": f"Unsupported HTTP method: {method}"}}

                _log_rate_headers(response.headers, endpoint)
                response.raise_for_status()
                try:
                    return _normalize_paging(_sanitize_response_payload(response.json()))
                except json.JSONDecodeError:
                    return {"text_response": response.text, "status_code": response.status_code}

            except httpx.HTTPStatusError as exc:
                _log_rate_headers(exc.response.headers, endpoint)
                try:
                    error_payload = exc.response.json()
                except Exception:  # noqa: BLE001
                    error_payload = {
                        "status_code": exc.response.status_code,
                        "text": exc.response.text,
                    }
                error_payload = _sanitize_response_payload(error_payload)

                error_obj = error_payload.get("error", {}) if isinstance(error_payload, dict) else {}
                code = error_obj.get("code") if isinstance(error_obj, dict) else None
                status = exc.response.status_code

                # Rate-limit (429, or Meta's rate-limit codes on a 4xx) -> Graph refused the
                # call before doing anything, so it is safe to retry for any method. The same
                # codes inside a 5xx are not that promise: a POST may already have landed
                # (ADS-59: POST 500 {"code":4} made four campaigns). 5xx -> retry only
                # idempotent methods.
                is_rate_limited = status == 429 or (code in _RETRYABLE_GRAPH_CODES and 400 <= status < 500)
                # One object's own write limit ("1 calls per 30 seconds", 613/4841018): a retry
                # within our short backoff only fails again, so say when to try instead (ADS-100).
                subcode = error_obj.get("error_subcode") if isinstance(error_obj, dict) else None
                if code == 613 and subcode == _PER_OBJECT_WRITE_LIMIT_SUBCODE:
                    is_rate_limited = False
                is_retryable_server = status in _SERVER_ERROR_STATUS and method in _IDEMPOTENT_METHODS
                if (is_rate_limited or is_retryable_server) and attempt < _MAX_RETRY_ATTEMPTS:
                    if is_retryable_server and method != "GET":
                        earlier_try_may_have_landed = True
                    delay = _retry_after_seconds(exc.response) or _backoff_seconds(attempt)
                    logger.warning(
                        "meta_retry endpoint=%s status=%s code=%s attempt=%s delay=%.1fs",
                        endpoint, status, code, attempt + 1, delay,
                    )
                    await asyncio.sleep(delay)
                    continue

                # Only an invalid/expired token (190) logs the stdio user out, and
                # only when it is the cached login token that failed. 10 and 102
                # are ordinary permission/session errors on one call (ADS-55).
                if code == 190 and meta_access_token and meta_access_token == auth_manager.get_access_token():
                    auth_manager.invalidate_token()

                error_message = error_obj.get("message") or error_obj.get("primary_text", "")
                if code == 200 and isinstance(error_obj, dict) and "Provide valid app ID" in error_message:
                    return {
                        "error": {
                            "message": "Your Meta app credentials appear misconfigured - verify META_APP_ID / META_APP_SECRET.",
                            "original_error": error_message,
                            "code": code,
                        }
                    }

                failure = {
                    "error": {
                        "message": f"HTTP Error: {status}",
                        "details": error_payload,
                        "full_response": {
                            "status_code": status,
                            "url": _sanitize_url(str(exc.response.url)),
                            "request_method": exc.request.method,
                        },
                    }
                }
                # Any write whose last reply is a 5xx may have landed, DELETE included, even when every
                # earlier try never left (Errata's Low on #40: connect errors, then a 500).
                if method != "GET" and (status >= 500 or earlier_try_may_have_landed):
                    failure["error"]["write_outcome"] = "unknown"
                    failure["error"]["next_step"] = _MAY_HAVE_BEEN_APPLIED
                elif code == 613 and error_obj.get("error_subcode") == _PER_OBJECT_WRITE_LIMIT_SUBCODE:
                    failure["error"]["write_outcome"] = "not_applied"
                    failure["error"]["next_step"] = (
                        "Meta allows one change to the same object every 30 seconds. Nothing was changed: "
                        "wait 30 seconds and send it again, with every change to this object in one call."
                    )
                return failure

            except httpx.TransportError as exc:
                # Network/timeout errors are ambiguous for writes (the request may have
                # been applied), so only retry idempotent methods; surface otherwise.
                if method in _IDEMPOTENT_METHODS and attempt < _MAX_RETRY_ATTEMPTS:
                    if method != "GET" and not isinstance(exc, _NEVER_SENT):
                        earlier_try_may_have_landed = True
                    delay = _backoff_seconds(attempt)
                    logger.warning(
                        "meta_retry_transport endpoint=%s attempt=%s delay=%.1fs error=%s",
                        endpoint, attempt + 1, delay, type(exc).__name__,
                    )
                    await asyncio.sleep(delay)
                    continue
                logger.error("Graph request failed (transport): %s", type(exc).__name__)
                message = str(exc)
                if "access_token=" in message.lower():
                    message = _sanitize_url(message)
                failure = {"error": {"message": message}}
                # Every write says what became of it, DELETE included after its last retry
                # (Errata's Low on #39).
                if method != "GET":
                    if isinstance(exc, _NEVER_SENT) and not earlier_try_may_have_landed:
                        # The connection never opened, so Meta never saw the request.
                        failure["error"]["write_outcome"] = "not_sent"
                    else:
                        # Sent, but no reply (read timeout, dropped connection): it may have landed.
                        failure["error"]["write_outcome"] = "unknown"
                        failure["error"]["next_step"] = _MAY_HAVE_BEEN_APPLIED
                return failure

            except Exception as exc:  # noqa: BLE001
                logger.error("Graph request failed: %s", type(exc).__name__)
                message = str(exc)
                message = _sanitize_url(message)
                return {"error": {"message": message}}

    return {"error": {"message": "Max retries exceeded contacting the Meta Graph API"}}



def _auth_error_payload() -> str:
    app_id = auth_manager.app_id
    auth_url = auth_manager.get_auth_url()
    return json.dumps(
        {
            "error": {
                "message": "Not authenticated",
                "details": {
                    "description": "Authenticate with Meta before calling this tool",
                    "action_required": "Run the login flow (or set META_ACCESS_TOKEN) and retry",
                    "auth_url": auth_url,
                    "configuration_status": {
                        "app_id_configured": bool(app_id) and app_id != "MISSING_META_APP_ID",
                    },
                    "troubleshooting": "Set META_ACCESS_TOKEN or complete OAuth login with META_APP_ID and META_APP_SECRET.",
                    "markdown_link": f"[Click here to authenticate with Meta Ads API]({auth_url})",
                },
            }
        },
        indent=2,
    )


# Shared decorator applied to every Graph-calling tool
def meta_api_tool(func):
    """Decorator adding auth bootstrap and stable error serialization for MCP tools."""

    @functools.wraps(func)
    async def wrapper(*args, **kwargs):
        try:
            safe_kwargs = {k: ("***TOKEN***" if k == "meta_access_token" else v) for k, v in kwargs.items()}
            logger.debug("Tool call name=%s kwargs=%s", func.__name__, safe_kwargs)

            if isinstance(kwargs.get("fields"), str):
                kwargs["fields"] = id_validation.tidy_fields(kwargs["fields"])
            argument_problem = id_validation.argument_problem(kwargs)
            if argument_problem:
                return json.dumps({"error": {"message": argument_problem}}, indent=2)

            if not kwargs.get("meta_access_token"):
                token = await auth.get_current_access_token()
                if token:
                    kwargs["meta_access_token"] = token
                elif http_mode.is_enabled():
                    return json.dumps(
                        {"error": {"message": "Not authenticated", "details": {"description": http_mode.MISSING_BEARER}}},
                        indent=2,
                    )
                else:
                    return _auth_error_payload()

            result = await func(*args, **kwargs)

            if isinstance(result, dict):
                return json.dumps(result, indent=2)

            if isinstance(result, str):
                try:
                    json.loads(result)
                    # JSON goes back as it is. An error stays at the top level, where the MCP
                    # layer turns it into isError (ADS-59); it is never re-wrapped as {"data": ...}.
                    return result
                except Exception:  # noqa: BLE001
                    return json.dumps({"data": result}, indent=2)

            return result
        except McpToolError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("Unhandled tool exception in %s", func.__name__)
            return json.dumps({"error": str(exc)}, indent=2)

    return wrapper


# Startup lines are logged by media_helpers.log_startup_config() once the log destination is known (ADS-45).
