"""Start the browser-managed gateway shipped in the Linux image."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import secrets
import socket
import sys

from . import config_paths
from .core import host_profile
from .core.domains.runtime import (
    RuntimeSettingsDomain,
    master_key_from_document,
    master_key_in_document,
)
from .core.persistence import atomic_write_text
from .node_runtime import core_root

#: Opt-in for the image's entrypoint: hold the published listener before Core
#: starts, then hand it down the way a systemd socket unit does.  A container
#: has no socket unit, so without this the proxy's own bind is the only copy of
#: the port and every replacement closes it while the new master imports
#: LiteLLM (measured 2026-12-08: disabling a managed provider forced a full
#: replacement and nginx answered /ui with 502 for 25 s).
CONTAINER_LISTEN_SOCKET_ENV = "YOUNG_ROUTER_CONTAINER_LISTEN_SOCKET"
#: The port the image publishes when no host preference states one.  It mirrors
#: the ``LITELLM_PORT`` default in the Dockerfile; this module is only the
#: image's entrypoint, so it must still name a number when that env is absent.
DEFAULT_GATEWAY_PORT = 12390


def _claim_gateway_listener() -> socket.socket | None:
    """Bind the gateway's published port for the life of this container.

    The descriptor is handed to Core through the same ``LISTEN_FDS`` contract
    systemd uses, so Core's existing inherited-listener path passes it to the
    proxy and keeps it open across a replacement.  Connections that arrive
    while no worker is up wait in the kernel's accept queue instead of being
    refused, which is what turns a restart into a slow answer rather than a
    reverse proxy's 502.

    Returning ``None`` leaves every other launch path exactly as it was: the
    switch is off, systemd (or another supervisor) already handed a socket, or
    the port is held by something this process must not take it from.
    """

    if os.name == "nt" or os.environ.get(CONTAINER_LISTEN_SOCKET_ENV) != "1":
        return None
    if os.environ.get("LISTEN_FDS"):
        return None
    port = host_profile.stated_port()
    if port is None:
        try:
            port = int(os.environ.get("LITELLM_PORT", ""))
        except ValueError:
            port = DEFAULT_GATEWAY_PORT
    if not 1 <= port <= 65535:
        port = DEFAULT_GATEWAY_PORT
    try:
        bind = host_profile.proxy_bind()
    except ValueError:
        # Core states the invalid bind itself when it starts the proxy; this
        # entrypoint must not fail a container over a preference it only reads.
        return None
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        listener.bind((bind, port))
        listener.listen(socket.SOMAXCONN)
    except OSError as exc:
        listener.close()
        # Core owns the conflict: it reports the occupied port and its own
        # PortUnavailable path, rather than being started beside a listener
        # this entrypoint happened to claim.
        print(
            f"container: could not hold the gateway listener on {bind}:{port}: {exc}",
            file=sys.stderr,
            flush=True,
        )
        return None
    return listener


def _exec_serving_core(listener: socket.socket, argv: list[str]) -> None:
    """Replace this process with Core, carrying the listener as fd 3.

    ``exec`` keeps the pid, so ``LISTEN_PID`` states the Core's own pid and its
    ``LISTEN_FDS`` check sees the descriptor as its own.  Core then passes it
    to the proxy with ``pass_fds``; it never binds the port again.
    """

    fd = listener.fileno()
    if fd != 3:
        os.dup2(fd, 3)
        listener.close()
    os.set_inheritable(3, True)
    os.environ["LISTEN_FDS"] = "1"
    os.environ["LISTEN_PID"] = str(os.getpid())
    os.environ["LISTEN_FDNAMES"] = "gateway"
    os.execv(sys.executable, [sys.executable, "-m", "young_router.container", *argv])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("serve", "web-password", "api-key"), nargs="?", default="serve")
    command = parser.parse_args(argv).command
    if command == "serve":
        listener = _claim_gateway_listener()
        if listener is not None:
            try:
                _exec_serving_core(listener, list(sys.argv[1:] if argv is None else argv))
            except OSError as exc:
                # The exec is the handover; a failure here must not leave a
                # held-but-unserved port in front of Core's own start path.
                print(f"container: could not exec Core with the held listener: {exc}", file=sys.stderr, flush=True)
                held = os.environ.pop("LISTEN_FDS", None) == "1"
                for key in ("LISTEN_PID", "LISTEN_FDNAMES"):
                    os.environ.pop(key, None)
                if held:
                    try:
                        os.close(3)
                    except OSError:
                        pass
    root = config_paths.runtime_root()
    source = config_paths.provider_config_path(root)
    if command == "web-password":
        password = RuntimeSettingsDomain().web_password()
        if not password:
            parser.exit(1, "Core has not initialized the web password yet.\n")
        print(password)
        return 0
    if command == "api-key":
        configured = host_profile.stated_key()
        if os.environ.get(host_profile.PROXY_KEY_ENV) and not configured:
            parser.exit(1, "The configured gateway API key file is missing, unreadable or empty.\n")
        if configured:
            print(configured)
            return 0
        try:
            print(master_key_from_document(source.read_text(encoding="utf-8")))
        except OSError:
            parser.exit(1, f"The provider configuration is unavailable: {source}\n")
        return 0

    os.umask(0o077)
    private_dir = root / config_paths.RUNTIME_DIRECTORY
    staged = Path(os.environ.setdefault("LITELLM_RUNTIME_CONFIG", str(private_dir / "served.yaml")))
    if staged.resolve() == source.resolve():
        parser.error("The gateway needs distinct editor and staged configuration paths.")

    # A configured host key is authoritative, including on the first start.
    # A missing mount must not make a gateway silently adopt a different key.
    host_key = host_profile.stated_key()
    if os.environ.get(host_profile.PROXY_KEY_ENV) and not host_key:
        parser.error("The configured gateway API key file is missing, unreadable or empty.")

    if not source.exists():
        # Core cannot publish its settings page until its proxy can stage a
        # document. Start with an empty provider list and a private client key.
        key = host_key or ("sk-" + secrets.token_urlsafe(32))
        try:
            atomic_write_text(source, master_key_in_document("providers: {}\nmodel_list: []\n", key))
        except ValueError as exc:
            parser.exit(1, f"The gateway API key is invalid: {exc}\n")

    from .core.__main__ import run

    return run([
        "--manage-service", "--web-require-password",
        "--web-host", str(core_root() / "web"),
        "--runtime-root", str(root), "--config", str(source),
        "--metadata", str(private_dir / "core-metadata.json"),
    ])


if __name__ == "__main__":
    raise SystemExit(main())
