"""A warm upstream cache still builds the picker from the current checkout."""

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

updater = importlib.import_module("stage_antigravity_proxy")


REVISION = "0123456789abcdef0123456789abcdef01234567"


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

    def test_warm_source_cache_rebuilds_the_local_picker_without_downloading_again(self) -> None:
        source = self.directory / "proxy-source"
        source.mkdir()
        (source / updater.STAGED_MARKER).write_text(json.dumps({"revision": REVISION}))
        output = self.directory / "proxy"
        with mock.patch.object(updater, "latest_revision", return_value=REVISION), \
             mock.patch.object(updater, "request_bytes") as download, mock.patch.object(updater, "_build") as build:
            self.assertEqual(updater.stage(output), 0)
        download.assert_not_called()
        build.assert_called_once_with(source.resolve(), output.resolve(), timeout=updater.DEFAULT_TIMEOUT_SECONDS)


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
