from __future__ import annotations

import json
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(sys.platform == "darwin", "requires macOS plutil and rsync")
class BuildRestartTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.app = self.root / "Installed Router.app"
        self.core = self.app / "Contents/Resources/Core"
        self.script = self.root / "scripts/dev-loop-macos.sh"
        self.script.parent.mkdir()
        shutil.copy2(ROOT / "scripts/dev-loop-macos.sh", self.script)
        restart = self.script.with_name("restart-app.sh")
        restart.write_text('#!/bin/bash\necho restart >> "$PWD/events"\nexit "${RESTART_RESULT:-0}"\n')
        restart.chmod(0o755)
        for relative in ("young_router", "rn/packages/shared/src", "rn/apps/web/dist", "rn/apps/macos/macos"):
            (self.root / relative).mkdir(parents=True)
        (self.core / "young_router/adapters/modelprint").mkdir(parents=True)
        sdk = self.core / "runtime/site-packages/a2a/client"
        sdk.mkdir(parents=True)
        (sdk / "__init__.py").touch()
        for relative in ("bin/vision_ocr", "runtime/bin/python", "runtime/bin/litellm", "runtime/bin/node",
                         "runtime/bin/bun", "runtime/python/bin/python3.12", "../../MacOS/YoungRouter"):
            executable = self.core / relative
            executable.parent.mkdir(parents=True, exist_ok=True)
            executable.touch(mode=0o755)
        (self.app / "Contents/Info.plist").write_text('{"YoungRouterReleaseChannel":"dev"}')
        (self.root / "LITELLM_VERSION").write_text("1.0.0\n")
        shutil.copy2(self.root / "LITELLM_VERSION", self.core / "runtime/LITELLM_VERSION")
        (self.root / "sitecustomize.py").touch()
        (self.root / "young_router/example.py").write_text("value = 1\n")
        (self.core.parent / "main.jsbundle").touch()
        for name in ("index.html", "editor.html", "bundle.abc.js"):
            (self.root / "rn/apps/web/dist" / name).write_text("web")

    def run_loop(self, expected: int = 0, **env: str) -> None:
        result = subprocess.run(
            ["/bin/bash", str(self.script), "--buildrestart"], cwd=self.root,
            env={**os.environ, "YOUNG_ROUTER_INSTALL_APP": str(self.app), **env},
            text=True, capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)

    def test_changed_and_unchanged_runs_each_restart_once(self) -> None:
        self.run_loop()
        self.assertEqual((self.core / "young_router/example.py").read_text(), "value = 1\n")
        self.assertTrue((self.core / "young_router/adapters/modelprint").is_dir())
        self.assertEqual((self.core / "web/index.html").read_text(), "web")
        self.run_loop()
        self.assertEqual((self.root / "events").read_text().splitlines(), ["restart", "restart"])
        self.run_loop(1, RESTART_RESULT="1")  # failed restart is not a deploy request

    def test_matching_release_without_config_loader_dependency_requires_full_build(self) -> None:
        (self.core / "runtime/site-packages/a2a/client/__init__.py").unlink()
        self.run_loop(78)
        self.assertFalse((self.root / "events").exists())
        self.assertFalse((self.core / "young_router/example.py").exists())

    def test_runtime_or_native_mismatch_refuses_before_writing(self) -> None:
        (self.core / "runtime/LITELLM_VERSION").write_text("0.9.0\n")
        self.run_loop(78)
        shutil.copy2(self.root / "LITELLM_VERSION", self.core / "runtime/LITELLM_VERSION")
        (self.root / "rn/apps/macos/macos/Host.swift").touch()
        os.utime(self.app / "Contents/MacOS/YoungRouter", (1, 1))
        self.run_loop(78)
        self.assertFalse((self.core / "young_router/example.py").exists())
        self.assertFalse((self.root / "events").exists())


