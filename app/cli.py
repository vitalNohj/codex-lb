from __future__ import annotations

import argparse
import logging
import os
import socket
import sqlite3
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.codex_sessions_retag import RetagResult, default_codex_home, retag_codex_sessions
from app.core.ingress_limits import MAX_DECOMPRESSED_WHOLE_CONVERSATION_BODY_BYTES

if TYPE_CHECKING:
    from app.core.runtime_logging import LogConfig


class _CliHelpFormatter(argparse.HelpFormatter):
    def __init__(self, prog: str) -> None:
        super().__init__(prog, max_help_position=36, width=120)


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the codex-lb API server.",
        formatter_class=_CliHelpFormatter,
    )
    subparsers = parser.add_subparsers(dest="command")

    codex_sessions = subparsers.add_parser(
        "codex-sessions",
        help="Manage local Codex session metadata.",
        formatter_class=_CliHelpFormatter,
    )
    codex_sessions_subparsers = codex_sessions.add_subparsers(dest="codex_sessions_command")
    retag = codex_sessions_subparsers.add_parser(
        "retag",
        help="Re-tag Codex threads between the openai and codex-lb model providers.",
        formatter_class=_CliHelpFormatter,
    )
    retag.add_argument(
        "--from", dest="source_provider", metavar="PROVIDER", required=True, help="Provider tag to replace."
    )
    retag.add_argument("--to", dest="target_provider", metavar="PROVIDER", required=True, help="Provider tag to write.")
    retag.add_argument(
        "--codex-home",
        type=Path,
        metavar="PATH",
        default=None,
        help="Codex data directory. Defaults to CODEX_HOME, /codex-home in Docker, or ~/.codex.",
    )
    retag.add_argument("--dry-run", action="store_true", help="Show what would change without writing files.")
    retag.add_argument(
        "--yes",
        action="store_true",
        help="Confirm that Codex/Codex CLI is closed and allow a non-interactive write.",
    )

    model_prices = subparsers.add_parser(
        "model-prices",
        help="Inspect and refresh persisted external-integration model prices.",
        formatter_class=_CliHelpFormatter,
    )
    model_prices_subparsers = model_prices.add_subparsers(dest="model_prices_command")
    model_prices_subparsers.add_parser(
        "refresh",
        help=(
            "Run one pass over persisted model prices: fetch catalogs in bulk, update changed "
            "rates, and report unresolved or ambiguous records. Idempotent; not scheduled."
        ),
        formatter_class=_CliHelpFormatter,
    )

    admin = subparsers.add_parser(
        "admin",
        help="Host recovery commands that act on the database directly (see docs/sso.md).",
        formatter_class=_CliHelpFormatter,
    )
    admin_subparsers = admin.add_subparsers(dest="admin_command")
    reset_password = admin_subparsers.add_parser(
        "reset-password",
        help="Set a new password for one account. The password is prompted for, never taken from the arguments.",
        formatter_class=_CliHelpFormatter,
    )
    reset_password.add_argument("username", help="Account whose password to reset.")
    reset_password.add_argument(
        "--clear-two-factor",
        action="store_true",
        help="Also remove the account's two-factor secret. Use when the authenticator is lost too.",
    )
    local_login = admin_subparsers.add_parser(
        "local-login",
        help="Re-open local password sign-in.",
        formatter_class=_CliHelpFormatter,
    )
    local_login_subparsers = local_login.add_subparsers(dest="admin_local_login_command")
    local_login_subparsers.add_parser(
        "enable",
        help="Set the local sign-in policy back to enabled.",
        formatter_class=_CliHelpFormatter,
    )
    disable_provider = admin_subparsers.add_parser(
        "disable-provider",
        help="Turn one company sign-in provider off.",
        formatter_class=_CliHelpFormatter,
    )
    disable_provider.add_argument(
        "provider_id",
        metavar="ID",
        help="Provider row id. Run with an unknown id to list the providers in the database.",
    )
    reset_login_policy = admin_subparsers.add_parser(
        "reset-login-policy",
        help="Re-open local sign-in and disable every company sign-in provider.",
        formatter_class=_CliHelpFormatter,
    )
    reset_login_policy.add_argument(
        "--yes",
        action="store_true",
        help="Confirm the reset and allow a non-interactive run.",
    )

    parser.add_argument("--host", default=os.getenv("HOST", "127.0.0.1"))
    parser.add_argument("--port", default=os.getenv("PORT", "2455"))
    parser.add_argument("--ssl-certfile", default=os.getenv("SSL_CERTFILE"))
    parser.add_argument("--ssl-keyfile", default=os.getenv("SSL_KEYFILE"))
    parser.add_argument(
        "--timeout-keep-alive",
        default=os.getenv("UVICORN_TIMEOUT_KEEP_ALIVE", "300"),
        help=(
            "Seconds an idle keep-alive HTTP connection stays open between requests "
            "(env: UVICORN_TIMEOUT_KEEP_ALIVE). Keep it above any client's connection-pool "
            "idle timeout (reqwest default 90s; Codex CLI opens a fresh connection per "
            "/responses request, so this mainly matters for other SDKs and reverse proxies) "
            "and well under an hour, because every idle connection is held for the full "
            "window. uvicorn's stock 5s default is too short for pooled clients."
        ),
    )
    parser.add_argument(
        "--ws-max-size",
        default=os.getenv("UVICORN_WS_MAX_SIZE", str(MAX_DECOMPRESSED_WHOLE_CONVERSATION_BODY_BYTES)),
        help=(
            "Maximum decompressed size in bytes of a single incoming websocket message. "
            "Codex clients resend the full conversation history (inline screenshots "
            "included) as one response.create message after a reconnect; messages above "
            "this budget are closed at the protocol layer with 1009 before the "
            "application-level slimming guard can run."
        ),
    )

    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> None:
    args = _parse_args(argv)

    if args.command == "codex-sessions":
        if args.codex_sessions_command == "retag":
            _run_codex_sessions_retag(args)
            return
        raise SystemExit("codex-sessions requires a subcommand")

    if args.command == "model-prices":
        if args.model_prices_command == "refresh":
            _run_model_prices_refresh()
            return
        raise SystemExit("model-prices requires a subcommand")
    if args.command == "admin":
        _run_admin_command(args)
        return

    if bool(args.ssl_certfile) ^ bool(args.ssl_keyfile):
        raise SystemExit("Both --ssl-certfile and --ssl-keyfile must be provided together.")

    port = _parse_server_port(args.port)
    timeout_keep_alive = _parse_server_timeout_keep_alive(args.timeout_keep_alive)
    ws_max_size = _parse_server_ws_max_size(args.ws_max_size)
    listen_socket = _load_inherited_listen_socket()
    if listen_socket is not None:
        # systemd's socket unit decides the address; --host/--port only
        # matter without it. PORT must describe the port really served.
        port = _socket_port(listen_socket)
    os.environ["PORT"] = str(port)

    _run_server(
        "app.main:app",
        listen_socket=listen_socket,
        host=args.host,
        port=port,
        ssl_certfile=args.ssl_certfile,
        ssl_keyfile=args.ssl_keyfile,
        timeout_keep_alive=timeout_keep_alive,
        ws_max_size=ws_max_size,
        proxy_headers=False,
        log_config=_build_log_config(),
    )


