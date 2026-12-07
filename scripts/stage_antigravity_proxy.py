#!/usr/bin/env python3
"""Build the standalone Antigravity proxy. The official Antigravity app is not a build input.

Cache the unmodified upstream source and npm toolchain by commit. Compile the
service with this checkout's native picker on every build, so changing local
routing code never requires invalidating or editing a staging cache by hand.
"""

from __future__ import annotations

import argparse
import io
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import os

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from update_common import UpdateError, request_bytes


REPOSITORY = "https://github.com/vahapogut/antigravity-add-model.git"
DEFAULT_REF = "main"
DEFAULT_TIMEOUT_SECONDS = 300
USER_AGENT = "Young-Router/antigravity-add-model-build"
STAGED_MARKER = "young-router-staged-upstream.json"
REVISION_ENV = "ANTIGRAVITY_ADD_MODEL_REVISION"
REPOSITORY_ENV = "ANTIGRAVITY_ADD_MODEL_SOURCE_URL"
ARCHIVE_ENV = "ANTIGRAVITY_ADD_MODEL_ARCHIVE_URL"
REF_ENV = "ANTIGRAVITY_ADD_MODEL_REF"

PICKER_SOURCE = _SCRIPT_DIR / "antigravity_proxy"

REVISION_PATTERN = re.compile(r"^[0-9a-f]{40}$")


def _env(name: str, default: str) -> str:
    value = os.environ.get(name, "").strip()
    return value or default