class ReactNativeReleaseTests(unittest.TestCase):
    def read_release_build_script(self) -> str:
        return (ROOT / "scripts" / "build-and-install-macos.sh").read_text(
            encoding="utf-8"
        )

    def test_install_failure_restores_the_previous_app(self) -> None:
        script = self.read_release_build_script()
        wrapper = script.index('wait_static_checks() {')
        cleanup = script.index('cleanup() {')
        assertions = script.index('mv "$RETIRED_HOST" "$HOST_EXECUTABLE"', cleanup)
        app_restore = script.index(
            'if [[ "$INSTALL_COMPLETE" != "1" && "$PREVIOUS_APP_MOVED" == "1"',
            assertions,
        )
        cleanup_ends = script.index('trap cleanup EXIT', app_restore)
        self.assertNotIn('return', script[assertions:cleanup_ends])
        self.assertIn('mv "$PREVIOUS_APP" "$DESTINATION" || true', script[app_restore:cleanup_ends])
        self.assertIn('mv "$DESTINATION" "$FAILED_APP" || true', script[app_restore:cleanup_ends])
        self.assertLess(assertions, app_restore)

    def test_macos_core_pruning_keeps_litellm_proxy_mcp_imports(self) -> None:
        prune_module = runpy.run_path(str(ROOT / "scripts" / "prune-macos-core.py"))
        with tempfile.TemporaryDirectory() as temporary_directory:
            core = Path(temporary_directory) / "Core"
            site_packages = core / "runtime" / "site-packages"
            (site_packages / "litellm").mkdir(parents=True)
            (site_packages / "mcp").mkdir()
            (site_packages / "mcp" / "types.py").write_text("# runtime import\n", encoding="utf-8")
            (site_packages / "mcp_types").mkdir()
            (site_packages / "mcp_types" / "__init__.py").write_text("", encoding="utf-8")
            (site_packages / "mcp-2.3.0.dist-info").mkdir()
            (site_packages / "mcp-types-2.3.0.dist-info").mkdir()
            (core / "runtime" / "python").mkdir(parents=True)

            prune_module["prune_core"](core)

            self.assertTrue((site_packages / "mcp" / "types.py").is_file())
            self.assertTrue((site_packages / "mcp_types" / "__init__.py").is_file())
            self.assertTrue((site_packages / "mcp-2.3.0.dist-info").is_dir())
            self.assertTrue((site_packages / "mcp-types-2.3.0.dist-info").is_dir())

    def test_macos_core_pruning_drops_windows_magpie_and_optional_gateway(self) -> None:
        prune_module = runpy.run_path(str(ROOT / "scripts" / "prune-macos-core.py"))
        with tempfile.TemporaryDirectory() as temporary_directory:
            core = Path(temporary_directory) / "Core"
            our_free_model = core / "young_router" / "adapters" / "our-free-model"
            magpie = our_free_model / "vendor" / "magpie"
            engine_parts = our_free_model / "src" / "engine-parts"
            site = core / "runtime" / "site-packages"
            removed = (
                magpie / "bin" / "magpie-win32-x64.exe",
                engine_parts / "win32-x64.000.part",
                site / "bin" / "litellm-gateway",
            )
            kept = (
                magpie / "engine.json",
                magpie / "bin" / "magpie-darwin-arm64",
                engine_parts / "darwin-arm64.000.part",
                site / "litellm" / "rust_bridge" / "_native.abi3.so",
                core / "runtime" / "bin" / "litellm",
            )
            for path in removed + kept:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"payload")

            prune_module["prune_core"](core)

            for path in removed:
                self.assertFalse(path.exists(), path)
            for path in kept:
                self.assertEqual(path.read_bytes(), b"payload", path)

    def test_windows_core_pruning_keeps_the_python_proxy_and_native_extension(self) -> None:
        prune_module = runpy.run_path(str(ROOT / "scripts" / "prune-windows-core.py"))
        with tempfile.TemporaryDirectory() as temporary_directory:
            core = Path(temporary_directory) / "Core"
            runtime = core / "runtime" / "bin"
            site = runtime / "Lib" / "site-packages"
            gateway = site / "bin" / "litellm-gateway.exe"
            kept = (
                runtime / "litellm.cmd",
                site / "litellm" / "rust_bridge" / "_native.pyd",
                core / "young_router" / "adapters" / "our-free-model" / "src" / "engine-parts" / "win32-x64.000.part",
            )
            for path in (gateway, *kept):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"payload")

            prune_module["prune_core"](core)

            self.assertFalse(gateway.exists())
            for path in kept:
                self.assertEqual(path.read_bytes(), b"payload", path)

    def test_the_windows_core_pruner_drops_a_staged_checkouts_git_data(self) -> None:
        # A staging cache written before the stagers learned to publish a
        # payload without ``.git`` is still reused -- the reuse rule matches the
        # recorded version and files, not the absence of a repository.  A
        # 65 MB packfile rode into the MSIX that way and was re-packed on every
        # build, so the pruner is what keeps it out of the shipped Core.
        prune_module = runpy.run_path(str(ROOT / "scripts" / "prune-windows-core.py"))
        with tempfile.TemporaryDirectory() as temporary_directory:
            core = Path(temporary_directory) / "Core"
            adapters = core / "young_router" / "adapters"
            repository = adapters / "our-free-model" / ".git" / "objects" / "pack"
            repository.mkdir(parents=True)
            (repository / "pack-abc.pack").write_bytes(b"p" * 32)
            (adapters / "our-free-model" / "package.json").write_text("{}", encoding="utf-8")
            nested = adapters / "dsh-vision-router" / "vendor" / "dep" / ".git"
            nested.mkdir(parents=True)
            (nested / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

            prune_module["prune_core"](core)

            self.assertFalse((adapters / "our-free-model" / ".git").exists())
            self.assertFalse((adapters / "dsh-vision-router" / "vendor" / "dep" / ".git").exists())
            self.assertTrue((adapters / "our-free-model" / "package.json").is_file())
            self.assertTrue((adapters / "dsh-vision-router" / "vendor" / "dep").is_dir())

    def test_local_test_gate_never_installs_and_explicit_install_restarts_live_app(self) -> None:
        test_script = (ROOT / "scripts" / "test.sh").read_text(encoding="utf-8")
        installer = (ROOT / "scripts" / "build-and-install-macos.sh").read_text(
            encoding="utf-8"
        )

        self.assertNotIn("YOUNG_ROUTER_AUTO_BUILD", test_script)
        self.assertNotIn("build-and-install-macos.sh", test_script)
        self.assertIn("YOUNG_ROUTER_MACOS_OUTPUT", installer)
        self.assertIn("/Applications/Young Router.app", installer)
        self.assertIn("codesign --verify --deep --strict", installer)
        self.assertIn(".YoungRouter.previous", installer)
        self.assertIn('INSTALL_COMPLETE=1', installer)
        self.assertIn('RESTART_ARMED=0', installer)
        self.assertIn('RESTART_ARMED=1', installer)
        self.assertIn('[[ -n "$(installed_pids)" ]] || open -g -a "$DESTINATION"', installer)
        self.assertNotIn("open -n", installer)
        self.assertNotIn('tell application id "young.router.app" to quit', installer)
        self.assertIn("stop_installed_app", installer)
        # One stop policy for the whole repository: the installer hands the pids
        # it captured to the same helper a restart calls, and keeps no signal
        # ladder of its own -- a polite pass before the kill only postponed the
        # replacement, because the listener is free the moment those processes
        # die.
        self.assertIn('"$APP_PROCESSES" stop $bundle_pids', installer)
        self.assertIn("scripts/app-processes.sh", installer)
        self.assertNotIn("pids_are_alive", installer)
        self.assertNotIn("pid_is_alive", installer)
        self.assertNotIn('kill -TERM "$pid"', installer)
        self.assertIn('"$APP_PROCESSES" tree "$DESTINATION"', installer)
        self.assertIn('"$APP_PROCESSES" hosts "$DESTINATION"', installer)
        self.assertIn('START_TIMEOUT_SECONDS="${YOUNG_ROUTER_START_TIMEOUT_SECONDS:-10}"', installer)
        self.assertIn('STOP_TIMEOUT_SECONDS="${YOUNG_ROUTER_STOP_TIMEOUT_SECONDS:-20}"', installer)
        self.assertNotIn("STOP_GRACE_POLLS", installer)
        self.assertNotIn("STOP_DRAIN_SECONDS", installer)
        self.assertIn('LAUNCH_RETRY_SECONDS=1', installer)
        self.assertNotIn("preserved_proxy_port", installer)
        self.assertNotIn("refuse_running_install", installer)
        build_replacement = installer.index('YOUNG_ROUTER_MACOS_OUTPUT="$STAGE_ROOT/Young Router.app"')
        # The kill itself lives in the helper the two entry points share, so the
        # installer only has to prove it delegates; the replacement it starts is
        # the one named above.
        self.assertIn('"$APP_PROCESSES" stop $bundle_pids', installer)
        self.assertIn('start_installed_app "$OLD_PIDS"', installer)
        self.assertNotIn('open "$DESTINATION"', installer)
        self.assertIn('curl --fail --silent --show-error --max-time 1', installer)
        self.assertIn('health/liveliness', installer)
        self.assertIn(' -m young_router.proxy.macos_proxy ', installer)
        self.assertIn('global_deadline=$((SECONDS + PROXY_READY_TIMEOUT_SECONDS))', installer)
        self.assertIn('restore_previous_app', installer)
        self.assertIn("copy_bundle()", installer)
        self.assertIn('ditto --rsrc --extattr --acl "$source" "$destination"', installer)
        self.assertIn('copy_bundle "$STAGED_APP" "$INSTALL_STAGE"', installer)
        self.assertIn('codesign --verify --deep --strict --verbose=2 "$INSTALL_STAGE"', installer)
        self.assertIn('open -g -a "$DESTINATION" >/dev/null 2>&1 || true', installer)
        self.assertIn('if [[ -z "$candidate_pid" && $SECONDS -ge $next_launch_at ]]; then', installer)
        self.assertIn('start_installed_app "$OLD_PIDS"', installer)
        self.assertNotIn('sleep 1', installer)
        self.assertIn('INSTALLED_RUNTIME="$DESTINATION/Contents/Resources/Core/runtime"', installer)
        self.assertIn('export YOUNG_ROUTER_CORE_RUNTIME_SOURCE="$INSTALLED_RUNTIME"', installer)
        self.assertIn('"$INSTALLED_RUNTIME/LITELLM_VERSION"', installer)
        self.assertIn("/Applications/Young Router.app/Contents/Resources/Core/runtime/bin/python}", test_script)
        self.assertIn("export PYTHONDONTWRITEBYTECODE=1", test_script)

        staged_copy = installer.index('copy_bundle "$STAGED_APP" "$INSTALL_STAGE"')
        select_installed_runtime = installer.index(
            'export YOUNG_ROUTER_CORE_RUNTIME_SOURCE="$INSTALLED_RUNTIME"'
        )
        replace_previous = installer.index('mv "$DESTINATION" "$PREVIOUS_APP"')
        install_replacement = installer.index('if ! mv "$INSTALL_STAGE" "$DESTINATION"; then')
        capture_old_pids = installer.index('OLD_PIDS="$(bundle_processes)"')
        stop_after_replace = installer.rindex('if ! stop_installed_app "$OLD_PIDS"; then')
        verify_install_stage = installer.index(
            'codesign --verify --deep --strict --verbose=2 "$INSTALL_STAGE"'
        )
        arm_restart = installer.index("RESTART_ARMED=1")
        start_replacement = installer.rindex('if ! start_installed_app "$OLD_PIDS"; then')
        delete_previous = installer.rindex('rm -rf "$PREVIOUS_APP"')
        mark_complete = installer.rindex("INSTALL_COMPLETE=1")
        native_build = installer.index("node scripts/bootstrap-rnmacos-085.mjs")
        self.assertLess(select_installed_runtime, native_build)
        self.assertLess(select_installed_runtime, replace_previous)
        self.assertLess(staged_copy, replace_previous)
        self.assertLess(verify_install_stage, replace_previous)
        self.assertLess(capture_old_pids, replace_previous)
        self.assertLess(replace_previous, install_replacement)
        self.assertLess(arm_restart, install_replacement)
        self.assertLess(arm_restart, stop_after_replace)
        self.assertLess(stop_after_replace, start_replacement)
        self.assertIn('if ! stop_installed_app "$OLD_PIDS"; then', installer)
        # The old bundle is renamed before its processes stop, so a second
        # discovery by the installed path finds nothing.
        self.assertNotIn('REMAINING_OLD_PIDS="$(bundle_processes)"', installer)
        self.assertIn("restore_previous_app", installer)
        self.assertLess(start_replacement, delete_previous)
        self.assertLess(delete_previous, mark_complete)
        self.assertNotIn('( rm -rf "$retired_app" ) &', installer)

    def test_repeat_builds_reuse_only_what_their_inputs_pin(self) -> None:
        script = (ROOT / "scripts" / "build-and-install-macos.sh").read_text(
            encoding="utf-8"
        )

        # The startup smoke's bytecode cache now survives a build, so its key is
        # exactly what a stale entry could have come from: the assembled sources
        # the smokes import and the release the bundled runtime was pinned to. A
        # changed key is a directory holding nothing.
        self.assertIn(
            'PYCACHE_SMOKE_ROOT="${YOUNG_ROUTER_SMOKE_PYCACHE:-$STAGING_CACHE/pycache-smoke}"',
            script,
        )
        self.assertIn('(root / "runtime" / "LITELLM_VERSION").read_bytes()', script)
        self.assertIn('(root / "young_router").rglob("*.py")', script)
        self.assertIn('cat "$PYCACHE_SMOKE_ROOT/key"', script)
        self.assertIn('!= "$PYCACHE_SMOKE_KEY"', script)
        self.assertLess(
            script.index('PYCACHE_SMOKE_KEY="$("$CORE/runtime/python/bin/python3.12" - "$CORE"'),
            script.index('mkdir -p "$PYCACHE_SMOKE_DIR"'),
        )
        # A cache that outlives the run cannot stand in for it: the entry the
        # redirect proof looks for is removed first and has to come back.
        self.assertIn(
            "find \"$PYCACHE_SMOKE_DIR\" -path '*site-packages/litellm/__init__.cpython-312.pyc' -delete",
            script,
        )
        self.assertLess(
            script.index("find \"$PYCACHE_SMOKE_DIR\" -path '*site-packages/litellm/__init__.cpython-312.pyc' -delete"),
            script.index('find "$PYCACHE_SMOKE_DIR" -name'),
        )
        # The relocation smokes read that cache, and the bundle still proves it
        # picked up no bytecode of its own.
        self.assertIn('YOUNG_ROUTER_PYCACHE_DIR="$PYCACHE_SMOKE_DIR"', script)
        self.assertIn('"$CORE/runtime/python/bin/python3.12" -c', script)
        self.assertIn('"$PORTABLE_SMOKE/runtime/bin/litellm" --help', script)
        self.assertNotIn('PYTHONDONTWRITEBYTECODE=1 "$PORTABLE_SMOKE', script)
        self.assertIn('wrote bytecode into the signed Core bundle', script)

        # swiftc is keyed on its four inputs, and the helper is still executed by
        # every build whether or not the entry was there.
        self.assertIn(
            'VISION_CACHE_ENTRY="$VISION_CACHE_ROOT/$VISION_CACHE_KEY/vision_ocr"', script
        )
        self.assertIn(
            'subprocess.run([swiftc, "--version"], capture_output=True).stdout', script
        )
        self.assertLess(
            script.index('if [[ -x "$VISION_CACHE_ENTRY" ]]; then'),
            script.index('"$VISION_HELPER" >/dev/null 2>&1'),
        )

        # Signing a Core's extensions is per file and therefore parallel, and a
        # rename into the install stage is not verified a second time by itself.
        self.assertIn(
            'xargs -0 -n 4 -P "$STRIP_SIGN_JOBS" bash -c "$STRIP_SIGN_FILES" _', script
        )
        # A build does not wait for the previous Core to be deleted, and the
        # worker smokes run while the strip/sign pass and the startup import do.
        self.assertIn('retired_core="$(dirname "$APP")/.YoungRouter-retired-core.$$"', script)
        self.assertIn('rm -rf "$FINISH_BUILD_RETIRED_CORE"', script)
        self.assertIn('WORKER_SMOKE_LOG="$RUNTIME_WORK/worker-smokes.log"', script)
        self.assertIn('if ! wait "$WORKER_SMOKE_PID"; then', script)
        self.assertIn(
            "A bundled worker could not load its staged package; no artifact was produced.",
            script,
        )
        self.assertLess(
            script.index('STRIP_SIGN_FILES='),
            script.index('if ! wait "$WORKER_SMOKE_PID"; then'),
        )
        self.assertLess(
            script.index('if ! wait "$WORKER_SMOKE_PID"; then'),
            script.index('codesign --force --deep --sign - "$APP"'),
        )
        self.assertIn('if [[ "$STAGE_RENAMED" != "1" ]]; then', script)
        self.assertLess(
            script.index('STAGE_RENAMED=1'),
            script.index('if [[ "$STAGE_RENAMED" != "1" ]]; then'),
        )

    def test_macos_builds_and_installs_invalidate_finder_icon_cache(self) -> None:
        build = (ROOT / "scripts/build-and-install-macos.sh").read_text(
            encoding="utf-8"
        )
        installer = (ROOT / "scripts" / "build-and-install-macos.sh").read_text(
            encoding="utf-8"
        )

        select_final_artifact = build.index('APP="$OUTPUT"')
        touch_final_artifact = build.index('touch "$APP"')
        print_final_artifact = build.index("printf '%s\\n' \"$APP\"")
        self.assertLess(select_final_artifact, touch_final_artifact)
        self.assertLess(touch_final_artifact, print_final_artifact)

        install_replacement = installer.index('if ! mv "$INSTALL_STAGE" "$DESTINATION"; then')
        refresh_installed_icon = installer.index("if ! refresh_installed_app_icon; then")
        stop_previous_app = installer.index('if ! stop_installed_app "$OLD_PIDS"; then')
        self.assertIn('touch "$DESTINATION"', installer)
        self.assertIn('"$LSREGISTER" -f "$DESTINATION"', installer)
        self.assertLess(install_replacement, refresh_installed_icon)
        self.assertLess(refresh_installed_icon, stop_previous_app)

    def test_no_build_ships_a_bundle_without_its_host_executable(self) -> None:
        # The product's executable can be mapped by a process from an earlier
        # build, and Xcode cannot link a new one over a mapped file -- so the
        # stale copy is retired *before* the native build, which then links this
        # build's own executable in its place. Retiring it after the build
        # renamed away the executable it had just linked: the artifact and the
        # installed app carried an empty Contents/MacOS, which macOS draws as a
        # damaged app that no one can launch.
        script = (ROOT / "scripts" / "build-and-install-macos.sh").read_text(encoding="utf-8")

        resolve_product = script.index('APP="$(xcodebuild')
        native_build = script.index('ARCHS="$ARCH" \\\n    ONLY_ACTIVE_ARCH=YES')
        retire_host = script.index('mv "$HOST_EXECUTABLE" "$RETIRED_HOST"')
        prove_host = script.index('if [[ ! -x "$HOST_EXECUTABLE" ]]; then')
        sign_artifact = script.index('codesign --force --deep --sign - "$APP"')
        self.assertLess(resolve_product, native_build)
        self.assertLess(retire_host, native_build)
        self.assertLess(native_build, prove_host)
        self.assertLess(prove_host, sign_artifact)
        self.assertIn("no host executable at $HOST_EXECUTABLE", script)
        final_host_retirement = script.index(
            '[[ -z "$RETIRED_HOST" ]] || ( rm -rf "$RETIRED_HOST" ) &'
        )
        self.assertGreater(final_host_retirement, prove_host)

        # The executable is the one the bundle's own Info.plist names, because
        # the build product (YoungRouter.app) and the installed copy (Young
        # Router.app) do not share a file name with the executable they launch.
        self.assertIn('HOST_EXECUTABLE="$(bundle_host_executable "$APP")"', script)
        self.assertIn("/usr/libexec/PlistBuddy -c 'Print :CFBundleExecutable'", script)
        # The build finds its cached product through the same DerivedData
        # location when it links it, so the stale product is the one Xcode
        # actually writes over.
        self.assertIn(
            'XCODE_BUILD_ARGS=( -derivedDataPath "$STAGING_CACHE/xcode-install" )',
            script,
        )
        self.assertIn(
            '"${XCODE_BUILD_ARGS[@]+"${XCODE_BUILD_ARGS[@]}"}" -showBuildSettings',
            script,
        )
        self.assertIn(
            '"${XCODE_BUILD_ARGS[@]+"${XCODE_BUILD_ARGS[@]}"}" \\\n'
            '    ARCHS="$ARCH"',
            script,
        )

    def test_release_entry_uses_react_native_build_and_portable_core(self) -> None:
        script = (ROOT / "scripts" / "package-release.sh").read_text(encoding="utf-8")

        self.assertIn("pnpm run build:macos", script)
        self.assertIn("YOUNG_ROUTER_MACOS_OUTPUT", script)
        self.assertIn("YOUNG_ROUTER_RESET_METRO_CACHE=1", script)
        self.assertIn("export LITELLM_LOCAL_MODEL_COST_MAP=true", script)
        self.assertIn("runtime/bin/python", script)
        self.assertIn('test -x "$CORE/bin/vision_ocr"', script)
        self.assertIn("Core/bin/vision_ocr", script)
        self.assertIn('test -f "$CORE/sitecustomize.py"', script)
        self.assertIn("RELOCATED_CORE", script)
        self.assertIn("YOUNG_ROUTER_PROXY_PROCESS=1", script)
        self.assertIn("image_generation_routing_hook", script)
        self.assertIn("-m young_router.core --help", script)
        self.assertIn("archive-list.txt", script)
        self.assertIn("Resources/Core/(\\.venv|venv)", script)
        self.assertNotIn("mac_menu/build.sh", script)
        self.assertNotRegex(script, r"(?m)^\s*(?:npm|npx)\b")

    def test_every_artifact_build_updates_litellm_before_packaging(self) -> None:
        installer = (ROOT / "scripts" / "build-and-install-macos.sh").read_text(
            encoding="utf-8"
        )
        macos = installer
        windows = (ROOT / "rn" / "scripts" / "build-windows.ps1").read_text(
            encoding="utf-8"
        )
        release = (ROOT / "scripts" / "package-release.sh").read_text(
            encoding="utf-8"
        )

        installer_update = installer.index('"$PROJECT_ROOT/scripts/update-litellm.sh"')
        self.assertLess(installer_update, installer.index('INSTALLED_RUNTIME="$DESTINATION'))
        # The one script names its build output in the header, so the ordering
        # that matters is against the native build it must precede.
        self.assertLess(
            installer_update,
            installer.index("node scripts/bootstrap-rnmacos-085.mjs"),
        )

        self.assertLess(installer_update, installer.index("node scripts/bootstrap-rnmacos-085.mjs"))
        self.assertLess(installer_update, installer.index('-scheme YoungRouter-macOS'))

        windows_update = windows.index('scripts\\update_litellm.py')
        self.assertLess(windows_update, windows.index("pnpm run build"))
        self.assertLess(windows_update, windows.index("uv pip install"))

        self.assertIn("pnpm run build:macos", release)

    def test_ci_builds_both_react_native_hosts(self) -> None:
        workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")

        self.assertIn("pnpm run build:macos", workflow)
        self.assertIn("pnpm run build:windows", workflow)
        self.assertIn("YOUNG_ROUTER_REFRESH_PODS", workflow)
        self.assertIn("node scripts/bootstrap-rnmacos-085.mjs", workflow)
        self.assertIn('test -f "$APP/Contents/Resources/Core/sitecustomize.py"', workflow)
        self.assertIn("image_generation_routing_hook", workflow)
        self.assertNotIn("node-version: 20", workflow)
        self.assertGreaterEqual(workflow.count("node-version: 22"), 3)
        self.assertNotIn("mac_menu/build.sh", workflow)
        self.assertNotRegex(workflow, r"(?m)^\s*(?:run:\s*)?(?:npm|npx)\b")

    def test_workflow_triggers(self) -> None:
        """The page follows pushes and the Linux image follows app releases."""

        automation = {
            "web-page.yml": {"push"},
            "docker.yml": {"release"},
            # The staged npm integrations resolve their `latest` dist-tag, so
            # the seam that hands a release to a worker can move with no commit
            # here.  The scheduled job is the only place that sees it early.
            "upstream-contracts.yml": {"schedule"},
        }
        for path in sorted((ROOT / ".github" / "workflows").glob("*.y*ml")):
            with self.subTest(workflow=path.name):
                text = path.read_text(encoding="utf-8")
                declared = yaml.safe_load(text)
                triggers = declared.get("on", declared.get(True))
                if isinstance(triggers, str):
                    triggers = [triggers]
                if isinstance(triggers, list):
                    names = triggers
                else:
                    names = list(triggers or {})
                self.assertIn(
                    "workflow_dispatch",
                    names,
                    f"{path.name} must stay dispatchable by hand",
                )
                self.assertEqual(
                    automation.get(path.name, set()),
                    set(names) - {"workflow_dispatch"},
                    f"{path.name} may only start automatically where this test says it may",
                )

    def test_the_macos_job_cannot_run_below_the_xcode_react_native_requires(self) -> None:
        # React Native 0.85's ``use_react_native!`` raises "Please upgrade XCode"
        # below 16.1, and the macos-14 image selects 15.4. The mismatch surfaced
        # as "Invalid `Podfile` file: Please upgrade XCode", which reads as a
        # broken project rather than an unsuitable toolchain, and it only
        # appeared after the pod step that needs minutes to reach it.
        #
        # The image that selects a sufficient Xcode is what the job runs on, and
        # the requirement is asserted up front so an image change reports itself
        # in one line instead of at the bottom of a CocoaPods run.
        workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")

        self.assertNotIn("runs-on: macos-14", workflow)
        self.assertIn("runs-on: macos-15", workflow)
        self.assertIn("xcodebuild -version", workflow)
        self.assertIn("React Native 0.85 requires Xcode >= 16.1", workflow)
        # Read from the toolchain itself, not from a hardcoded path that the
        # image is free to move.
        self.assertNotIn("/Applications/Xcode_16", workflow)

    def test_react_native_085_line_is_explicitly_pinned(self) -> None:
        package = json.loads((ROOT / "rn/package.json").read_text(encoding="utf-8"))
        vendor = json.loads(
            (ROOT / "rn/vendor/react-native-macos-0.85.json").read_text(encoding="utf-8")
        )

        self.assertEqual(package["engines"]["node"], ">=22")
        self.assertEqual(package["dependencies"]["react-native"], "0.85.3")
        # ``0.85.0-preview.1`` publishes no ``external/`` directory at all, so
        # ``Shared.vcxitems``' unconditional import of
        # ``$(ExternalDir)External.vcxitems`` fails the host build with MSB4019.
        # ``preview.2`` ships it (892 entries, including that file); the codegen
        # package still has only a ``preview.1`` release.
        self.assertEqual(
            package["dependencies"]["react-native-windows"],
            "0.85.0-preview.2",
        )
        self.assertEqual(
            package["devDependencies"]["@react-native-windows/codegen"],
            "0.85.0-preview.1",
        )
        self.assertEqual(vendor["ref"], "0.85-merge")
        self.assertRegex(vendor["commit"], r"^[0-9a-f]{40}$")
        self.assertEqual(vendor["hermes"]["compilerVersion"], "250829098.0.6")
        self.assertEqual(vendor["hermes"]["sourceTag"], "hermes-v250829098.0.6")
        self.assertEqual(
            vendor["hermes"]["sourceCommit"],
            "80149b7543d024f6e170434df7e0fd8de8f94aef",
        )

    def test_macos_build_bootstraps_and_verifies_the_pinned_source_vendor(self) -> None:
        script = (ROOT / "scripts/build-and-install-macos.sh").read_text(encoding="utf-8")

        self.assertIn("bootstrap-rnmacos-085.mjs", script)
        self.assertIn("verify-rnmacos-085.mjs --check-build-env", script)
        bootstrap = (ROOT / "rn/scripts/bootstrap-rnmacos-085.mjs").read_text(
            encoding="utf-8"
        )
        self.assertIn("YOUNG_ROUTER_REFRESH_RN_VENDOR", bootstrap)
        self.assertIn("Reusing verified react-native-macos vendor dependencies.", bootstrap)
        self.assertIn("yarnRelease, 'install', '--immutable'", bootstrap)
        package = json.loads((ROOT / "rn/package.json").read_text(encoding="utf-8"))
        self.assertEqual(
            package["scripts"]["check:macos"],
            "pnpm run test && pnpm run contract-check && pnpm run typecheck",
        )
        self.assertIn("pnpm run check:macos &", script)
        self.assertIn('"$PROJECT_ROOT/scripts/update-litellm.sh"', script)
        self.assertNotIn("pnpm run build &", script)
        self.assertIn("STATIC_CHECKS_PID=$!", script)
        self.assertIn('wait "$STATIC_CHECKS_PID"', script)
        self.assertIn('-destination "platform=macOS,arch=$ARCH"', script)
        self.assertIn("YOUNG_ROUTER_REFRESH_PODS", script)
        self.assertIn("Reusing CocoaPods workspace", script)
        self.assertIn('! -d "$APP_ROOT/macos/Pods"', script)
        self.assertIn('! -d "$APP_ROOT/macos/YoungRouter.xcworkspace"', script)
        self.assertLess(
            script.index("pnpm run check:macos &"),
            script.index('pod install --project-directory="$APP_ROOT/macos"'),
        )
        self.assertLess(
            script.index('pod install --project-directory="$APP_ROOT/macos"'),
            script.index('-scheme YoungRouter-macOS'),
        )
        for assignment in (
            "RCT_USE_RN_DEP=0",
            "RCT_USE_PREBUILT_RNCORE=0",
            "RCT_BUILD_HERMES_FROM_SOURCE=true",
            "RCT_HERMES_V1_ENABLED=1",
        ):
            self.assertIn(assignment, script)
        # The native build passes the architecture as an xcodebuild argument.
        # The vendored CLI only forwards `-configuration` and `-scheme`, and the
        # Pods project pins ``ARCHS = "$(ARCHS_STANDARD_64_BIT)"`` in its own
        # settings -- a value an environment variable cannot override, only a
        # command-line argument can.  Without it every pod compiles an x86_64
        # half the installed bundle never contains.
        self.assertIn('ARCHS="$ARCH"', script)
        # The argument belongs to the build invocation, not to the settings
        # probe above it, so anchor on the build's own command line.
        build_invocation = script.index("xcodebuild -workspace \"$APP_ROOT/macos/YoungRouter.xcworkspace\" \\")
        self.assertLess(build_invocation, script.index('ARCHS="$ARCH"', build_invocation))
        self.assertIn("young_router", script)
        self.assertIn("sitecustomize.py", script)
        self.assertIn("VisionOCR.swift", script)
        self.assertIn("$CORE/bin/vision_ocr", script)
        self.assertIn("-framework Vision", script)
        self.assertIn("-target \"$ARCH-apple-macosx14.0\"", script)
        self.assertIn("xcrun --sdk macosx --find swiftc", script)
        self.assertIn("xcrun --sdk macosx --show-sdk-path", script)
        self.assertIn('-sdk "$MACOS_SDK"', script)
        self.assertIn("YOUNG_ROUTER_PROXY_PROCESS=1", script)
        self.assertIn("image_generation_routing_hook", script)
        self.assertIn("strip -x -S", script)
        self.assertIn("prune-macos-core.py", script)
        self.assertIn("Published JavaScript packages include declaration files", script)
        self.assertIn("Deduplicated", (ROOT / "scripts/prune-macos-core.py").read_text(encoding="utf-8"))
        self.assertIn("OPTIONAL_RUNTIME_DIRS", (ROOT / "scripts/prune-macos-core.py").read_text(encoding="utf-8"))
        self.assertIn('".ts"', (ROOT / "scripts/prune-macos-core.py").read_text(encoding="utf-8"))
        self.assertIn("case \"$(file -b \"$binary\")\"", script)
        self.assertIn('codesign --force --sign - "$binary"', script)
        self.assertLess(
            script.index('strip -x -S "$binary"'),
            script.index('codesign --force --sign - "$binary"'),
        )
        self.assertLess(
            script.index('codesign --force --sign - "$binary"'),
            script.index('codesign --force --deep --sign - "$APP"'),
        )
        self.assertIn("-type d -name __pycache__ -prune", script)
        self.assertIn("-name '*.pyc' -o -name '*.pyo'", script)
        self.assertIn("PYTHONDONTWRITEBYTECODE=0", script)
        self.assertIn("from litellm import run_server", script)
        self.assertIn("The bundled Core startup bytecode could not be generated.", script)
        # The startup smoke proves the bytecode cache the shipped app reads:
        # the compiled modules land in the cache the smoke names, and the signed
        # bundle is asserted to have picked up no ``__pycache__`` of its own.
        self.assertIn('YOUNG_ROUTER_PYCACHE_DIR="$PYCACHE_SMOKE_DIR"', script)
        self.assertIn('find "$PYCACHE_SMOKE_DIR" -name \'__init__.cpython-312.pyc\' -path \'*litellm*\'', script)
        self.assertIn("wrote bytecode into the signed Core bundle", script)
        final_cache_cleanup = script.rindex('find "$CORE"')
        self.assertGreater(final_cache_cleanup, script.index('copy_tree "$CORE" "$PORTABLE_SMOKE"'))
        self.assertLess(final_cache_cleanup, script.index('codesign --force --deep --sign - "$APP"'))
        self.assertIn("export LITELLM_LOCAL_MODEL_COST_MAP=true", script)
        self.assertIn("copy_tree()", script)
        self.assertIn('/usr/bin/ditto "$source" "$destination"', script)
        self.assertIn('[[ -z "$RUNTIME_WORK" ]] || rm -rf "$RUNTIME_WORK"', script)
        self.assertIn('copy_tree "$RUNTIME_SOURCE" "$CORE/runtime"', script)
        self.assertIn('copy_tree "$CORE" "$PORTABLE_SMOKE"', script)
        self.assertIn('copy_tree "$APP" "$STAGED_OUTPUT"', script)
        self.assertNotIn('service/runtime_settings.sh', script)

        runtime_io = (ROOT / "young_router/core/runtime_settings_io.py").read_text(encoding="utf-8")
        runtime_schema = (ROOT / "young_router/core/runtime_settings_schema.py").read_text(encoding="utf-8")
        self.assertIn("runtime_settings_metadata", runtime_io)
        self.assertNotIn(' / "service" / ', runtime_io)
        self.assertIn("RUNTIME_SETTINGS_SCHEMA", runtime_schema)
        self.assertNotIn("LITELLM_CONFIG_WATCH", runtime_schema)

        podfile = (ROOT / "rn/apps/macos/macos/Podfile").read_text(encoding="utf-8")
        self.assertIn("react-native-macos-0.85.json", podfile)
        self.assertIn("ENV['HERMES_COMMIT']", podfile)

        project = (
            ROOT / "rn/apps/macos/macos/YoungRouter.xcodeproj/project.pbxproj"
        ).read_text(encoding="utf-8")
        release_target = project[
            project.index("5142015C2437B4B40078DB4F /* Release */"):project.index(
                "83CBBA201A601CBA00E9B192 /* Debug */"
            )
        ]
        self.assertIn("ONLY_ACTIVE_ARCH = YES;", release_target)
        bundle_wrapper = (ROOT / "rn/scripts/bundle-macos.mjs").read_text(
            encoding="utf-8"
        )
        self.assertIn('export CLI_PATH=\\"${PROJECT_DIR}/../../../scripts/bundle-macos.mjs\\"', project)
        self.assertNotIn("EXTRA_PACKAGER_ARGS", project)
        self.assertIn("process.env.YOUNG_ROUTER_RESET_METRO_CACHE === '1'", bundle_wrapper)
        self.assertIn("process.env.CI", bundle_wrapper)
        self.assertIn("arg !== '--reset-cache'", bundle_wrapper)
        self.assertIn("scripts/bundle.js", bundle_wrapper)
        self.assertIn("react-native-xcode.sh", project)

    def test_one_macos_build_script_serves_build_only_and_install(self) -> None:
        # Build-only and install used to be two files, and the wrapper re-ran
        # work the inner script had already done: the LiteLLM sync, the runtime
        # choice, and the artifact validation all happened twice, and the second
        # one re-validated an artifact it had not produced. One file serves both
        # because the install step consumes exactly the bundle this build made.
        self.assertFalse(
            (ROOT / "rn" / "scripts" / "build-macos.sh").exists(),
            "the separate build script must not come back",
        )
        script = (ROOT / "scripts" / "build-and-install-macos.sh").read_text(encoding="utf-8")

        # Exactly one sync of the pinned release, and it precedes everything
        # that reads the version it produces - including the decision to reuse
        # the installed runtime, which compares against that version.
        self.assertEqual(1, script.count('"$PROJECT_ROOT/scripts/update-litellm.sh"'))
        self.assertLess(
            script.index('"$PROJECT_ROOT/scripts/update-litellm.sh"'),
            script.index('INSTALLED_RUNTIME="$DESTINATION'),
        )

        # Build-only is a named output, not a separate entry point. Installing
        # stages to its own product so the DerivedData app stays incremental.
        self.assertIn('if [[ -n "${YOUNG_ROUTER_MACOS_OUTPUT:-}" ]]; then\n  BUILD_ONLY=1', script)
        self.assertIn('if [[ "$BUILD_ONLY" == "1" ]]; then', script)
        self.assertIn('YOUNG_ROUTER_MACOS_OUTPUT="$STAGE_ROOT/Young Router.app"', script)

        # Exactly one package install reaches the workspace, for the callers
        # that invoke this script directly.
        self.assertEqual(1, script.count("pnpm install --frozen-lockfile"))

        # The named output is handed back untouched: nothing installed, no app
        # restarted. The install half is behind the BUILD_ONLY exit.
        build_only_exit = script.index('if [[ "$BUILD_ONLY" == "1" ]]; then')
        self.assertLess(build_only_exit, script.index('mv "$DESTINATION" "$PREVIOUS_APP"'))
        # The call, not the definition: the install helpers are defined above
        # the exit so the install half can use them.
        self.assertLess(build_only_exit, script.index('if ! start_installed_app "$OLD_PIDS"; then'))

    def test_both_artifact_gates_name_the_hashed_browser_bundle(self) -> None:
        """The page ships `bundle.<digest>.js`, so the gates read that shape.

        The bundle took a content hash when the browser host landed, and both
        gates kept naming a fixed `bundle.js` -- which the builder deletes.  A
        gate that cannot pass is not a check: every install and every release
        stopped at "the bundled browser page is missing" over a page that was
        there, which is also how a deploy of a native fix could not land.
        """

        installer = (ROOT / "scripts" / "build-and-install-macos.sh").read_text(encoding="utf-8")
        release = (ROOT / "scripts" / "package-release.sh").read_text(encoding="utf-8")
        for script in (installer, release):
            self.assertIn('compgen -G "$CORE/web/bundle.*.js" >/dev/null', script)
            self.assertNotIn('test -f "$CORE/web/bundle.js"', script)
            self.assertNotIn('&& -f "$CORE/web/bundle.js"', script)

    def test_the_browser_page_is_built_per_commit_and_names_its_script(self) -> None:
        """The page is built from the commit, not from the tree, and stays local.

        A host with no window cannot build the page, so the build produces the
        page of the commit it is about to run as an archive named by that
        commit.  The archive is written under the ignored `output/` directory
        and is never uploaded: sending it to the host is the operator's step.
        On 2026-11-08 a host running 15ca916 served the page built for 3153fa3
        for an hour -- a provider list missing a row the build had added, and a tab
        title the page had already stopped saying -- which is why the build reads a clean
        checkout of the commit rather than a working tree.
        """

        page_build = (ROOT / "scripts" / "build-web-page.sh").read_text(encoding="utf-8")
        builder = (ROOT / "rn" / "apps" / "web" / "build.mjs").read_text(encoding="utf-8")

        # Built from the named commit, never from the tree that happens to be
        # checked out.
        self.assertIn('git -C "$ROOT" worktree add --detach "$tree" "$commit"', page_build)
        self.assertIn('git -C "$ROOT" rev-parse --verify --quiet "$commit_ref^{commit}"', page_build)
        # The page's one script is content-addressed, and a fixed name is a
        # browser frozen on whichever build it first saw.
        self.assertIn("await rm(resolve(outdir, \"bundle.js\"));", builder)
        self.assertIn('const bundleName = `bundle.${digest}.js`;', builder)
        self.assertIn('<script type="module" src="./${bundleName}"></script>', builder)
        self.assertIn('[[ ! -e "$dist/bundle.js" ]]', page_build)
        self.assertIn('[[ "$bundle_name" =~ ^bundle\\.[0-9a-f]{16}\\.js$ ]]', page_build)
        self.assertIn('grep -q "src=', page_build)
        self.assertIn('"$dist/index.html" || {', page_build)
        # The archive's name is the commit, and the manifest states it: that is
        # what the host compares before it restarts onto a commit.
        self.assertIn('asset="web-$commit.tar.gz"', page_build)
        self.assertIn('{ built_from: process.argv[3], files }', page_build)
        self.assertIn('MANIFEST.json', page_build)
        # The build is local: the default destination is the ignored output
        # directory, and no release call exists to put the page on GitHub.
        self.assertIn('output_dir="$ROOT/output"', page_build)
        self.assertIn('mkdir -p "$output_dir"', page_build)
        # The destination keeps one page: the commit a host runs.  An older
        # tarball is a page no host asks for, and leaving it would accumulate.
        self.assertIn('for stale in "$output_dir"/web-*.tar.gz; do', page_build)
        self.assertIn('rm -f "$stale"', page_build)
        self.assertNotIn("gh release", page_build)

    def test_the_page_travels_precompressed_and_without_the_editors_inline_copy(self) -> None:
        """The page is the one thing every browser on a remote host downloads.

        Two halves keep it small, and both are decided at build time because
        doing either in Core would cost a worker thread per first load:

        - the shell's own script does not carry the editor.  `CodeEditorWebBundle`
          is the whole of Ace inlined for the two native hosts' WebView, and this
          host frames the editor page Core serves instead -- so its copy was
          half a megabyte of JavaScript nothing on this host reads, resolved
          through the platform extension Metro uses (`.web.ts`).
        - every text asset ships beside `.br` and `.gz` siblings, which Core
          picks from by `Accept-Encoding` and states in `Vary`.  They are
          derived bytes, so the archive's manifest identifies a page by what it
          decodes to: a different brotli library must not read as a different
          page.
        """

        better = (ROOT / "rn" / "apps" / "web" / "build.mjs").read_text(encoding="utf-8")
        page_build = (ROOT / "scripts" / "build-web-page.sh").read_text(encoding="utf-8")
        web_only = ROOT / "rn/packages/shared/src/ui/code-editor/CodeEditorWebBundle.web.ts"

        # The editor's script is the only file the shell's script may not have:
        # Metro resolves `.web.ts` for the browser and for neither native host.
        self.assertTrue(web_only.is_file())
        self.assertIn('export const CODE_EDITOR_WEB_BUNDLE = "";', web_only.read_text(encoding="utf-8"))
        self.assertIn('resolveExtensions: [".web.tsx", ".web.ts", ".web.js"', better)
        self.assertIn("await writeFile(resolve(outdir, editorName), editorScript);", better)
        self.assertIn('codeEditorPageHtml({ platform: "web", scriptSrc: `./${editorName}` })', better)

        # One sibling per codec, named after the file it was built from, so
        # Core never has to compress anything and a sibling cannot go stale.
        self.assertIn('["br", ".br", (bytes) => brotliCompressSync(', better)
        self.assertIn('["gzip", ".gz", (bytes) => gzipSync(bytes, { level: 9 })]', better)
        self.assertIn("await writeFile(resolve(outdir, `${name}${suffix}`), encoded);", better)

        # A page shipped without them costs every browser the whole file, so
        # the build refuses it -- and does not call the encoding content.
        self.assertIn('[[ -s "$dist/$name.$codec" ]]', page_build)
        self.assertIn('if (name.endsWith(".br") || name.endsWith(".gz")) continue;', page_build)
        self.assertIn(r'grep -q "src=\"\./$editor_name\"" "$dist/editor.html"', page_build)

    def test_the_portable_smoke_relocates_instead_of_copying_a_gigabyte(self) -> None:
        # The smoke exists to prove the bundle works from somewhere other than
        # where it was built, which is what the installed app does. Copying the
        # Core aside to prove that cost eight to ten seconds and, worse, left
        # the freshly generated bytecode behind: the copied tree re-imported
        # cold and paid the interpreter's full start-up again. A rename within
        # the build volume is instantaneous and keeps the bytecode in place.
        script = (ROOT / "scripts" / "build-and-install-macos.sh").read_text(encoding="utf-8")

        self.assertIn("relocate_core()", script)
        self.assertIn("restore_core()", script)
        self.assertIn('mv "$CORE" "$PORTABLE_SMOKE"', script)
        self.assertIn('mv "$PORTABLE_SMOKE" "$CORE"', script)
        # A failed import must not leave the built app without its Core.
        self.assertIn('PORTABLE_MOVED=1', script)
        self.assertIn('trap finish_build EXIT', script)
        # The old form copied the whole Core aside on every build; the copy now
        # exists only as the cross-volume fallback.
        self.assertNotIn('PORTABLE_SMOKE="$RUNTIME_WORK/portable-core"', script)
        self.assertIn('PORTABLE_SMOKE="$(dirname "$CORE")/.young-router-portable-smoke"', script)

    def test_naming_an_output_moves_the_verified_bundle_rather_than_copying_it(self) -> None:
        # The named-output step put the verified bundle at the caller's path by
        # copying it aside and renaming. A rename on one volume moves a
        # gigabyte in constant time and preserves every nested signature the
        # same way a copy does, so the copy is only the cross-volume fallback.
        script = (ROOT / "scripts" / "build-and-install-macos.sh").read_text(encoding="utf-8")

        self.assertIn('mv "$APP" "$STAGED_OUTPUT" 2>/dev/null', script)
        self.assertIn('copy_tree "$APP" "$STAGED_OUTPUT"', script)
        rename = script.index('mv "$APP" "$STAGED_OUTPUT" 2>/dev/null')
        fallback = script.index('copy_tree "$APP" "$STAGED_OUTPUT"')
        self.assertLess(rename, fallback, "the rename must be attempted first")
        # Both are guarded by a same-volume check against the destination.
        self.assertIn('"$(stat -f %d "$APP" 2>/dev/null || echo a)" == "$(stat -f %d "$OUT_DIR" 2>/dev/null || echo b)"', script)

    def test_no_empty_array_is_expanded_under_set_u(self) -> None:
        # macOS ships bash 3.2, where `set -u` treats "${arr[@]}" on an empty
        # array as an unbound variable. That aborts the command it is part of,
        # and for a backgrounded job the failure is easy to miss: the build
        # failed late with a confusing missing-file error from a later step.
        script = (ROOT / "scripts" / "build-and-install-macos.sh").read_text(encoding="utf-8")

        self.assertIn("set -euo pipefail", script)
        # A guarded expansion is what an array that can be empty must use.
        self.assertIn('if [[ ${#NODE_SOURCE_ARGS[@]} -gt 0 ]]; then', script)
        self.assertIn('NODE_RUNTIME_ARGS+=("${NODE_SOURCE_ARGS[@]}")', script)
        # The unguarded form must not appear for that array.
        self.assertNotIn('"${NODE_SOURCE_ARGS[@]}" &', script)
        # An empty array has to be initialized, and an exit must stop every
        # staged update rather than leave a child writing a cache that the
        # next installer begins to modify.
        # Ten: the portable Python runtime, the five staged releases (WorkBuddy, modelprint, the precision
        # probe, the vision router, and the free-model lane's sources), the
        # Context Attachment Manager gate that verifies the release this app's
        # image context mirrors, the Antigravity proxy's sources, and the two
        # runtimes (Node and the Bun the free-model lane's official OC
        # inference runs every request through).
        self.assertEqual(10, script.count('STAGING_PIDS+=("$!")'))
        self.assertIn('STAGING_PIDS[@]+"${STAGING_PIDS[@]}"', script)
        self.assertIn('INSTALL_LOCK_PID=$!', script)
        self.assertIn('rm -f "$INSTALL_LOCK_OWNER"', script)
        # No staging job may be launched by a line that continues a previous
        # one: a quoted path split across a newline inside an array assignment
        # folds the next command into it, and the job never starts.  The build
        # then reports a failed staging pass with no stager having run at all.
        self.assertNotIn(')"${', script)
        self.assertNotIn(')"$PROJECT_ROOT', script)

    def test_windows_payload_ships_the_core_that_was_just_built(self) -> None:
        r"""One build ships the Core it just tested, not the previous one.

        The host project links Core from ``windows\<arch>\Release\Core`` as
        deployment content, and MSBuild only rewrites a deployment item whose
        source is newer.  That directory outlives a build, and the packaged
        payload is a copy of it, so a Core edit made after the last full solution
        build stayed invisible: the app kept running the previous
        ``young_router`` while every test ran against the current one.  The
        script therefore replaces both copies from the staged source tree after
        the payload copy.
        """

        script = (ROOT / "rn/scripts/build-windows.ps1").read_text(encoding="utf-8")
        payload = script.index(
            'Copy-Item -LiteralPath $_.FullName -Destination $PackagePayload'
        )
        refresh = script.index("foreach ($DestinationCore in @($ReleaseCore, $PayloadCore))")
        self.assertLess(payload, refresh)
        self.assertIn('$ReleaseCore = Join-Path $WindowsRelease "Core"', script)
        # The refreshed tree replaces the payload's copy, and no stale bytecode
        # travels with it: a ``.pyc`` written against the previous source wins
        # over the new file on import.
        refresh_block = script[
            script.index('$StagedCoreSource = Join-Path $CoreRoot "young_router"') : script.index("$LauncherSource =")
        ]
        self.assertIn("Copy-CoreSource $CoreRoot $DestinationCore", refresh_block)
        self.assertIn('-Filter "__pycache__"', refresh_block)
        self.assertIn('-Include "*.pyc", "*.pyo"', refresh_block)

    def test_staging_caches_are_persistent_and_gated_by_the_staging_scripts(self) -> None:

        # Staging and the native build are disjoint, so a build may overlap them
        # (macOS) or run them first (Windows) -- but the staged trees must live
        # somewhere that survives the build.  A per-build temporary directory
        # makes every build reinstall releases it staged a moment ago, which was
        # the largest remaining cost of a local build once xcodebuild was warm.
        macos = (ROOT / "scripts/build-and-install-macos.sh").read_text(encoding="utf-8")
        windows = (ROOT / "rn/scripts/build-windows.ps1").read_text(encoding="utf-8")

        self.assertIn('STAGING_CACHE="${YOUNG_ROUTER_STAGING_CACHE:-$RN_ROOT/.staging-cache}"', macos)
        self.assertIn('$StagingCache = if ($env:YOUNG_ROUTER_STAGING_CACHE)', windows)
        self.assertIn('Join-Path $RnRoot ".staging-cache"', windows)

        # Every staged integration resolves into the cache, and none of them
        # still points at the throwaway per-build tree.
        for artifact in ("connect-workbuddy", "modelprint", "llm-fingerprint-detector", "dsh-vision-router", "antigravity-proxy"):
            self.assertIn(f'"$STAGING_CACHE/{artifact}"', macos)
            self.assertIn(f'Join-Path $StagingCache "{artifact}"', windows)
        self.assertNotIn('CONNECT_WORKBUDDY_WORK="$RUNTIME_WORK/', macos)
        self.assertNotIn('MODELPRINT_WORK="$RUNTIME_WORK/', macos)
        self.assertNotIn('DSH_VISION_ROUTER_WORK="$RUNTIME_WORK/', macos)
        self.assertIn('NODE_RUNTIME_WORK="$STAGING_CACHE/js-runtime-$ARCH"', macos)
        self.assertNotIn('Join-Path ([System.IO.Path]::GetTempPath()) ("young-router-modelprint-" + [guid]', windows)

        # The cache is build output, never committed.
        ignored = (ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("rn/.staging-cache/", ignored)

        # Reuse is decided by the staging scripts (which own the upstream
        # lookup), not by the build scripts trusting a directory that happens
        # to exist.  Both scripts still invoke every updater on every build.
        for updater in (
            "update_node_runtime.py",
            "update_connect_workbuddy.py",
            "update_modelprint.py",
            "update_llm_fingerprint.py",
            "update_dsh_vision_router.py",
        ):
            self.assertIn(updater, macos)
            self.assertIn(updater, windows)

        # The Antigravity bridge is in-repo source, so both builds run the same
        # local builder instead of an updater or a network checkout.
        for script in (macos, windows):
            self.assertIn("antigravity_bridge", script)
            self.assertIn("build.mjs", script)

        # The deep test's fingerprint tables are versioned with the values they
        # produced, so a release built from a stale pair reports differences
        # that are not there.  Both build scripts ask upstream whether it moved
        # before they stage, and neither may treat an unreachable upstream as
        # "current".
        for script in (macos, windows):
            self.assertIn("--check", script)
            # Both staged detectors are gated, not just the tables.
            self.assertIn("update_llm_fingerprint.py", script)
        self.assertIn('echo "Could not reach the $label upstream', macos)
        self.assertIn("Could not reach the modelprint upstream", windows)

    def test_the_core_runtime_is_assembled_once_per_release_and_architecture(self) -> None:
        # Assembling the portable runtime is the longest step a build cannot
        # overlap with anything else: uv unpacks a standalone CPython and then
        # resolves a hundred-odd wheels for the pinned LiteLLM release.  Neither
        # half reads the checkout, so a repeat build must reuse the assembled
        # tree rather than redo it.  The cache is keyed on exactly the two
        # inputs that decide the result, so a release bump or an architecture
        # change rebuilds it rather than serving a stale one.
        script = (ROOT / "scripts/build-and-install-macos.sh").read_text(encoding="utf-8")

        self.assertIn('RUNTIME_CACHE_KEY="$UV_RUNTIME-litellm-$LITELLM_VERSION"', script)
        self.assertIn('RUNTIME_CACHE_ENTRY="$RUNTIME_CACHE/$RUNTIME_CACHE_KEY"', script)
        self.assertIn('if [[ ! -x "$RUNTIME_CACHE_ENTRY/python/bin/python3.12"', script)
        self.assertIn('Reusing cached Core runtime:', script)
        # A miss rebuilds from scratch, so the cached entry is never repaired in
        # place -- a half-written tree can only be replaced, not trusted.
        self.assertIn('rm -rf "$RUNTIME_CACHE_ENTRY"', script)
        # The cache holds the interpreter and the wheels; the release lock is
        # written into the bundle after the copy, so a cached entry never
        # carries the claim for a release it was not built from.
        build = script.index('if [[ ! -x "$RUNTIME_CACHE_ENTRY/python/bin/python3.12"')
        copy_into_bundle = script.index('copy_tree "$RUNTIME_CACHE_ENTRY" "$CORE/runtime"')
        lock_into_bundle = script.index(
            'cp "$PROJECT_ROOT/LITELLM_VERSION" "$CORE/runtime/LITELLM_VERSION"', build
        )
        self.assertLess(build, copy_into_bundle)
        self.assertLess(copy_into_bundle, lock_into_bundle)
        # The cache entry itself never carries the lock file.
        self.assertNotIn(
            'cp "$PROJECT_ROOT/LITELLM_VERSION" "$RUNTIME_CACHE_ENTRY/LITELLM_VERSION"', script
        )

    def test_the_node_runtime_is_reused_independently_of_the_python_runtime(self) -> None:
        # The pinned LiteLLM release moves far more often than the Node 22
        # runtime does.  Reusing the Node binary through the Python-runtime
        # decision would throw away a 108 MB download every time the release
        # moved, even though the bytes are identical -- so the Node source is
        # resolved from the installed bundle on its own.
        script = (ROOT / "scripts/build-and-install-macos.sh").read_text(encoding="utf-8")

        self.assertIn('INSTALLED_RUNTIME="$DESTINATION/Contents/Resources/Core/runtime"', script)
        self.assertIn('NODE_SOURCE_PATH="$INSTALLED_RUNTIME/bin/node"', script)
        self.assertIn('NODE_SOURCE_ARGS=(--node-source "$NODE_SOURCE_PATH")', script)
        # The reuse must be reachable when the Python runtime was not reused:
        # the branch that reads the installed Node sits outside the Python
        # reuse gate, not inside it.
        python_gate = script.index('if [[ -z "$RUNTIME_SOURCE" ]]; then')
        python_gate_end = script.index(
            'NODE_MAJOR="$(node -p', python_gate
        )
        node_selection = script.index('elif [[ -x "$INSTALLED_RUNTIME/bin/node" ]]; then')
        self.assertGreater(node_selection, python_gate_end)

    def test_the_generated_code_editor_bundle_is_not_rewritten_when_unchanged(self) -> None:
        # This file is a source input to the type check and to Metro, so
        # republishing identical bytes still moves its mtime and makes every
        # downstream cache treat an unchanged editor as a change.
        builder = (ROOT / "rn/scripts/build-code-editor.mjs").read_text(encoding="utf-8")

        self.assertIn("if (existing !== contents)", builder)
        self.assertIn("await readFile(output, \"utf8\")", builder)
        self.assertLess(
            builder.index("if (existing !== contents)"),
            builder.index("await rm(temporaryBundle"),
        )

    def test_the_windows_autolinker_finds_the_winui3_switch_it_rewrites(self) -> None:
        # ``react-native.config.js`` declares ``useWinUI3: true``, so the
        # autolinker reconciles ``ExperimentalFeatures.props`` on every build by
        # writing that value into the file:
        #
        #   const node = content.getElementsByTagName('UseWinUI3');
        #   changesNeeded = node.item(0)?.textContent !== newValue ...
        #   node.item(0).textContent = newValue;   // no optional chain here
        #
        # The comparison tolerates a missing element and the write does not, so
        # an absent ``UseWinUI3`` aborts autolinking and therefore the whole
        # host build, naming a null textContent instead of the missing property:
        #
        #   Error: TypeError: Cannot set properties of null (setting 'textContent')
        #   Autolinking failed.
        #
        # The element must also stay in agreement with the config, or every
        # build rewrites the file it just read.
        props = (ROOT / "rn/apps/windows/windows/ExperimentalFeatures.props").read_text(
            encoding="utf-8"
        )
        config = (ROOT / "rn/apps/windows/react-native.config.js").read_text(encoding="utf-8")

        self.assertIn("<UseWinUI3>", props)
        use_winui3 = "true" if "useWinUI3: true" in config else "false"
        self.assertIn(f"<UseWinUI3>{use_winui3}</UseWinUI3>", props)

    def test_windows_host_pins_the_sdk_that_actually_installed(self) -> None:
        # React Native Windows forces ``WindowsTargetPlatformVersion`` to
        # 10.0.22621.0 for a new architecture project and only defers to a value
        # already at or above it. The hosted Windows image installs exactly one
        # SDK, and the newer image ships 10.0.26100.0, so the build died inside
        # RNW's own project:
        #
        #   Microsoft.Cpp.WindowsSDK.targets: error MSB8036: The Windows SDK
        #   version 10.0.22621.0 was not found. [Common.vcxproj]
        #
        # The host resolves the newest SDK under Windows Kits and passes it as a
        # global MSBuild property, which overrides RNW's default for every
        # project in the solution.
        script = (ROOT / "rn/scripts/build-windows.ps1").read_text(encoding="utf-8")

        self.assertIn("Windows Kits", script)
        self.assertIn("WindowsTargetPlatformVersion=$($InstalledSdk.Name)", script)
        # The value has to be chosen from the disk, not hardcoded to one version.
        self.assertNotIn("WindowsTargetPlatformVersion=10.0.22621.0", script)
        # ``--msbuildprops`` is parsed with ``split(',')`` and each entry with
        # ``split('=')``; anything else yields zero properties and is dropped
        # silently, which is how the staging directory stopped being passed.
        msbuild_props = script[script.index("--msbuildprops"):].split("\n", 1)[0]
        self.assertNotIn(";", msbuild_props, "a semicolon list parses as no properties")
        # The count is not pinned: the release build also pins the restore
        # behaviour, and a low-resource ARM build appends two more compiler
        # properties.  What the CLI requires is that every entry is one
        # ``name=value`` pair, so that is what this reads.
        argument = msbuild_props.split('--msbuildprops", "', 1)[1].rstrip('"')
        properties = argument.split(",")
        self.assertGreaterEqual(len(properties), 3, msbuild_props)
        for entry in properties:
            self.assertEqual(entry.count("="), 1, entry)

    def test_windows_build_installs_the_runtime_outside_uvs_management(self) -> None:
        # ``uv python install`` marks the interpreter it lays down as externally
        # managed, so ``uv pip install --python <that python>`` is refused and
        # the runtime ships without LiteLLM:
        #
        #   error: The interpreter at ... is externally managed
        #   ModuleNotFoundError: No module named 'litellm'
        #
        # ``--target`` writes into the interpreter's own site-packages instead of
        # asking it to accept an install, which is how the macOS runtime has
        # always been assembled, and the packages stay importable there without
        # any wrapper.
        script = (ROOT / "rn/scripts/build-windows.ps1").read_text(encoding="utf-8")

        self.assertIn("--target", script)
        self.assertIn("sysconfig.get_paths()['purelib']", script)
        # The refusal is only avoided while the runtime install carries the
        # target; an install into the managed interpreter must not come back.
        install = script[script.index("uv pip install"):]
        install = install[:install.index("\n\n")] if "\n\n" in install else install
        self.assertIn("--target", install)

    def test_every_staging_step_reuses_its_cache_by_version(self) -> None:
        # A build stages the same Node, Bun and LiteLLM releases over and over.
        # Staging them into a fresh GUID directory each run made their own
        # "already staged" checks useless: the directory was always empty, the
        # download always ran, and a flaky TLS handshake decided the build.
        script = (ROOT / "rn/scripts/build-windows.ps1").read_text(encoding="utf-8")

        self.assertIn('$NodeRuntime = Join-Path $StagingCache "node-runtime"', script)
        self.assertNotIn('young-router-node-runtime-" + [guid]', script)
        # Nothing in the build may delete the cache it just filled.
        self.assertNotIn("Remove-Item -LiteralPath $NodeRuntime", script)

        node = (ROOT / "scripts/update_node_runtime.py").read_text(encoding="utf-8")
        self.assertIn('node_output / "NODE_VERSION"', node)
        self.assertIn("def _staged_node_version", node)
        self.assertIn("if staged == version:", node)

        bun = (ROOT / "scripts/update_bun_runtime.py").read_text(encoding="utf-8")
        self.assertIn("def _staged_version", bun)
        self.assertIn('return f"{staged} (cached)"', bun)

        # The runtime this tree staged last time seeds the next build, which is
        # what keeps the LiteLLM install off a repeat build.
        self.assertIn('$PreviousRuntime = Join-Path $AppRoot "windows\\$WindowsArchName\\Release\\Core\\runtime"', script)
        # A packaged run holds its own executable, and the payload copy used to
        # die halfway through on it; the build replaces that instance.
        self.assertIn('Stopping the running packaged app (pid $($instance.Id))', script)
        self.assertLess(
            script.index('Stopping the running packaged app (pid $($instance.Id))'),
            script.index('Copy-Item -LiteralPath $_.FullName -Destination $PackagePayload'),
        )

    def test_the_runtime_seed_is_reused_only_when_it_can_carry_litellm(self) -> None:
        # A seed directory that lost its interpreter -- ``bin\Lib`` and
        # ``bin\DLLs`` copied by an interrupted staging run, no ``python.exe`` --
        # still takes the ``uv`` fallback that builds a fresh runtime, but the
        # LiteLLM step used to key off the environment variable alone.  It then
        # demanded metadata from a runtime it had just created empty and
        # stopped the build with "does not carry LiteLLM metadata" on a
        # checkout that only needed the install it was refusing to run.
        script = (ROOT / "rn/scripts/build-windows.ps1").read_text(encoding="utf-8")

        self.assertIn('if ($RuntimeSeed -and (Test-Path (Join-Path $RuntimeSeed "bin\\python.exe")))', script)
        self.assertIn('$SeedPlatform -eq "win-amd64"', script)
        self.assertNotIn("if ($RuntimeSeed) {", script)
        self.assertIn('if ($RuntimeSeedUsable) {\n    Copy-Item -Path (Join-Path $RuntimeSeed "bin\\*")', script)
        # Inside the seed branch the repair comes before the failure: a seed
        # whose metadata is missing or stale is refreshed, and only an install
        # that still leaves nothing is an error.
        seed_litellm = script.split("if ($RuntimeSeedUsable) {", 2)[2]
        self.assertIn("Install-LiteLLM", seed_litellm)
        self.assertLess(
            seed_litellm.index("Install-LiteLLM"),
            seed_litellm.index("does not carry LiteLLM metadata"),
        )
        self.assertIn('$SeedVersion = if ($LASTEXITCODE -eq 0) { $SeedCheck.Trim() } else { "none" }', script)
        # ``uv pip install --target`` merges and does not uninstall the previous
        # release, so upgrading a seed leaves both ``litellm-1.106.4.dist-info``
        # and ``litellm-1.106.6.dist-info``; metadata resolution then cannot name
        # either and the build reports the update it just made as missing.
        self.assertIn('Remove-Stale-LiteLLM-Metadata', script)
        self.assertIn('-Filter "litellm-*.dist-info"', script)
        self.assertIn('$_.Name -ne "litellm-$LiteLLMVersion.dist-info"', script)
        install_function = script.split("function Install-LiteLLM", 1)[1].split("\n  if ($RuntimeSeedUsable)", 1)[0]
        self.assertIn("Remove-Stale-LiteLLM-Metadata", install_function)

    def test_the_build_proves_the_staged_workbuddy_surface_is_still_published(self) -> None:
        # WorkBuddy ships the desktop credential format and both model
        # catalogs, so a release that renamed one of its published exports
        # would break the provider at request time instead of at build time.
        #
        # The exports are named by the verifier the build runs rather than
        # inline in the build script: 5.31.0 moved `fetchModels` from a roster
        # to `{ models, degraded }`, and an export-only list could not see it.
        # `tests/test_upstream_contracts.py` holds the other half -- that this
        # build (and Windows) actually runs this verifier.
        script = (ROOT / "scripts" / "build-and-install-macos.sh").read_text(encoding="utf-8")
        verifier = (ROOT / "scripts" / "verify_connect_workbuddy.mjs").read_text(encoding="utf-8")
        worker = (ROOT / "young_router" / "adapters" / "workbuddy_worker.mjs").read_text(
            encoding="utf-8"
        )
        self.assertIn("verify_connect_workbuddy.mjs", script)
        for name in (
            "WorkBuddyCredentialStore",
            "WorkBuddyUpstreamClient",
            "WorkBuddyCatalog",
            "createWorkBuddyShim",
        ):
            self.assertIn(name, verifier)
            self.assertIn(name, worker)
        # The regions are what the worker iterates, so the build proves the
        # list still names two of them and that each has a provider id and a
        # display name: a release that dropped one would serve one gateway
        # while reporting success.
        self.assertIn("WORKBUDDY_REGIONS", verifier)
        self.assertIn("WORKBUDDY_PROVIDERS", verifier)
        self.assertIn("WORKBUDDY_PROVIDER_DISPLAY_NAMES", verifier)
        self.assertIn("library.WORKBUDDY_REGIONS", worker)
        # The desktop app probe is how a signed-out card finds the app that
        # owns its sign-in; the worker must not carry those paths itself.
        self.assertIn("workbuddyAppExecutableCandidates", verifier)
        self.assertIn("workbuddyAppExecutableCandidates", worker)
        self.assertNotIn("/Applications/WorkBuddy", worker)

    def test_windows_build_checks_085_codegen_before_msbuild(self) -> None:
        package = (ROOT / "rn/package.json").read_text(encoding="utf-8")
        script = (ROOT / "rn/scripts/build-windows.ps1").read_text(encoding="utf-8")

        self.assertIn('"codegen:windows:check"', package)
        self.assertEqual(1, package.count("pnpm run codegen:windows:check"))
        self.assertNotIn("pnpm run codegen:windows:check", script)
        self.assertIn("scripts\\update_litellm.py", script)
        self.assertIn("RunCodegenWindows=false", script)
        self.assertIn('"sitecustomize.py"', script)
        self.assertIn("YOUNG_ROUTER_PROXY_PROCESS", script)
        self.assertIn("image_generation_routing_hook", script)

    def test_macos_metro_config_keeps_the_macos_bundle_platform(self) -> None:
        package = json.loads((ROOT / "rn/apps/macos/package.json").read_text(encoding="utf-8"))
        metro = (ROOT / "rn/apps/macos/metro.config.js").read_text(encoding="utf-8")

        self.assertEqual(package["dependencies"]["@babel/runtime"], "7.29.7")
        self.assertIn('platforms: ["ios", "macos", "android"]', metro)
        self.assertIn('require.resolve("@babel/runtime/package.json", { paths: [appRoot] })', metro)
        self.assertIn('"@babel/runtime": babelRuntimeRoot', metro)
        self.assertIn('require.resolve("react/package.json", { paths: [appRoot] })', metro)
        self.assertIn('react: reactRoot', metro)
        self.assertIn('"@react-native/normalize-colors": normalizeColorsRoot', metro)
        self.assertIn('"@react-native/assets-registry": assetsRegistryRoot', metro)
        self.assertIn('const workspaceDependencyStore = path.join(workspaceRoot, "node_modules/.pnpm")', metro)

    def test_macos_entry_initializes_react_native_before_registering_the_app(self) -> None:
        entry = (ROOT / "rn/apps/macos/index.js").read_text(encoding="utf-8")
        initialize_core = 'require("react-native/Libraries/ReactPrivate/ReactNativePrivateInitializeCore");'
        platform_entry = 'require("../../packages/shared/src/platformEntry");'

        self.assertIn(initialize_core, entry)
        self.assertIn(platform_entry, entry)
        self.assertLess(entry.index(initialize_core), entry.index(platform_entry))

    def test_every_checkout_uses_the_stored_line_endings(self) -> None:
        # The shared contract check reads ``types.ts`` and asserts on a
        # multi-line literal, so a host that rewrites line endings on checkout
        # turns a passing check into a failing one. A Windows runner checks out
        # with ``core.autocrlf=true``, and without an ``eol`` rule every text
        # file it writes back carries CRLF. One rule covers the whole tree so
        # no future file has to remember to opt in.
        attributes = (ROOT / ".gitattributes").read_text(encoding="utf-8")

        self.assertIn("* text=auto eol=lf", attributes)

    def test_the_react_native_cli_is_a_declared_workspace_dependency(self) -> None:
        # ``use_native_modules!`` runs the community CLI from the host app's
        # own directory to discover native modules. The CLI is only an optional
        # peer of ``react-native``, and pnpm keeps an optional peer private to
        # its store entry, so nothing provides it after a clean install and
        # ``pod install`` fails at the Podfile's ``use_native_modules!`` with
        # "Invalid `Podfile` file: exit.". The macOS autolinking path also
        # resolves ``cli-platform-ios`` from the same directory to build the
        # ``macos`` project entry, so both are declared here rather than
        # relying on a stale ``node_modules`` tree.
        package = json.loads((ROOT / "rn/package.json").read_text(encoding="utf-8"))
        dev_dependencies = package["devDependencies"]

        self.assertEqual(dev_dependencies["@react-native-community/cli"], "20.0.0")
        self.assertEqual(
            dev_dependencies["@react-native-community/cli-platform-ios"], "20.0.0"
        )
        lockfile = (ROOT / "rn/pnpm-lock.yaml").read_text(encoding="utf-8")
        self.assertIn("'@react-native-community/cli':", lockfile)
        self.assertIn("'@react-native-community/cli-platform-ios':", lockfile)
        # The installer must not patch the autolinking itself: the failure was
        # a missing declaration, and a Podfile that carried its own config
        # command would hide the next missing one.
        podfile = (ROOT / "rn/apps/macos/macos/Podfile").read_text(encoding="utf-8")
        self.assertIn("use_native_modules!", podfile)

    def test_the_vendor_bootstrap_generates_the_fbreactnativespec_header(self) -> None:
        # ``React-Fabric`` and fourteen other pods include
        # ``FBReactNativeSpec/FBReactNativeSpecJSI.h``. That directory is listed
        # in the vendored fork's ``.gitignore`` and written by the package's own
        # ``prepack`` script, so it ships in the published npm tarball and never
        # appears in a Git checkout — which is what this repository vendors:
        #
        #   NativeAnimatedNodesManager.h:13:10: fatal error:
        #   'FBReactNativeSpec/FBReactNativeSpecJSI.h' file not found
        #
        # No header search path can repair that, because the file does not exist.
        # The bootstrap runs the generator instead.
        bootstrap = (ROOT / "rn/scripts/bootstrap-rnmacos-085.mjs").read_text(encoding="utf-8")

        self.assertIn("generateFBReactNativeSpecIOS.js", bootstrap)
        self.assertIn("generateFBReactNativeSpec(result.packageDirectory, manifest.commit)", bootstrap)
        self.assertIn("FBReactNativeSpecJSI.h", bootstrap)
        # Only the codegen half may run: ``prepack`` also copies the monorepo
        # README over the package's own, which modifies a tracked file and makes
        # the vendor verification below it fail.
        self.assertNotIn("scripts/prepack.js", bootstrap)
        # The generator is run from the package directory, which is where its own
        # ``package.json`` and ``codegenConfig`` live.
        self.assertIn("run(process.execPath, ['-e', script], packageDirectory)", bootstrap)
        # The checkout must still verify as the pinned commit after generating.
        self.assertGreaterEqual(bootstrap.count("verifyVendor()"), 3, "verify after generating too")
        # The header is about 400 KB and a dozen pods include it, so its mtime
        # moving is what makes a repeat build recompile all of them.  Its only
        # input is the vendored package, which `verifyVendor` has just proven is
        # the pinned commit, so a header stamped with that same commit is left
        # alone; a refreshed vendor or a missing header regenerates it.
        guard = bootstrap.index("if (existsSync(generated) && existsSync(stamp)")
        generating = bootstrap.index("run(process.execPath, ['-e', script], packageDirectory)")
        self.assertLess(guard, generating, "an existing header must short-circuit the generator")
        # The stamp records the commit the header came from, which is what makes
        # a vendor refresh regenerate instead of reusing a stale header.
        self.assertIn("writeFileSync(stamp, `${pinnedCommit}\\n`, 'utf8')", bootstrap)

    def test_the_dev_loop_never_carries_a_change_the_deploy_owns(self) -> None:
        # The fast loop exists because a repeat deploy costs ~104 s and almost
        # none of it is about the change under test.  Three things keep it from
        # becoming a way to ship an unverified bundle:
        #
        #   * a native source compiles into the host executable, so it cannot be
        #     carried by copying files -- it is refused rather than half-applied;
        #   * the deploy stays the only thing that builds, signs, installs, and
        #     re-checks upstream releases, and the shared stop policy stays the
        #     only thing that signals a process; and
        #   * both halves sync before the one restart, so a window never runs
        #     against a Core from a different revision of the same change.
        script = (ROOT / "scripts" / "dev-loop-macos.sh").read_text(encoding="utf-8")

        # A message that names the deploy is not an invocation, so only
        # executable lines count; the tips all say "run the deploy next".
        for deploy_only in (
            "build-and-install-macos.sh",
            "codesign",
            "xcodebuild",
            "update-litellm.sh",
            "pkill",
            "kill",
        ):
            for number, line in enumerate(script.splitlines(), start=1):
                body = line.strip()
                if not body or body.startswith("#") or body.startswith("echo "):
                    continue
                self.assertNotIn(
                    deploy_only,
                    body,
                    f"scripts/dev-loop-macos.sh:{number} does the deploy's work: {body}",
                )

        # A native change is refused, and only after naming what needs a build.
        self.assertLess(
            script.index("native sources are newer than the installed host"),
            script.index("refusing to sync the rest"),
        )
        self.assertIn('-type f -newer "$host_executable"', script)
        self.assertIn('-name Pods -o -name build', script)
        # Only this host's native sources gate a macOS sync: an unrelated
        # Windows edit cannot change what a macOS window shows.
        self.assertNotIn("apps/windows/windows", script)
        self.assertNotIn("apps/windows/src/native", script)

        # One exclusion list, read by both the staleness comparison and the
        # sync.  Two lists that must agree would drift into a tree that reads as
        # permanently stale, or -- with `--delete` -- into deleting a staged
        # adapter mid-sync.
        self.assertIn("CORE_SYNC_EXCLUDES=(", script)
        self.assertEqual(script.count("CORE_SYNC_EXCLUDES[@]"), 2)
        for staged in ("modelprint", "llm-fingerprint-detector", "connect-workbuddy", "dsh-vision-router", "our-free-model", "antigravity-proxy"):
            self.assertIn(f"--exclude '{staged}'", script)

        # One restart, after both halves, through the shared stop policy.
        #
        # The Metro branch is the one exception and it is not the sync: it does
        # not carry a change into the app, it points the app at a dev server
        # that is about to be started, so its restart is what makes the override
        # visible and the sync path still restarts exactly once.
        restart_line = 'if ! "$RESTART_APP"'
        metro_start = script.index('if [[ "$MODE" == "metro" ]]; then')
        metro_end = script.index("\nfi\n", metro_start)
        sync_script = script[:metro_start] + script[metro_end:]
        self.assertEqual(script.count(restart_line), 2)
        self.assertEqual(sync_script.count(restart_line), 1)
        self.assertEqual(script[metro_start:metro_end].count(restart_line), 1)
        auto_branch_start = script.index("  auto|buildrestart)")
        auto_branch_end = script.index("esac", auto_branch_start)
        self.assertIn("sync_python", script[auto_branch_start:auto_branch_end])
        self.assertIn("sync_js", script[auto_branch_start:auto_branch_end])
        self.assertGreater(sync_script.index(restart_line), auto_branch_end - (metro_end - metro_start))

    def test_the_windows_loop_carries_javascript_and_reads_the_app_window(self) -> None:
        # The Windows host builds in a copy of its own (node_modules cannot live
        # on the Mac share), so the loop's two jobs are named in one place: carry
        # the JavaScript surface into the installed package, and read the window
        # back.  A native source is refused by name, because the exe is the only
        # thing that can carry it.
        script = (ROOT / "scripts" / "dev-loop-windows.ps1").read_text(encoding="utf-8")
        # A comment naming a flag is not an invocation of it.
        executable = "\n".join(
            line for line in script.splitlines() if line.strip() and not line.lstrip().startswith("#")
        )
        self.assertIn("YOUNG_ROUTER_WINDOWS_TREE", script)
        self.assertIn("node_modules", script)
        self.assertIn("index.windows.bundle", script)
        self.assertIn("rn\\scripts\\build-windows.ps1", script)
        self.assertIn("rn\\scripts\\patch-react-native-windows.mjs", script)
        self.assertIn("Windows build helper changes", script)
        self.assertIn("$windowsBuildChanged.Count -gt 0", script)
        self.assertIn("shell:AppsFolder", script)
        self.assertIn("native sources the host executable cannot carry", script)
        self.assertIn("pnpm run build:windows", script)
        self.assertIn("-AllowStaleNative", script)
        # The bundle lands in the package the running host loads it from, and
        # the restart is the last thing the sync does.
        self.assertIn("Join-Path $installDirectory 'YoungRouter\\Bundle'", script)
        self.assertLess(script.index("index.windows.bundle"), script.index("shell:AppsFolder"))

        # One Metro server answers every run.  ``react-native bundle`` starts
        # Metro, builds the whole graph and exits, and its ``--reset-cache``
        # discarded the transform cache first -- measured 109 s per edit, of
        # which 3 s was the bundle.  A server left running answers the same
        # bundle in 0-1 s and 3 s after an edit.
        self.assertNotIn("--reset-cache", executable)
        self.assertIn("$MetroBase/status", script)
        self.assertIn("index.bundle?platform=windows&dev=false&minify=false", script)

        # A machine that has never built has no working copy, and the checkout
        # may be on its own disk (debug in place) or behind a shared folder
        # (it cannot hold node_modules, so copy it once).  The share is found
        # by its reparse point, not its drive letter: Parallels mounts one on a
        # fixed drive that reports ``Fixed``.
        self.assertIn("function Test-SharedPath", script)
        self.assertIn("[System.IO.FileAttributes]::ReparsePoint", script)
        self.assertNotIn("DriveType", script)
        self.assertIn("debugging the checkout in place", script)
        self.assertIn("[switch]$InitTree", script)
        self.assertIn("[switch]$Install", script)
        self.assertIn("/XD node_modules .staging-cache .venv __pycache__ .pytest_cache Pods", script)

        # The loop is reachable the way every other task is, and its switches
        # travel through pnpm's argument separator.
        scripts = json.loads((ROOT / "rn" / "package.json").read_text(encoding="utf-8"))["scripts"]
        self.assertEqual(scripts["dev:windows"], "pwsh ../scripts/dev-loop-windows.ps1")
        self.assertEqual(scripts["dev:macos"], "../scripts/dev-loop-macos.sh")
        self.assertIn("[switch]$StopMetro", script)
        # The server appends how to fetch its own source map.  A file bundle that
        # carries those two lines is not what ``react-native bundle`` writes, and
        # the Release host aborts on it with no red box to say why.
        self.assertIn("'^//# sourceMappingURL='", script)
        self.assertIn("'^//# sourceURL='", script)
        # A wedge or a duplicate would each cost the whole graph, so both the
        # reuse probe and the replacement run through one instance per port.
        self.assertIn("function Stop-MetroServer", script)
        self.assertIn("Stop-MetroServer | Out-Null", script)
        # Assets are copied only from the roots the packager mirrors; recursing
        # ``rn\apps`` walked every file in ``node_modules`` on each run.
        self.assertIn("'packages\\shared\\src'", script)
        self.assertNotIn("Join-Path $packagerRoot 'apps')", script)

        reader = (ROOT / "scripts" / "windows-ui.ps1").read_text(encoding="utf-8")
        # A Chinese element name from Git Bash and a click on an unfocused
        # window are the two failures this reader exists to prevent.
        self.assertIn("NameB64", reader)
        self.assertIn("AttachThreadInput", reader)
        self.assertIn("CopyFromScreen", reader)
        self.assertIn("GetWindowRect", reader)
        # A synthetic wheel only reaches a composition island after a synthetic
        # move, and these panes ignore SetScrollPercent while answering Scroll.
        self.assertIn("0x0800", reader)
        self.assertIn("ScrollAmount]::LargeIncrement", reader)

    def test_the_prepared_windows_wheel_patch_is_guarded_and_wired_into_source_builds(self) -> None:
        # A wheel detent has to move what the rest of Windows moves, and RNW's
        # own mapping hands the raw delta to the tracker and eases every event.
        # The source build is allowed only when the matching incremental RNW
        # output is already present: a fresh tree must fail before it starts an
        # hours-long full RNW build.
        patch = (ROOT / "rn" / "scripts" / "patch-react-native-windows.mjs").read_text(encoding="utf-8")
        self.assertIn("SPI_GETWHEELSCROLLLINES", patch)
        self.assertIn("WHEEL_DELTA", patch)
        self.assertIn("c_scrollerLineDelta", patch)
        self.assertIn("scrollLeft(wheelDelta, false)", patch)
        self.assertIn("scrollDown(-wheelDelta, false)", patch)
        self.assertIn("is not the shape this script rewrites", patch)
        self.assertIn("GetSystemWheelScrollLines", patch)

        build = (ROOT / "rn" / "scripts" / "build-windows.ps1").read_text(encoding="utf-8")
        self.assertIn("patch-react-native-windows.mjs", build)
        self.assertIn("--root $ProjectRoot", build)
        self.assertIn("node_modules\\react-native-windows\\target\\$WindowsArchName\\Release\\Microsoft.ReactNative\\Microsoft.ReactNative.dll", build)
        self.assertIn("RNW source-build output is missing", build)
        self.assertIn("UseExperimentalNuget=true", build)
        self.assertNotIn("UseExperimentalNuget=false", build)
        self.assertNotIn("_WindowsAppSDKFoundationPlatform", build)
        self.assertLess(build.index("RNW source-build output is missing"), build.index("pnpm run build"))
        self.assertLess(build.index("patch-react-native-windows.mjs"), build.index("pnpm run build"))
        self.assertIn('if ($LASTEXITCODE -ne 0) { throw "React Native Windows host build failed." }', build)
        # The shipped binary is the prepared source build, swapped in after the
        # NuGet host build and only when both report the same version.
        self.assertIn("does not match the packaged RNW", build)
        # A machine without the prepared DLL must be able to build something:
        # the opt-out is explicit, and nothing claims the mapping for it.
        self.assertIn("[switch]$AllowUpstreamWheel", build)
        self.assertIn("YOUNG_ROUTER_ALLOW_UPSTREAM_WHEEL", build)
        self.assertIn("Building with upstream React Native Windows", build)
        # The other answer to the same gap is to carry the prepared build over.
        # It is installed before the gate reads it, and only after the artifact's
        # digest and the tree's RNW release both agree.
        self.assertIn("[string]$FetchPrebuilt", build)
        self.assertIn("$WheelInstaller install --root $ProjectRoot --arch $WindowsArchName", build)
        self.assertLess(
            build.index("$WheelInstaller install"),
            build.index("RNW source-build output is missing"),
        )
        self.assertIn("Copy-Item -LiteralPath $ReactNativeTargetDll -Destination $PackagedReactNativeDll -Force", build)

    def test_the_prepared_wheel_build_can_be_carried_to_another_machine(self) -> None:
        # Only one machine can produce the wheel-patched RNW binary (a source
        # build of it is half an hour and yields no PRI), so the others copy it.
        # A hand copy is how a tree ends up linking a DLL from a different RNW
        # release: the host calls it by ABI, so the mistake shows up as a wrong
        # scroll distance or a crash, never as a build error.  The tool therefore
        # carries a digest and the release it was built from, and refuses both
        # kinds of mismatch.
        tool = (ROOT / "rn" / "scripts" / "react-native-windows-wheel.mjs").read_text(encoding="utf-8")

        self.assertIn("createHash(\"sha256\")", tool)
        self.assertIn("is not the recorded one", tool)
        self.assertIn("was built from React Native Windows", tool)
        self.assertIn("this tree stages", tool)
        # An interrupted copy must not leave a half-written DLL for the build.
        self.assertIn("`${target}.incoming`", tool)
        self.assertLess(tool.index("verify(bytes, manifest)"), tool.index("renameSync(temporary, target)"))

        manifest = json.loads((ROOT / "rn" / "scripts" / "react-native-windows-wheel.json").read_text(encoding="utf-8"))
        recorded = manifest["artifacts"]["ARM64"]
        self.assertEqual(recorded["reactNativeWindows"], "0.85.0-preview.2")
        self.assertEqual(len(recorded["sha256"]), 64)
        self.assertGreater(recorded["bytes"], 1024 * 1024)

    def test_every_windows_path_uses_the_platform_spelling_a_build_creates(self) -> None:
        # React Native Windows puts its output under
        # ``target\$(Platform)\$(Configuration)`` and MSBuild uses the solution
        # configuration's platform verbatim, so the directory is ``x64`` -- not
        # the ``X64`` an uppercased comparison value produces.  Comparing on the
        # uppercased form is fine; naming a path after it points the build at a
        # tree no build creates, which only shows up when someone builds x64.
        build = (ROOT / "rn/scripts/build-windows.ps1").read_text(encoding="utf-8")

        self.assertIn('$WindowsArchName = if ($WindowsArch -eq "ARM64") { "ARM64" } else { "x64" }', build)
        for path in (
            'node_modules\\react-native-windows\\target\\$WindowsArchName\\Release',
            'windows\\$WindowsArchName\\Release',
            'bin\\$WindowsArchName\\Release\\YoungRouter',
        ):
            self.assertIn(path, build)
            self.assertNotIn(path.replace("$WindowsArchName", "$WindowsArch"), build)
        # The CLI and the wheel installer are given the same spelling as the
        # directories, because both of them name one.
        self.assertIn('"--arch", $WindowsArchName', build)
        self.assertIn("--arch $WindowsArchName --from $FetchPrebuilt", build)

        loop = (ROOT / "scripts" / "dev-loop-windows.ps1").read_text(encoding="utf-8")
        self.assertIn("$arch = if ($env:YOUNG_ROUTER_WINDOWS_ARCH -eq 'ARM64') { 'ARM64' } else { 'x64' }", loop)
        self.assertNotIn("ToUpperInvariant()", loop)

        tool = (ROOT / "rn" / "scripts" / "react-native-windows-wheel.mjs").read_text(encoding="utf-8")
        self.assertIn('/^arm64$/i.test(requestedArch)', tool)
        self.assertIn('/^x64$/i.test(requestedArch)', tool)
        self.assertNotIn(".toUpperCase()", tool)

    def test_the_js_loop_reloads_the_bundle_in_place_and_only_from_a_known_good_one(self) -> None:
        # A UI edit's shortest path is a reload, not a restart: `RCTHost`
        # registers itself as a reload listener in every configuration, and a
        # reload re-reads the bundle URL and rebuilds the JS instance while Core
        # and the proxy keep running.  Two properties keep that from turning
        # into a host that will not start:
        #
        #   * a Release host has no red box, so a bundle that fails to compile
        #     reaches `RCTFatal` and aborts.  `--metro` fetches the bundle and
        #     `--reload` probes it before either points the app at it, and the
        #     restart that makes the override visible happens only after that;
        #   * the override outlives a crash, so the host itself drops it when a
        #     bundle load fails -- otherwise one bad edit would make every later
        #     launch abort before a window could be used to undo it.
        script = (ROOT / "scripts" / "dev-loop-macos.sh").read_text(encoding="utf-8")
        app_delegate = (ROOT / "rn/apps/macos/macos/YoungRouter-macOS/AppDelegate.mm").read_text(
            encoding="utf-8"
        )

        # The reload trigger is a link the app answers by reloading, and it is
        # dispatched on the main queue the way the route links are.
        self.assertIn('RELOAD_URL="young-router://reload"', script)
        self.assertIn('[url host] isEqualToString:@"reload"]', app_delegate)
        self.assertIn('RCTTriggerReloadCommandListeners(@"young-router reload link")', app_delegate)
        self.assertIn("#import <React/RCTReloadCommand.h>", app_delegate)

        # Both entry points prove the bundle compiles before the app can load
        # it: the fetch in `--metro` precedes the override write, and the probe
        # in `--reload` precedes the link.
        metro_start = script.index('if [[ "$MODE" == "metro" ]]; then')
        metro_end = script.index("\nfi\n", metro_start)
        metro = script[metro_start:metro_end]
        self.assertLess(metro.index('status="$(curl -s -o'), metro.index("defaults write young.router.app MetroServerURL"))
        self.assertLess(metro.index("defaults write young.router.app MetroServerURL"), metro.index('"$RESTART_APP"'))
        # `dev=false`: this bundle runs inside a Release host, and `__DEV__` is
        # what arms the renderer's "Event cannot be both direct and bubbling"
        # check.  The generated AppKit picker and segmented control configs
        # declare `topChange` directly while the macOS base config declares it as
        # bubbling, so a dev bundle aborts on first render and the window shows
        # nothing -- a loop that cannot show what it changed.  The packaged
        # bundle is built without `__DEV__`, so the loop serves that same shape.
        self.assertIn("dev=false&minify=false", metro)
        self.assertNotIn("dev=true", metro.split('METRO_URL="', 1)[1].split("\\n", 1)[0])

        reload_start = script.index('if [[ "$MODE" == "reload" ]]; then')
        reload_end = script.index("\nfi\n", reload_start)
        reload = script[reload_start:reload_end]
        self.assertLess(reload.index('status="$(curl -s -o'), reload.index('open "$RELOAD_URL"'))
        # A stopped Metro is refused rather than reloaded against, because the
        # failure would abort the host rather than leave a red box on screen.
        self.assertIn('if [[ "$status" != "200" ]]; then', reload)
        # The reload restarts nothing: Core and the proxy must outlive it.
        self.assertNotIn("$RESTART_APP", reload)

        # The override is dropped on a failed load, before the abort, so the next
        # launch is the packaged bundle again.
        self.assertIn("RCTJavaScriptDidFailToLoadNotification", app_delegate)
        clear = app_delegate.split("- (void)clearMetroOverrideWhenBundleFails:", 1)[1].split(
            "- (void)installNativeStatusItem", 1
        )[0]
        self.assertLess(clear.index('removeObjectForKey:@"MetroServerURL"'), clear.index("synchronize"))
        # Only a host that opted into Metro installs the observer, so a Release
        # host that never used the loop keeps its stock failure path.
        self.assertIn('if (defaults && [defaults stringForKey:@"MetroServerURL"] == nil) {', clear)

    def test_the_isolated_proxy_loop_runs_the_checkout_not_the_bundle(self) -> None:
        # The data-plane loop starts a second proxy from the checkout's
        # `young_router/` on a scratch port and a scratch runtime root.  Three
        # properties make it useful rather than merely fast: the checkout's tree
        # wins `sys.path`, or an edit would be invisible; nothing it writes lands
        # in the user's `~/.young-router`, or a probe would rewrite real routing
        # state; and it never reaches the installed tree, so the app beside it
        # keeps serving whatever it was serving.
        script = (ROOT / "scripts" / "dev-loop-macos.sh").read_text(encoding="utf-8")

        self.assertIn('export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"', script)
        self.assertIn('export YOUNG_ROUTER_HOME="$RUN_ROOT"', script)
        self.assertIn('export LITELLM_RUNTIME_ROOT="$RUN_ROOT"', script)
        # The scratch document is the publishable example, never the real one:
        # a user's configuration holds provider keys, and a temporary directory
        # is not where those belong.
        self.assertIn('cp "$ROOT/config.example.yaml" "$RUN_ROOT/runtime/config.yaml"', script)

        proxy_start = script.index('if [[ "$MODE" == "proxy" ]]; then')
        proxy_end = script.index("exec \"$CORE_ROOT/runtime/bin/python\" -m young_router.proxy.macos_proxy", proxy_start)
        proxy_block = script[proxy_start:proxy_end]
        # The branch ends in `exec`, so the sync and restart below it are
        # unreachable from here -- the app is never disturbed.
        self.assertNotIn("$CORE/young_router", proxy_block)
        self.assertNotIn("rsync", proxy_block)
        self.assertIn("\nfi", script[proxy_end:])

    def test_the_macos_native_build_passes_the_architecture_as_an_argument(self) -> None:
        # The Pods project pins ``ARCHS = "$(ARCHS_STANDARD_64_BIT)"`` in its own
        # build settings, and a value written into a project is overridden only
        # by a command-line argument -- an environment variable does not reach
        # it.  Without the argument xcodebuild compiles an x86_64 slice for every
        # pod that the installed bundle never contains, which was most of a
        # repeat build's native time.  The vendored CLI forwards only
        # `-configuration` and `-scheme`, so the script drives xcodebuild itself.
        script = (ROOT / "scripts/build-and-install-macos.sh").read_text(encoding="utf-8")

        self.assertNotIn('node "$RNMACOS_CLI" build-macos', script)
        self.assertIn('ARCHS="$ARCH"', script)
        self.assertIn("ONLY_ACTIVE_ARCH=YES", script)
        build = script.index('xcodebuild -workspace "$APP_ROOT/macos/YoungRouter.xcworkspace" \\')
        arch_argument = script.index('ARCHS="$ARCH"', build)
        self.assertLess(build, arch_argument, "the architecture is an argument to the build")
        # The architecture the bundle is built for is the same one its runtime
        # and its Vision helper are built for.
        self.assertIn('"$ARCH-apple-macosx14.0"', script)


if __name__ == "__main__":
    unittest.main()