def _run_admin_command(args: argparse.Namespace) -> None:
    """Host recovery commands (docs/sso.md). Imported late: the server path must not pay for them."""

    from app.admin_cli import run_admin_command

    run_admin_command(args)


def _load_uvicorn():
    import uvicorn

    return uvicorn


def _load_graceful_drain_server():
    from app.core.server import GracefulDrainServer

    return GracefulDrainServer


def _load_http_protocol_class() -> Any:
    from app.core.http_protocol import load_http_protocol_class

    return load_http_protocol_class()


def _load_inherited_listen_socket() -> socket.socket | None:
    from app.core.socket_activation import SocketActivationError, inherited_listen_socket

    try:
        return inherited_listen_socket()
    except SocketActivationError as exc:
        raise SystemExit(f"codex-lb cannot use the socket from systemd: {exc}") from exc


def _socket_port(sock: socket.socket) -> int:
    from app.core.socket_activation import socket_port

    return socket_port(sock)


def _load_shutdown_drain_timeout_seconds() -> int:
    from app.core.config.settings import get_settings

    return get_settings().shutdown_drain_timeout_seconds


def _run_server(app: str, *, listen_socket: socket.socket | None = None, **kwargs: Any) -> None:
    # Route warnings.warn() output (for example aiohttp ResourceWarning reprs
    # that embed connection keys) through the redacting log handlers instead
    # of raw stderr.
    logging.captureWarnings(True)
    uvicorn = _load_uvicorn()
    drain_timeout_seconds = _load_shutdown_drain_timeout_seconds()
    config = uvicorn.Config(
        app,
        # One process per instance is the binding topology contract. Passing
        # this explicitly prevents Uvicorn from treating ambient
        # WEB_CONCURRENCY as an unsupported multiprocess launch.
        workers=1,
        # Serve valid HTTP/1.1 requests that opportunistically offer an h2c
        # upgrade (JetBrains/Ktor clients) instead of rejecting them; the
        # stock httptools protocol drops the body or answers 400. See
        # app/core/http_protocol.py and issue #1757.
        http=_load_http_protocol_class(),
        timeout_graceful_shutdown=drain_timeout_seconds,
        **kwargs,
    )
    try:
        config.load_app()
        if listen_socket is None:
            server = _load_graceful_drain_server()(
                config,
                drain_timeout_seconds=drain_timeout_seconds,
            )
            server.run()
        else:
            # systemd keeps this socket open across restarts, so the server
            # stops accepting as soon as it drains and leaves new connections
            # queued for the next process.
            server = _load_graceful_drain_server()(
                config,
                drain_timeout_seconds=drain_timeout_seconds,
                stop_accepting_on_drain=True,
            )
            server.run(sockets=[listen_socket])
    except KeyboardInterrupt:
        return
    if not server.started:
        from uvicorn.main import STARTUP_FAILURE

        raise SystemExit(STARTUP_FAILURE)


