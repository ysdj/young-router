"""Run one browser test in its own process group and temporary profile."""

import os
from pathlib import Path
import signal
import subprocess
import tempfile


def run_browser_driver(driver: Path, *args: str, timeout: float) -> subprocess.CompletedProcess[str]:
    command = ["node", str(driver), *args]
    with tempfile.TemporaryDirectory(prefix="yr-page-test-") as profile:
        with subprocess.Popen(
            command,
            cwd=driver.parents[1],
            env={**os.environ, "YR_TEST_CHROME_PROFILE": profile},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=os.name == "posix",
        ) as process:
            try:
                stdout, stderr = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                # Killing only Node leaves Chrome and any modal dialog behind.
                if os.name == "posix":
                    os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
                raise
            return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
