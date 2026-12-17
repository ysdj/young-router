from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from young_router.startup_diagnostics import startup_failure

ROOT = Path(__file__).resolve().parents[1]
STAMP = "[2026-01-01T12:00:00.123Z] "
TRACE = (
    STAMP + "ERROR:    Traceback (most recent call last):\n"
    + STAMP + '  File "/private/app/proxy_server.py", line 14, in get_config\n'
    + STAMP + '  File "/private/app/card_resolver.py", line 229, in <module>\n'
    + STAMP + "    class Resolver(_SdkCardResolver):\n"
    + STAMP + "TypeError: NoneType takes no arguments\n"
    + STAMP + "ERROR:    Application startup failed. Exiting.\n"
)
ABORT = STAMP + "ERROR:    Child process [42] failed to start, stopping the parent process.\n"


class StartupDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.log = Path(temp.name) / "server.log"

    def test_only_current_attempt_after_multibyte_output(self):
        self.log.write_text("上次启动\n" + TRACE + ABORT, encoding="utf-8")
        offset = self.log.stat().st_size
        self.assertEqual(startup_failure(self.log, offset, 3), "exit 3")
        self.assertEqual(startup_failure(self.log, offset, None), "timeout")
        with self.log.open("a") as stream:
            stream.write("ModuleNotFoundError: No module named 'example.sdk'\n")
        self.assertEqual(startup_failure(self.log, offset, 1), "ModuleNotFoundError: example.sdk")

    def test_log_truncated_by_rotation_and_missing_file(self):
        self.assertEqual(startup_failure(self.log, 0, -9), "exit -9")
        self.log.write_text(TRACE + ABORT)
        self.assertEqual(startup_failure(self.log, 10000, 3),
                         "TypeError: NoneType takes no arguments (card_resolver.py:229)")

    def test_does_not_pass_through_configuration_or_request_data(self):
        self.log.write_text('  File "C:\\private\\example.py", line 12, in start\n'
                            '    load("sensitive")\nValueError: sensitive\n'
                            'litellm_route_trace {"message": "OtherError: sensitive"}\n')
        self.assertEqual(startup_failure(self.log, 0, 1), "ValueError (example.py:12)")

    @unittest.skipUnless(os.name == "posix", "macOS launcher")
    def test_launcher_ignores_old_failure_and_waits_for_supervisor(self):
        self.log.write_text(TRACE + ABORT)
        result = subprocess.run(
            ["/bin/bash", "-c", '''
                set -eu
                APP_PROCESSES="$PWD/scripts/app-processes.sh"
                source scripts/startup-diagnostics.sh
                startup_log_begin
                NEXT_STARTUP_CHECK=0
                if startup_log_check poll; then exit 11; fi
                printf '%s' "$TRACE" >> "$STARTUP_LOG"
                NEXT_STARTUP_CHECK=0
                if startup_log_check poll; then exit 12; fi
                printf '%s' "$ABORT" >> "$STARTUP_LOG"
                NEXT_STARTUP_CHECK=0
                startup_log_check poll
            '''], cwd=ROOT, capture_output=True, text=True, timeout=10,
            env={"PATH": os.environ["PATH"], "YOUNG_ROUTER_HOME": str(self.log.parent),
                 "TRACE": TRACE, "ABORT": ABORT},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr.count("card_resolver.py:229"), 1)
        self.assertIn("supervisor aborted", result.stderr)
        self.assertNotIn("/private/app/", result.stderr)
        self.assertIn(str(self.log), result.stderr)