def _build_log_config() -> "LogConfig":
    from app.core.runtime_logging import build_log_config

    return build_log_config()


def _parse_server_port(raw_port: str) -> int:
    try:
        port = int(raw_port)
    except ValueError as exc:
        raise SystemExit(f"--port/PORT must be an integer between 0 and 65535 inclusive, got {raw_port!r}.") from exc
    if not 0 <= port <= 65535:
        raise SystemExit(f"--port/PORT must be between 0 and 65535 inclusive, got {raw_port!r}.")
    return port


def _parse_server_timeout_keep_alive(raw_timeout: str) -> int:
    try:
        return int(raw_timeout)
    except ValueError as exc:
        message = f"--timeout-keep-alive/UVICORN_TIMEOUT_KEEP_ALIVE must be an integer, got {raw_timeout!r}."
        raise SystemExit(message) from exc


def _parse_server_ws_max_size(raw_ws_max_size: str) -> int:
    try:
        ws_max_size = int(raw_ws_max_size)
    except ValueError as exc:
        message = f"--ws-max-size/UVICORN_WS_MAX_SIZE must be an integer, got {raw_ws_max_size!r}."
        raise SystemExit(message) from exc
    if ws_max_size <= 0:
        raise SystemExit(f"--ws-max-size/UVICORN_WS_MAX_SIZE must be positive, got {raw_ws_max_size!r}.")
    return ws_max_size