def latest_revision(repository: str = REPOSITORY, ref: str = DEFAULT_REF, *, timeout: int = DEFAULT_TIMEOUT_SECONDS) -> str:
    """Resolve the current commit of ``ref`` without using the GitHub API.

    The API is rate limited per address; ``git ls-remote`` is the same remote
    the stager downloads and has no such budget.  The answer is the commit,
    not the branch name: a branch can move between the check and the download.
    """

    configured = os.environ.get(REVISION_ENV, "").strip()
    if configured:
        if not REVISION_PATTERN.fullmatch(configured):
            raise UpdateError(f"{REVISION_ENV} is not a full git commit")
        return configured
    result = subprocess.run(
        ["git", "ls-remote", "--heads", repository, f"refs/heads/{ref}"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise UpdateError(
            "Could not list the antigravity-add-model upstream: "
            + (detail[-1] if detail else f"git exited {result.returncode}")
        )
    for line in result.stdout.splitlines():
        revision, _, reference = line.partition("\t")
        if reference.strip() == f"refs/heads/{ref}" and REVISION_PATTERN.fullmatch(revision.strip()):
            return revision.strip()
    raise UpdateError(f"antigravity-add-model has no commit on refs/heads/{ref}")


def _archive_url(revision: str) -> str:
    configured = os.environ.get(ARCHIVE_ENV, "").strip()
    if configured:
        return configured
    return f"https://codeload.github.com/vahapogut/antigravity-add-model/tar.gz/{revision}"


def _staged_revision(output: Path) -> str:
    try:
        document = json.loads((output / STAGED_MARKER).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return ""
    revision = document.get("revision") if isinstance(document, dict) else None
    return revision if isinstance(revision, str) and REVISION_PATTERN.fullmatch(revision) else ""


def _safe_extract(raw: bytes, destination: Path) -> None:
    """Extract one GitHub tarball, stripping its single top-level directory.

    The archive is third-party input.  Members are written only as regular
    files below ``destination``; links, devices and names that traverse or
    escape are refused rather than handed to ``extractall``.
    """

    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
        members = archive.getmembers()
        prefixes: set[str] = set()
        for member in members:
            parts = PurePosixPath(member.name).parts
            if not parts:
                continue
            if member.name.startswith("/") or ".." in parts:
                raise UpdateError("The upstream archive contains an unsafe path")
            if len(parts) > 1:
                prefixes.add(parts[0])
            if not (member.isfile() or member.isdir()):
                raise UpdateError("The upstream archive contains a non-file entry")
        if len(prefixes) != 1:
            raise UpdateError("The upstream archive does not have one top-level directory")
        prefix = next(iter(prefixes))
        for member in members:
            parts = PurePosixPath(member.name).parts
            if not parts or parts[0] != prefix:
                continue
            relative = PurePosixPath(*parts[1:])
            if not relative.parts:
                continue
            target = destination.joinpath(*relative.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            source = archive.extractfile(member)
            if source is None:
                raise UpdateError("The upstream archive contains an unreadable file")
            target.write_bytes(source.read())


def _run(command: list[str], cwd: Path, *, timeout: int, env: dict[str, str] | None = None) -> None:
    result = subprocess.run(
        command,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
        check=False,
    )
    if result.returncode != 0:
        details = (result.stderr or result.stdout).strip()[-4000:]
        raise UpdateError(
            f"{' '.join(command[:2])} failed"
            + (f": {details}" if details else "")
        )


def _prepare_source(cache: Path, revision: str, *, timeout: int) -> None:
    if _staged_revision(cache) == revision:
        return
    npm = shutil.which("npm")
    if not npm:
        raise UpdateError("npm is required to build the Antigravity proxy")
    raw = request_bytes(_archive_url(revision), timeout=timeout, user_agent=USER_AGENT)
    with tempfile.TemporaryDirectory(prefix="antigravity-upstream-", dir=cache.parent) as temp:
        source = Path(temp) / "source"
        source.mkdir()
        _safe_extract(raw, source)
        _run([npm, "ci", "--ignore-scripts", "--no-audit", "--no-fund"], source, timeout=timeout * 2)
        (source / STAGED_MARKER).write_text(json.dumps({"revision": revision}), encoding="utf-8")
        if cache.exists():
            shutil.rmtree(cache)
        source.rename(cache)


def _build(source: Path, output: Path, *, timeout: int) -> None:
    with tempfile.TemporaryDirectory(prefix="compile-", dir=source) as temp:
        work = Path(temp)
        shutil.copytree(source / "src", work / "src")
        shutil.copy2(PICKER_SOURCE / "nativePicker.ts", work / "src/proxy/nativePicker.ts")
        # Apply only to the temporary upstream proxy source, never to a client or a cache hit.
        _run(["git", "apply", str(PICKER_SOURCE / "upstream.diff")], work, timeout=timeout,
             env={**os.environ, "GIT_CEILING_DIRECTORIES": str(source)})
        # The two preloads are the standalone service's browser management assets;
        # upstream reads their compiled JS at startup. No Electron installer is needed.
        config = {"extends": "../tsconfig.json", "compilerOptions": {
            "rootDir": "src", "outDir": "runtime/dist", "declaration": False,
            "declarationMap": False, "sourceMap": False,
        }, "include": ["src/types.d.ts"], "files": ["src/standaloneService.ts", "src/customPreload.ts", "src/contextUsagePreload.ts"]}
        (work / "tsconfig.json").write_text(json.dumps(config), encoding="utf-8")
        _run(["node", str(source / "node_modules/typescript/bin/tsc"), "-p", "tsconfig.json"], work, timeout=timeout)
        runtime = work / "runtime"
        (runtime / "scripts").mkdir()
        shutil.copy2(source / "scripts/desktop-service.mjs", runtime / "scripts")
        shutil.copytree(source / "node_modules/electron-log", runtime / "node_modules/electron-log")
        shutil.copy2(source / "LICENSE", runtime / "LICENSE")
        (runtime / "package.json").write_text('{"private":true,"type":"commonjs"}\n', encoding="utf-8")
        if output.exists():
            shutil.rmtree(output)
        runtime.rename(output)


def stage(output: Path, *, timeout: int = DEFAULT_TIMEOUT_SECONDS) -> int:
    output = output.resolve()
    cache = output.with_name(output.name + "-source")
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        revision = latest_revision(_env(REPOSITORY_ENV, REPOSITORY), _env(REF_ENV, DEFAULT_REF), timeout=timeout)
        _prepare_source(cache, revision, timeout=timeout)
        _build(cache, output, timeout=timeout)
    except (UpdateError, OSError, subprocess.SubprocessError, tarfile.TarError) as exc:
        print(f"[stage_antigravity_proxy] {exc}", file=sys.stderr)
        return 1
    print(f"[stage_antigravity_proxy] built standalone service from {revision}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path, help="standalone proxy runtime directory")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SECONDS)
    arguments = parser.parse_args(argv)
    return stage(arguments.output.expanduser(), timeout=arguments.timeout)


if __name__ == "__main__":
    raise SystemExit(main())
