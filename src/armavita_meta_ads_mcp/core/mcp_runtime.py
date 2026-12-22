# Copyright (C) 2025 ArmaVita LLC
# SPDX-License-Identifier: AGPL-3.0-only

"""FastMCP runtime assembly and CLI entrypoint (stdio by default, streamable HTTP optional)."""

import argparse
import inspect
import json
import logging
import os
import sys
from typing import Any, List, Optional

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from . import empties, http_guard, http_mode, log_redaction
from .tool_failures import FailuresAreErrors
from .auth_state import login as login_auth
from .media_helpers import log_startup_config, logger


TOKEN_ARGUMENT = "meta_access_token"
TOKEN_ARGUMENT_REFUSED_LOCAL = (
    "meta_access_token is not accepted as a tool argument, so a token never passes through "
    "the conversation. This server reads the token itself: from `armavita-meta-ads-mcp --login`, "
    "or from META_ACCESS_TOKEN in its environment. Call the tool again without it."
)


class _ArmavitaFastMCP(FailuresAreErrors):
    """FastMCP with two guards on calls that come from the client.

    Unknown arguments are refused in every mode: the SDK would otherwise ignore them
    and run the tool as if they hadn't been sent (ADS-57).

    A Meta token never arrives as a tool argument (ADS-301, in every mode): in HTTP mode
    it comes only in the request's Authorization header, and locally from --login or the
    environment. A token passed as `meta_access_token` would have travelled through the
    agent's context and transcript, so it is refused for every tool, and no tool's schema
    shows it. Tool-to-tool calls inside the server don't pass through here.

    An empty value ("", spaces, [] or {}) in an optional argument means "not given"
    (ADS-61, ADS-96). Padding clients fill every unused field that way, and Graph takes it as
    a real value: an enum or ID sent as "", frequency caps or a value rule set cleared during
    a budget edit. To really clear a field, a tool takes `send_empty` naming it (empties.py),
    and those fields keep their empty value. Arguments with a default other than None are
    left alone.
    """

    async def list_tools(self):
        """ADS-301: no tool shows `meta_access_token`. The parameter stays in the Python
        signatures for tool-to-tool calls inside the server, but clients never see it."""
        tools = await super().list_tools()
        for tool in tools:
            schema = dict(tool.inputSchema or {})
            properties = dict(schema.get("properties") or {})
            if TOKEN_ARGUMENT in properties:
                properties.pop(TOKEN_ARGUMENT)
                schema["properties"] = properties
                if isinstance(schema.get("required"), list):
                    schema["required"] = [r for r in schema["required"] if r != TOKEN_ARGUMENT]
                tool.inputSchema = schema
        return tools

    async def call_tool(self, name: str, arguments: dict[str, Any]):
        # ADS-301: in every mode the token comes from the server's side, never a tool argument.
        arguments = dict(arguments or {})
        if TOKEN_ARGUMENT in arguments:
            if arguments[TOKEN_ARGUMENT] is not None and not empties.is_empty(arguments[TOKEN_ARGUMENT]):
                raise ToolError(http_mode.TOKEN_ARGUMENT_REFUSED if http_mode.is_enabled() else TOKEN_ARGUMENT_REFUSED_LOCAL)
            arguments.pop(TOKEN_ARGUMENT)  # a padding client's "" or null means "not given"
        if http_mode.is_enabled():
            problem = http_mode.argument_problem(arguments or {})
            if problem:
                raise ToolError(problem)
        unknown = self._unknown_arguments(name, arguments or {})
        if unknown:
            # The SDK would drop these silently and run the tool anyway: a clone with a
            # "new_daily_budget" it never applied, reported as success (ADS-57). Refuse instead.
            raise ToolError(
                f"{name} doesn't take {', '.join(sorted(unknown))}. Nothing was done. "
                "Check the tool's parameters and call it again without them."
            )
        page_size_problem = _page_size_problem((arguments or {}).get("page_size", None))
        if page_size_problem:
            raise ToolError(page_size_problem)
        return await super().call_tool(name, self._without_blank_optionals(name, arguments or {}))

    def _without_blank_optionals(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        tool = self._tool_manager.get_tool(name)
        # Every tool, read-only ones included: a padded "" sent to a read only earns a 400
        # (Errata's Low on #30), and nothing on a read tool is cleared by an empty value.
        if tool is None:
            return arguments
        try:
            defaults = {n: p.default for n, p in inspect.signature(tool.fn).parameters.items()}
        except (TypeError, ValueError):
            return arguments
        keep_empty = set(empties.requested(arguments.get("send_empty")))
        return {
            key: value
            for key, value in arguments.items()
            if not (empties.is_empty(value) and key not in keep_empty and key in defaults and defaults[key] is None)
        }

    def _unknown_arguments(self, name: str, arguments: dict[str, Any]) -> set[str]:
        tool = self._tool_manager.get_tool(name)
        if tool is None:
            return set()  # the SDK reports an unknown tool itself
        properties = (tool.parameters or {}).get("properties") or {}
        return {key for key in arguments if key not in properties}


MAX_PAGE_SIZE = 500


def _page_size_problem(value: Any) -> Optional[str]:
    """Every tool's `page_size` is 1-500 rows (Errata's Low on #36: list_insights had the only cap).
    Checked on the raw argument, before pydantic would coerce true or "1e3"."""
    if value is None or value == "":
        return None
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 3:
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_PAGE_SIZE:
        return f"page_size must be a whole number from 1 to {MAX_PAGE_SIZE} (rows per page). Nothing was done."
    return None


mcp_server = _ArmavitaFastMCP("meta-ads")

# Prevent third-party HTTP libraries from logging full request URLs that can
# include access_token query parameters.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


def install_source() -> str:
    """Where this copy came from, for --version (ADS-207). A `uv tool install` or `pip install`
    from GitHub records the commit in the package's direct_url.json (PEP 610), so a version
    number that hasn't moved can't hide which code is running. "" when there's nothing to say."""
    try:
        from importlib.metadata import distribution

        raw = distribution("armavita-meta-ads-mcp").read_text("direct_url.json")
        info = json.loads(raw) if raw else {}
    except Exception:
        return ""
    commit = str((info.get("vcs_info") or {}).get("commit_id") or "")
    if len(commit) >= 7 and all(c in "0123456789abcdef" for c in commit.lower()):
        return f"git {commit[:7]}"
    if (info.get("dir_info") or {}).get("editable"):
        return "editable source checkout"
    return ""


def login_cli() -> None:
    """Run local OAuth login flow from CLI."""
    logger.info("cli_login_flow_start")
    print("Starting Armavita CLI authentication flow...")
    login_auth()


def _configure_meta_app_id(cli_app_id: Optional[str]) -> None:
    from .auth_state import auth_manager, meta_config

    chosen = cli_app_id or os.environ.get("META_APP_ID")
    if not chosen:
        logger.warning("META_APP_ID not configured")
        return

    auth_manager.app_id = chosen
    meta_config.set_app_id(chosen)
    logger.info("meta_app_id_configured=%s", chosen)


def _import_tool_modules() -> None:
    from . import (  # noqa: F401
        account_controls_tools,
        account_tools,
        ad_tools,
        adset_tools,
        ads_archive_tools,
        audience_tools,
        budget_schedule_tools,
        campaign_tools,
        capi_tools,
        catalog_tools,
        conversion_tools,
        derived_metrics_tools,
        duplication_tools,
        insight_tools,
        insights_async_tools,
        partnership_tools,
        reach_frequency_tools,
        recommendation_tools,
        report_tools,
        research_tools,
        targeting_tools,
        threads_tools,
    )


_LIBRARY_LOGGERS = ("mcp", "httpx", "httpcore", "uvicorn", "uvicorn.error", "uvicorn.access")


def _run_stdio() -> int:
    _import_tool_modules()
    log_redaction.install_everywhere(_LIBRARY_LOGGERS)
    mcp_server.run(transport="stdio")
    return 0


def configure_http(host: str, port: int, allowed_hosts: Optional[List[str]] = None, path: str = "/mcp") -> None:
    """Put the server into HTTP mode and set where it listens.

    Stateless JSON responses: every request stands alone, so a tunnel or proxy
    in front needs no session affinity. When bound to a loopback address the
    SDK's DNS-rebinding protection only accepts localhost Host headers, so the
    public name a tunnel forwards (e.g. mcp.example.com) must be listed in
    `allowed_hosts`.
    """
    settings = mcp_server.settings
    security = settings.transport_security
    if security is None or not security.enable_dns_rebinding_protection:
        # The SDK enables Host/Origin checking for loopback binds. Without it,
        # any Host would be accepted, so refuse to start rather than run open.
        # Checked before anything is changed, so a refusal leaves the server as it was.
        raise RuntimeError(
            "HTTP mode needs the MCP SDK's DNS-rebinding protection (transport_security), "
            "and it is not active. Refusing to start."
        )
    _import_tool_modules()
    http_mode.enable()
    registered = {tool.name for tool in mcp_server._tool_manager.list_tools()}
    for name in http_mode.UNREGISTERED_TOOLS:
        if name in registered:
            mcp_server.remove_tool(name)
    settings.host = host
    settings.port = port
    settings.streamable_http_path = path
    settings.stateless_http = True
    settings.json_response = True
    for name in allowed_hosts or []:
        name = name.strip()
        if not name:
            continue
        for entry in (name, f"{name}:*"):
            if entry not in security.allowed_hosts:
                security.allowed_hosts.append(entry)
        origin = f"https://{name}"
        if origin not in security.allowed_origins:
            security.allowed_origins.append(origin)


def build_http_app(shared_secret: Optional[str]):
    """The MCP app behind the ADS-46 guard (shared secret, body cap). configure_http() must run first."""
    return http_guard.HttpGuard(mcp_server.streamable_http_app(), shared_secret)


def _run_streamable_http(
    host: str, port: int, allowed_hosts: Optional[List[str]], path: str, shared_secret: Optional[str]
) -> int:
    import uvicorn

    configure_http(host, port, allowed_hosts, path)
    app = build_http_app(shared_secret)
    logger.info(
        "http_mode_start host=%s port=%s path=%s shared_secret=%s max_body_bytes=%s",
        host,
        port,
        path,
        "on" if shared_secret else "OFF",
        http_guard.MAX_BODY_BYTES,
    )
    # access_log=False: uvicorn's access log is off so request lines and
    # headers are never written by the HTTP layer.
    # ADS-45: the redacting filter goes on every handler that could see a request
    # (root, the MCP SDK, httpx, and uvicorn's own handlers via its log config).
    log_redaction.install_everywhere(_LIBRARY_LOGGERS)
    # In HTTP mode, no server.log: the package logs to stderr only (Errata, ADS-45).
    # main() already did this before the first log line; repeating it is harmless.
    log_redaction.log_to_stderr_only(logger)
    uvicorn.run(
        app,
        host=host,
        port=port,
        log_level="warning",
        access_log=False,
        log_config=log_redaction.uvicorn_log_config(),
    )
    return 0


def main() -> int:
    """CLI entrypoint used by `python -m armavita_meta_ads_mcp` and scripts."""
    parser = argparse.ArgumentParser(
        description="Armavita Meta Ads MCP (stdio by default; streamable HTTP with --transport streamable-http).",
        epilog="Use with local MCP clients such as Claude Code, Cursor, and Codex, or as a remote connector in HTTP mode.",
    )
    parser.add_argument("--login", action="store_true", help="Run login flow and cache token")
    parser.add_argument("--app-id", type=str, help="Override META_APP_ID")
    parser.add_argument("--version", action="store_true", help="Print package version")
    parser.add_argument(
        "--transport",
        type=str,
        default="stdio",
        choices=["stdio", "streamable-http"],
        help="stdio (default) or streamable-http. In HTTP mode the Meta token comes only from each request's "
        "Authorization: Bearer header; META_ACCESS_TOKEN and the login cache are ignored.",
    )
    parser.add_argument("--host", type=str, default="127.0.0.1", help="HTTP mode: address to bind (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="HTTP mode: port to bind (default 8765)")
    parser.add_argument("--path", type=str, default="/mcp", help="HTTP mode: endpoint path (default /mcp)")
    parser.add_argument(
        "--allowed-host",
        action="append",
        default=[],
        help="HTTP mode: a public host name a tunnel forwards to this server (repeatable), e.g. mcp.example.com",
    )
    parser.add_argument(
        "--no-shared-secret",
        action="store_true",
        help="HTTP mode: run without the X-Armavita-Key check. Only for a local test with nothing exposed; "
        "refused unless --host is a loopback address and no --allowed-host is given.",
    )

    args = parser.parse_args()

    if args.version:
        from armavita_meta_ads_mcp import __version__

        source = install_source()
        print(f"Armavita Meta Ads MCP v{__version__}" + (f" ({source})" if source else ""))
        return 0

    if args.transport == "streamable-http" and not args.login:
        # ADS-45: in HTTP mode the package logs to stderr only. Swap before the first log line,
        # so server.log is never created.
        log_redaction.log_to_stderr_only(logger)
    log_startup_config()

    _configure_meta_app_id(args.app_id)

    if args.login:
        login_cli()
        return 0

    if args.transport == "streamable-http":
        # ADS-46: a shared secret is required unless explicitly waived for a purely local test.
        if args.no_shared_secret:
            if args.host not in ("127.0.0.1", "localhost", "::1") or args.allowed_host:
                print("--no-shared-secret is only allowed on a loopback --host with no --allowed-host.", file=sys.stderr)
                return 2
            shared_secret = None
            logger.warning("http_shared_secret_off reason=--no-shared-secret (local test only)")
        else:
            shared_secret = http_guard.secret_from_env()
            problem = http_guard.secret_problem(shared_secret)
            if problem:
                print(problem, file=sys.stderr)
                return 2
            # Redact the exact value too, not just after the header name (Errata, ADS-46 Low).
            log_redaction.register_secret(shared_secret)
        return _run_streamable_http(args.host, args.port, args.allowed_host, args.path, shared_secret)

    return _run_stdio()


if __name__ == "__main__":
    raise SystemExit(main())