def _run_model_prices_refresh() -> None:
    """Run one maintenance pass and print its report.

    Deliberately a command rather than a schedule. Prices change rarely, and an
    operator-run pass whose output names every changed rate is easier to trust
    than a poller that swaps numbers silently. Running it twice against an
    unchanged catalog reports no changes.
    """

    import asyncio

    import sqlalchemy.exc as sa_exc

    from app.core.clients.http import close_http_client, init_http_client
    from app.core.usage.external_pricing.maintenance import run_maintenance_pass
    from app.db.session import init_background_db
    from app.modules.proxy.external_pricing_sources import register_external_pricing_sources

    async def _run() -> str:
        init_background_db()
        register_external_pricing_sources()
        # Every catalog fetch leases the shared HTTP client, which only the API
        # server's lifespan otherwise builds. Without it the pass either aborts
        # on the pricing reference or silently reports every catalog unavailable
        # and changes nothing.
        await init_http_client()
        try:
            report = await run_maintenance_pass()
            return report.render()
        finally:
            await close_http_client()

    try:
        print(asyncio.run(_run()))
    except sa_exc.DatabaseError as exc:
        # ``DatabaseError`` rather than ``OperationalError``: SQLite reports a
        # missing table as operational, PostgreSQL reports the same condition as
        # ``ProgrammingError`` (UndefinedTable). Both are exactly the case this
        # message exists to explain, so both must reach it.
        raise SystemExit(
            "Failed to read persisted model prices. Run 'codex-lb-db upgrade' to apply pending "
            f"migrations, then retry. Underlying error: {exc}"
        ) from exc


def _run_codex_sessions_retag(args: argparse.Namespace) -> None:
    codex_home = args.codex_home or default_codex_home()
    if not args.dry_run:
        _confirm_retag_write(args.yes)

    try:
        result = retag_codex_sessions(
            codex_home=codex_home,
            source_provider=args.source_provider,
            target_provider=args.target_provider,
            dry_run=args.dry_run,
            progress_logger=lambda message: print(message, flush=True),
        )
    except sqlite3.OperationalError as exc:
        message = str(exc)
        if "locked" in message.casefold():
            message = (
                f"{message}\n"
                "Close Codex/Codex CLI and retry. The state_*.sqlite database can be locked while Codex is running."
            )
        raise SystemExit(message) from exc
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    except OSError as exc:
        raise SystemExit(f"Unable to read or write Codex session files: {exc}") from exc

    _print_retag_summary(result)


def _confirm_retag_write(yes: bool) -> None:
    warning = (
        "This command rewrites Codex session metadata, including state_*.sqlite when present.\n"
        "Close Codex/Codex CLI before continuing to avoid SQLite locks or stale writes."
    )
    print(warning, file=sys.stderr)
    if yes:
        return
    if not sys.stdin.isatty():
        raise SystemExit("Refusing to write without --yes in a non-interactive shell.")
    answer = input("Continue? [y/N] ").strip().casefold()
    if answer not in {"y", "yes"}:
        raise SystemExit("Aborted.")


def _print_retag_summary(result: RetagResult) -> None:
    action = "Would update" if result.dry_run else "Updated"
    methods = ", ".join(result.methods_used) if result.methods_used else "none"
    print("")
    print("Codex session retag summary")
    print(f"- Codex home: {result.codex_home}")
    print(f"- Methods used: {methods}")
    print(f"- JSONL files scanned: {result.jsonl_files_scanned}")
    print(f"- JSONL files matched: {result.jsonl_files_matched}")
    print(f"- SQLite DBs scanned: {result.sqlite_dbs_scanned}")
    print(f"- SQLite DBs matched: {result.sqlite_dbs_matched}")
    print(f"- {action} JSONL files: {result.jsonl_files_matched if result.dry_run else result.jsonl_files_updated}")
    print(f"- {action} SQLite rows: {result.sqlite_rows_matched if result.dry_run else result.sqlite_rows_updated}")
    if result.backup_path is not None:
        print(f"- Backup: {result.backup_path}")


if __name__ == "__main__":
    main()
