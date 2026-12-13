from __future__ import annotations

from contextlib import redirect_stdout
import io
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from young_router import container


class ContainerCommandTests(unittest.TestCase):
    def _environment(self, root: Path, *, host_key: Path | None = None) -> dict[str, str]:
        values = {
            "HOME": str(root),
            "YOUNG_ROUTER_HOME": str(root / "data"),
            "LITELLM_RUNTIME_ROOT": str(root / "data"),
            "LITELLM_CONFIG_FILE": str(root / "data" / "config.yaml"),
            "LITELLM_RUNTIME_CONFIG": str(root / "data" / ".litellm-runtime" / "served.yaml"),
            "YOUNG_ROUTER_HOST_PROFILE": "gateway",
        }
        if host_key is not None:
            values["YOUNG_ROUTER_HOST_PROXY_KEY_FILE"] = str(host_key)
        return values

    def test_first_start_creates_an_empty_source_and_keeps_a_separate_stage(self) -> None:
        with tempfile.TemporaryDirectory(prefix="yr-container-") as directory:
            root = Path(directory)
            values = self._environment(root)
            source = Path(values["LITELLM_CONFIG_FILE"])
            staged = Path(values["LITELLM_RUNTIME_CONFIG"])
            with mock.patch.dict(os.environ, values, clear=True), mock.patch(
                "young_router.core.__main__.run", return_value=0
            ) as run:
                self.assertEqual(0, container.main(["serve"]))
                text = source.read_text(encoding="utf-8")
                self.assertIn("providers: {}", text)
                self.assertIn("master_key: sk-", text)
                self.assertFalse(staged.exists())
                run.assert_called_once()

    def test_a_host_key_is_used_and_reported_as_the_api_key(self) -> None:
        with tempfile.TemporaryDirectory(prefix="yr-container-") as directory:
            root = Path(directory)
            host_key = root / "gateway-master-key"
            host_key.write_text("sk-gateway-key\nignored\n", encoding="utf-8")
            values = self._environment(root, host_key=host_key)
            source = Path(values["LITELLM_CONFIG_FILE"])
            with mock.patch.dict(os.environ, values, clear=True), mock.patch(
                "young_router.core.__main__.run", return_value=0
            ):
                self.assertEqual(0, container.main(["serve"]))
                self.assertIn("master_key: sk-gateway-key", source.read_text(encoding="utf-8"))
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(0, container.main(["api-key"]))
                self.assertEqual("sk-gateway-key\n", output.getvalue())

    def test_a_missing_stated_host_key_stops_initialization(self) -> None:
        with tempfile.TemporaryDirectory(prefix="yr-container-") as directory:
            root = Path(directory)
            values = self._environment(root, host_key=root / "missing-key")
            with mock.patch.dict(os.environ, values, clear=True):
                with self.assertRaises(SystemExit):
                    container.main(["serve"])
            self.assertFalse(Path(values["LITELLM_CONFIG_FILE"]).exists())


if __name__ == "__main__":
    unittest.main()


class ContainerListenSocketTests(unittest.TestCase):
    """The image entrypoint owns the published port before Core starts.

    Measured 2026-12-08: disabling a managed provider removed its
    ``os.environ/`` base reference, which forces a full proxy replacement; with
    the proxy owning the only listener, nginx answered every request on
    ``/ui`` with 502 for the 25 s the new master spent importing LiteLLM.
    """

    def _environment(self, port: int, **extra: str) -> dict[str, str]:
        values = {
            "YOUNG_ROUTER_HOST_PROFILE": "gateway",
            "YOUNG_ROUTER_PROXY_BIND": "127.0.0.1",
            "LITELLM_PORT": str(port),
            container.CONTAINER_LISTEN_SOCKET_ENV: "1",
        }
        values.update(extra)
        return values

    @staticmethod
    def _free_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            return probe.getsockname()[1]

    @unittest.skipIf(os.name == "nt", "the image entrypoint is POSIX only")
    def test_the_published_port_is_held_and_listening(self) -> None:
        port = self._free_port()
        with mock.patch.dict(os.environ, self._environment(port), clear=True):
            listener = container._claim_gateway_listener()
            self.assertIsNotNone(listener)
            assert listener is not None
            try:
                self.assertEqual(("127.0.0.1", port), listener.getsockname())
                # A bound socket that was never told to listen refuses this;
                # completing the handshake is what proves the port is held.
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    pass
            finally:
                listener.close()

    def test_the_switch_is_off_unless_the_image_turns_it_on(self) -> None:
        port = self._free_port()
        with mock.patch.dict(os.environ, {"LITELLM_PORT": str(port)}, clear=True):
            self.assertIsNone(container._claim_gateway_listener())

    def test_a_supervisor_descriptor_is_not_replaced(self) -> None:
        port = self._free_port()
        environment = self._environment(port, LISTEN_FDS="1", LISTEN_PID=str(os.getpid()))
        with mock.patch.dict(os.environ, environment, clear=True):
            self.assertIsNone(container._claim_gateway_listener())

    def test_an_occupied_port_is_left_for_core_to_report(self) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as holder:
            holder.bind(("127.0.0.1", 0))
            holder.listen(8)
            port = holder.getsockname()[1]
            with mock.patch.dict(os.environ, self._environment(port), clear=True), mock.patch(
                "sys.stderr", new_callable=io.StringIO
            ) as stderr:
                self.assertIsNone(container._claim_gateway_listener())
            self.assertIn("could not hold the gateway listener", stderr.getvalue())

    @unittest.skipIf(os.name == "nt", "the image entrypoint is POSIX only")
    def test_exec_hands_the_listener_down_as_fd_three(self) -> None:
        """The Core's ``LISTEN_FDS`` contract sees this process's own pid."""

        code = r'''
import os
import socket
import sys

from young_router import container

port = int(sys.argv[1])
sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
sock.bind(("127.0.0.1", port))
sock.listen(8)
calls = []


def fake_exec(path, argv):
    calls.append((path, argv))


container.os.execv = fake_exec
container._exec_serving_core(sock, ["serve"])

assert calls == [(sys.executable, [sys.executable, "-m", "young_router.container", "serve"])], calls
assert os.environ["LISTEN_FDS"] == "1", os.environ
assert os.environ["LISTEN_PID"] == str(os.getpid()), os.environ
assert os.environ["LISTEN_FDNAMES"] == "gateway", os.environ
assert os.get_inheritable(3), "the descriptor would not survive exec"
held = socket.socket(fileno=os.dup(3))
assert held.getsockname() == ("127.0.0.1", port), held.getsockname()
held.close()
with socket.create_connection(("127.0.0.1", port), timeout=1):
    pass
print("ok")
'''
        port = self._free_port()
        completed = subprocess.run(
            [os.environ.get("LITELLM_TEST_PYTHON") or sys.executable, "-c", code, str(port)],
            cwd=Path(__file__).resolve().parent.parent,
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parent.parent)},
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(0, completed.returncode, completed.stderr)
        self.assertEqual("ok", completed.stdout.strip())
