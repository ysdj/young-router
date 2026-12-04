"""The native-catalog addon is staged at the commit the build checked.

The addon is what lets Antigravity's picker leave the Enterprise Gateway's
32-placeholder ring.  A build that reused an older tree would ship the old
placeholder allocator while claiming to have checked upstream, so the staged
marker and the check result must move together.  These tests hold that
boundary with the network and npm substituted.
"""

from __future__ import annotations

import importlib
import io
import json
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

updater = importlib.import_module("update_antigravity_add_model")


REVISION = "0123456789abcdef0123456789abcdef01234567"
OTHER = "89abcdef0123456789abcdef0123456789abcdef"


def tar_with(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, payload in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


class StagedRevisionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = Path(tempfile.mkdtemp(prefix="young-router-agaddon-test-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.directory, ignore_errors=True))

    def marker(self, revision: str | None, *, valid_files: bool = True) -> None:
        (self.directory / "scripts").mkdir(parents=True, exist_ok=True)
        (self.directory / "scripts/deploy.mjs").write_text("// staged\n", encoding="utf-8")
        if valid_files:
            for name in updater.REQUIRED_FILES:
                if name.startswith("node_modules/"):
                    continue
                path = self.directory / name
                if path == self.directory / "scripts/deploy.mjs":
                    continue
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("{}\n", encoding="utf-8")
        if revision is not None:
            (self.directory / updater.STAGED_MARKER).write_text(
                json.dumps({"revision": revision}), encoding="utf-8"
            )

    def test_an_equal_staged_revision_is_current(self) -> None:
        self.marker(REVISION)
        with mock.patch.object(updater, "latest_revision", return_value=REVISION):
            self.assertEqual(updater.check_update_latest_version(self.directory), 0)

    def test_a_moved_upstream_is_not_current(self) -> None:
        self.marker(REVISION)
        with mock.patch.object(updater, "latest_revision", return_value=OTHER):
            self.assertEqual(updater.check_update_latest_version(self.directory), 3)

    def test_a_missing_staged_tree_is_not_current(self) -> None:
        with mock.patch.object(updater, "latest_revision", return_value=REVISION):
            self.assertEqual(updater.check_update_latest_version(self.directory), 3)

    def test_an_unreachable_upstream_is_a_failure_not_current(self) -> None:
        self.marker(REVISION)
        with mock.patch.object(
            updater,
            "latest_revision",
            side_effect=updater.UpdateError("offline"),
        ):
            self.assertEqual(updater.check_update_latest_version(self.directory), 4)

    def test_a_marker_without_a_full_commit_is_not_reused(self) -> None:
        self.marker("main")
        with mock.patch.object(updater, "latest_revision", return_value=REVISION):
            self.assertEqual(updater.check_update_latest_version(self.directory), 3)


class ArchiveTests(unittest.TestCase):
    def test_the_single_top_level_directory_is_stripped(self) -> None:
        destination = Path(tempfile.mkdtemp(prefix="young-router-agaddon-extract-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(destination, ignore_errors=True))
        updater._safe_extract(
            tar_with({"repo-main/README.md": b"hello", "repo-main/src/a.ts": b"x"}),
            destination,
        )
        self.assertEqual((destination / "README.md").read_bytes(), b"hello")
        self.assertEqual((destination / "src/a.ts").read_bytes(), b"x")

    def test_a_traversing_member_is_refused(self) -> None:
        destination = Path(tempfile.mkdtemp(prefix="young-router-agaddon-extract-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(destination, ignore_errors=True))
        with self.assertRaises(updater.UpdateError):
            updater._safe_extract(tar_with({"repo-main/../escape": b"x"}), destination)
        self.assertFalse((destination.parent / "escape").exists())


if __name__ == "__main__":
    unittest.main()
