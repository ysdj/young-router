#!/usr/bin/env python3
"""Stage the Antigravity native-model addon at its latest upstream revision.

The standalone Antigravity App gives the Enterprise Gateway catalog 32
placeholder slots.  ``vahapogut/antigravity-add-model`` takes a different
route: it injects saved models into the App's native model catalog with
``MODEL_PLACEHOLDER_M*`` ids, which are not part of that 32-slot gateway ring.
Young Router stages the addon so it can offer that native catalog without a
hand-maintained copy of the upstream code.

Every artifact build asks the upstream default branch for its current commit
before staging.  The branch is the upstream's shipping line; its only release
tags predate the current App layouts.  A staged tree is reused only when the
recorded commit is the one the lookup just resolved.  An unreachable upstream
is a build failure, never "current".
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

#: Files the runtime driver and the installer actually read.  A tree missing
#: any of them is not a complete staged addon and must not be reused.
REQUIRED_FILES = (
    "package.json",
    "package-lock.json",
    "scripts/deploy.mjs",
    "scripts/desktop-service.mjs",
    "scripts/runtime-patch.mjs",
    "scripts/language-server-binary-patch.mjs",
    "dist/customPreload.js",
    "dist/standaloneService.js",
    "node_modules/@electron/asar/package.json",
    "node_modules/typescript/package.json",
)

#: Build inputs required before `npm run build` can produce the files above.
SOURCE_FILES = (
    "package.json",
    "package-lock.json",
    "scripts/deploy.mjs",
    "scripts/desktop-service.mjs",
    "scripts/runtime-patch.mjs",
    "scripts/language-server-binary-patch.mjs",
    "src/customPreload.ts",
    "src/modelIdentity.ts",
)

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


def _require_files(root: Path, names: tuple[str, ...], label: str) -> None:
    missing = [name for name in names if not (root / name).is_file()]
    if missing:
        raise UpdateError(f"The {label} is missing: {', '.join(missing)}")


def _run(command: list[str], cwd: Path, *, timeout: int) -> None:
    result = subprocess.run(
        command,
        cwd=cwd,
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


def _stage(source: Path, output: Path, revision: str, *, timeout: int) -> None:
    _require_files(source, SOURCE_FILES, "upstream checkout")
    npm = shutil.which("npm")
    if not npm:
        raise UpdateError("npm is required to build the antigravity-add-model addon")
    _run([npm, "ci", "--ignore-scripts", "--no-audit", "--no-fund"], source, timeout=timeout * 2)
    _run([npm, "run", "build"], source, timeout=timeout * 2)
    _require_files(source, REQUIRED_FILES, "built addon")

    output.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=output.name + ".", dir=output.parent))
    try:
        # The installer and the owned Node service need these trees at run
        # time.  Source, tests and the optional web gateway do not.
        for name in ("dist", "scripts", "node_modules"):
            shutil.copytree(source / name, staging / name, symlinks=False)
        for name in ("package.json", "package-lock.json", "LICENSE", "README.md", "CHANGELOG.md"):
            if (source / name).is_file():
                shutil.copy2(source / name, staging / name)
        for name in ("docs", "src"):
            if (source / name).is_dir():
                shutil.copytree(source / name, staging / name, symlinks=False)
        version = ""
        try:
            version = str(json.loads((source / "package.json").read_text(encoding="utf-8")).get("version") or "")
        except (OSError, UnicodeError, json.JSONDecodeError):
            pass
        (staging / STAGED_MARKER).write_text(
            json.dumps(
                {
                    "repository": REPOSITORY,
                    "ref": _env(REF_ENV, DEFAULT_REF),
                    "revision": revision,
                    "version": version,
                },
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
        _require_files(staging, REQUIRED_FILES, "staged addon")
        if output.exists():
            shutil.rmtree(output)
        staging.rename(output)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def check_update_latest_version(
    output: Path,
    *,
    repository: str = REPOSITORY,
    ref: str = DEFAULT_REF,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> int:
    """Return 0 when the staged addon is current, 3 when it moved, 4 on no answer."""

    try:
        revision = latest_revision(repository, ref, timeout=timeout)
    except (UpdateError, OSError, subprocess.SubprocessError) as exc:
        print(f"[update_antigravity_add_model] {exc}", file=sys.stderr)
        return 4
    current = _staged_revision(output)
    if current == revision:
        print(f"[update_antigravity_add_model] current: {revision}")
        return 0
    print(
        f"[update_antigravity_add_model] moved: staged {current or 'nothing'}, upstream {revision}"
    )
    return 3


def update(output: Path, *, check: bool = False, timeout: int = DEFAULT_TIMEOUT_SECONDS) -> int:
    repository = _env(REPOSITORY_ENV, REPOSITORY)
    ref = _env(REF_ENV, DEFAULT_REF)
    if check:
        return check_update_latest_version(output, repository=repository, ref=ref, timeout=timeout)
    try:
        revision = latest_revision(repository, ref, timeout=timeout)
    except (UpdateError, OSError, subprocess.SubprocessError) as exc:
        print(f"[update_antigravity_add_model] {exc}", file=sys.stderr)
        return 4
    current = _staged_revision(output)

    if current == revision:
        try:
            _require_files(output, REQUIRED_FILES, "staged addon")
        except UpdateError:
            pass
        else:
            print(f"[update_antigravity_add_model] reusing {revision}")
            return 0

    try:
        raw = request_bytes(_archive_url(revision), timeout=timeout, user_agent=USER_AGENT)
    except (UpdateError, OSError, TimeoutError) as exc:
        print(f"[update_antigravity_add_model] {exc}", file=sys.stderr)
        return 4
    work = Path(tempfile.mkdtemp(prefix="antigravity-add-model-"))
    try:
        _safe_extract(raw, work)
        _stage(work, output, revision, timeout=timeout)
    except (UpdateError, OSError, subprocess.SubprocessError, tarfile.TarError) as exc:
        print(f"[update_antigravity_add_model] {exc}", file=sys.stderr)
        return 1
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print(f"[update_antigravity_add_model] staged {revision}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path, help="staged addon directory")
    parser.add_argument("--check", action="store_true", help="only compare the staged revision with upstream")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SECONDS)
    arguments = parser.parse_args(argv)
    return update(arguments.output.expanduser(), check=arguments.check, timeout=arguments.timeout)


if __name__ == "__main__":
    raise SystemExit(main())
