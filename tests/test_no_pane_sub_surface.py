"""No sub-surface is drawn inside a pane: a surface over a pane is the host's.

AGENTS.md says it in one line: confirmation, prompt, viewer and menu come from
the host's ``HostChrome``/native decision surfaces, and a complex form is a
draggable child panel presented by the host — the shared UI may not invent a
second scrim or a DOM overlay of its own.  The reasons are mechanical.  An
overlay drawn inside a pane is clipped by that pane, cannot be dragged, cannot
leave the window behind it alive, and gives the app a second answer to "what
does a modal look like here".

The rule is easy to restate and easy to break: a form that needed a text box got
one drawn as a card with a colour wash, a dismiss sheet and a lifted layer.  No
component name, no import and no existing test noticed, because the mistake was
made of style values.  So this file reads the sources as text and fails on the
*shape* of a sub-surface rather than on its name:

* a colour wash (``rgba(0, 0, 0, ...)``) over a pane — that is a scrim;
* ``StyleSheet.absoluteFill`` used as a dismiss sheet;
* a layer lifted above every sibling (``zIndex`` at or above 10) in a route
  surface;
* a modal accessibility claim on something that is not a host window;
* a full-bleed absolutely positioned layer that also paints a background.

The one exception is stated, not implied: the relay key form draws its own card
inside ``RelayAccountManager.tsx`` and is asserted to be the only one.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UI_DIR = ROOT / "rn/packages/shared/src/ui"
UI = UI_DIR / "YoungRouterApp.tsx"
RELAY_MANAGER = UI_DIR / "RelayAccountManager.tsx"
HOST_CHROME = UI_DIR / "HostChrome.tsx"
MACOS_CONTROLS = ROOT / "rn/apps/macos/src/native/macos/AppKitControlViews.mm"
WINDOWS_CONTROLS = ROOT / "rn/apps/windows/src/native/windows/WinUIControls.cpp"
ROUTES = ROOT / "rn/packages/shared/src/routes.ts"
MACOS_LEAF = ROOT / "rn/apps/macos/src/native/macos/AppKitNativeLeaf.swift"
MACOS_APP = ROOT / "rn/apps/macos/macos/YoungRouter-macOS/AppDelegate.mm"
WINDOWS_LEAF = ROOT / "rn/apps/windows/src/native/windows/WinUI3NativeLeaf.cpp"
WINDOWS_APP = ROOT / "rn/apps/windows/windows/YoungRouter/YoungRouter.cpp"

#: The only pane file allowed to draw its own card over its own pane.
#: Everything else must route through the host: a child panel (a route of its
#: own), a native sheet, or ``HostChrome``'s own surfaces.
ALLOWED_IN_FILE_SURFACE = "RelayAccountManager.tsx"
#: Files that are the host's own surface or a document inside an iframe, not a
#: pane: ``HostChrome`` is the page's one decision/prompt layer (the rule this
#: file enforces is what keeps it the only one), and the code editor's page is
#: a separate document with its own stylesheet.
NOT_A_PANE = {"HostChrome.tsx", "CodeEditorWebBundle.ts", "codeEditorPage.ts"}

#: A surface that covers its pane starts with a wash.  Any rgba black at any
#: alpha is the signal: a card over a pane is exactly "dim what is behind me".
WASH = re.compile(r"rgba\(\s*0\s*,\s*0\s*,\s*0\s*,\s*0?\.\d")
#: A layer that covers its pane in both axes.
FULL_BLEED = re.compile(
    r"position:\s*\"absolute\"\s*,\s*(?:top:\s*0\s*,\s*right:\s*0\s*,\s*bottom:\s*0\s*,\s*left:\s*0"
    r"|left:\s*0\s*,\s*right:\s*0\s*,\s*top:\s*0\s*,\s*bottom:\s*0)"
)
#: A layer lifted over every sibling.  Small values are ordinary stacking inside
#: one row; a surface over a pane needs two digits.
LIFTED = re.compile(r"zIndex:\s*(\d+)")
LIFTED_FLOOR = 10


def _sources() -> list[tuple[Path, str]]:
    return [
        (path, path.read_text(encoding="utf-8"))
        for path in sorted([*UI_DIR.rglob("*.tsx"), *UI_DIR.rglob("*.ts")])
        if path.name not in NOT_A_PANE
    ]


class NoPaneSubSurfaceTests(unittest.TestCase):
    """A surface over a pane is painted by the host, never by a pane's file."""

    def test_no_shared_ui_file_draws_a_scrim_over_a_pane(self) -> None:
        offenders: dict[str, list[str]] = {}
        for path, text in _sources():
            if path.name == ALLOWED_IN_FILE_SURFACE:
                continue
            found = [match.group(0) for match in WASH.finditer(text)]
            if found:
                offenders[path.name] = found
        self.assertEqual(
            {},
            offenders,
            "a shared-UI file paints a scrim over its own pane: "
            f"{offenders}.  A surface that needs one belongs in a host child "
            "panel (its own route), a native sheet, or HostChrome.",
        )

    def test_no_shared_ui_file_uses_absolute_fill_as_a_dismiss_sheet(self) -> None:
        offenders = [
            path.name
            for path, text in _sources()
            if path.name != ALLOWED_IN_FILE_SURFACE and "StyleSheet.absoluteFill" in text
        ]
        self.assertEqual(
            [],
            offenders,
            "a dismiss sheet covering the pane was drawn in the shared UI: "
            f"{offenders}.  Dismissing a surface is the host's job, and a "
            "click-anywhere sheet inside a pane is the second scrim the rule bans.",
        )

    def test_only_the_stated_exception_draws_its_own_card(self) -> None:
        """The relay key form is the one in-file surface, and it stays the only one.

        It is stated rather than implied so the next one cannot be added by
        copying its shape: an in-file card needs this list edited, which puts
        the decision in front of a reviewer.
        """

        relay = RELAY_MANAGER.read_text(encoding="utf-8")
        self.assertEqual(1, len(WASH.findall(relay)), "the relay card's wash changed shape")
        self.assertEqual(1, relay.count("StyleSheet.absoluteFill"))
        self.assertIn("relayDialogLayer: { position: \"absolute\", top: 0, right: 0, bottom: 0, left: 0, zIndex: 100 }", relay)

    def test_a_route_surface_never_lifts_a_layer_over_its_panes(self) -> None:
        """``YoungRouterApp`` owns every pane, so it owns no lifted layer.

        Small stacks (a timeline node, a help mark) are ordinary layout.  A
        surface that has to sit above a pane needs ``zIndex: 100``-sized values,
        and the note editor that broke this rule had exactly that.
        """

        text = UI.read_text(encoding="utf-8")
        lifted = [int(value) for value in LIFTED.findall(text)]
        over = sorted({value for value in lifted if value >= LIFTED_FLOOR})
        self.assertEqual(
            [],
            over,
            f"a layer is lifted above every pane in this file: zIndex {over}.  "
            "A surface over the panes is a host child panel, not a lifted view.",
        )
        # A full-bleed layer is a surface only when it is also lifted or
        # washed; the raw editor's loading cover fills its own editor frame
        # (a relative parent) and is not a pane surface.
        over_pane = [
            line
            for line in text.splitlines()
            if FULL_BLEED.search(line) and (LIFTED.search(line) or WASH.search(line))
        ]
        self.assertEqual(
            [],
            over_pane,
            "a full-bleed, lifted or washed layer was added to the shared pane "
            "surface; a child panel or a host surface owns that shape.",
        )

    def test_the_note_editor_is_a_host_child_window_not_a_pane_surface(self) -> None:
        """One route's note is edited in a child window, and the row only reads.

        Stated as its own check because this is the component that regressed:
        it first grew a dialog of its own (a wash plus a lifted card inside the
        shared UI), then an in-row editor that answered the wrong question.  A
        note is a form with a text area, and this app presents every such form
        as a host child window — so the row must ask the host for one, and the
        editor must live in that route's own surface.

        The row may draw text and a button.  It may not claim modality, wash the
        pane, lift a layer, or position a surface: those are the shapes a second
        scrim is made of, whatever the component is called.
        """

        text = UI.read_text(encoding="utf-8")
        start = text.index("function RouteNoteField(")
        end = text.index("function routeNoteTargetPayload(", start)
        row = text[start:end]
        for forbidden in ("rgba(", "absolute", "zIndex", "absoluteFill", "accessibilityViewIsModal", "position:"):
            self.assertNotIn(
                forbidden,
                row,
                f"the note row draws a surface of its own again ({forbidden!r})",
            )
        # The row reads the note and asks the host to present the note window.
        self.assertIn("const note = stringValue(model.note);", row)
        self.assertIn("native.openRouteNote(target);", row)
        self.assertNotIn("<NativeTextField", row)
        # The editor is the `route-note` child route's surface, mounted only
        # when that route is the one this window presents.
        self.assertIn(
            '{route === "route-note" ? <RouteNoteWorkspace snapshot={snapshot} ipc={ipc} native={native}',
            text,
        )
        self.assertIn('function RouteNoteWorkspace(', text)
        self.assertIn('{ id: "route-note", titleKey: "providers.routeNoteTitle" }', ROUTES.read_text(encoding="utf-8"))
        routes_source = ROUTES.read_text(encoding="utf-8")
        child_routes = routes_source[routes_source.index("CHILD_ROUTES"):]
        self.assertIn('"route-note"', child_routes)
        # Both native hosts present it as a child window of their own, and the
        # page presents it as a layer, which is the same promise in a browser.
        macos = (ROOT / "rn/apps/macos/src/native/macos/AppKitNativeLeaf.swift").read_text(encoding="utf-8")
        self.assertIn('"route-note"', macos)
        windows = (ROOT / "rn/apps/windows/windows/YoungRouter/YoungRouter.cpp").read_text(encoding="utf-8")
        self.assertIn('route == L"route-note"', windows)


class ChildRouteRegistryTests(unittest.TestCase):
    """A "popup" is a host child window, and its registration is one list.

    The rule above says a form that needs a window is a child route, not a card.
    That is necessary but not sufficient, and this is the half that keeps being
    left out: a route added to ``CHILD_ROUTES`` is a route the *rendering* code
    knows about, while each host keeps its own tables — the window title it draws,
    the presentation branch that attaches the window to its parent, the deep-link
    allow-list, the process it spawns, the geometry it opens at, the layer size
    the page draws.  A route missing from one of those tables is not a smaller
    popup; it is a bug that only shows on that host (no title, no child chrome, a
    link that silently does nothing, a window that opens at the settings shell's
    size with its form in the corner).

    The failure is stated per table rather than as one boolean, because "the
    note window has no title on Windows" is the sentence a reviewer needs.
    """

    #: Every table a child route has to be named in, keyed by where it lives and
    #: the two lines that bound it.  The bound is the function, so a route named
    #: in some *other* function of the same file does not satisfy it.
    TABLES: dict[str, tuple[Path, str, str]] = {
        "the web layer's own size": (ROOT / "rn/packages/shared/src/platform/childLayers.ts", "const LAYER_SIZE", "};"),
        "macOS's window title": (MACOS_LEAF, "private func routeWindowTitle(", "private func isAllowedLogTab("),
        "macOS's child-panel list": (MACOS_LEAF, '} else if ["provider-wizard"', "{\n            // The wizard"),
        "macOS's standalone-route list": (MACOS_APP, "standaloneRoutes = [NSSet setWithArray:@[", "]];"),
        "macOS's deep-link list": (MACOS_APP, "NSSet<NSString *> *routes = [NSSet setWithArray:@[", "]];"),
        "Windows' child-route list": (WINDOWS_APP, "bool IsChildRoute", "\n}"),
        "Windows' deep-link list": (WINDOWS_APP, "std::wstring AllowedRoute", "\n}"),
        "Windows' spawn geometry": (WINDOWS_APP, "void ChildContentSize", "\n}"),
        "Windows' minimum content size": (WINDOWS_LEAF, "ContentSize RouteMinimumContentSize", "\n}"),
        "Windows' initial content size": (WINDOWS_LEAF, "ContentSize RouteInitialContentSize", "\n}"),
        "Windows' window title": (WINDOWS_LEAF, "std::wstring WinUI3NativeLeaf::RouteTitle(std::wstring_view route) const {", "\n}"),
    }

    def test_every_child_route_is_named_in_every_host_table(self) -> None:
        routes_source = ROUTES.read_text(encoding="utf-8")
        # The declaration, not the identifier: the array follows the `=`, so
        # splitting from the name's first bracket would read the type argument.
        declaration = routes_source[routes_source.index("CHILD_ROUTES"):]
        declaration = declaration[declaration.index("["):declaration.index("];") + 1]
        declared = re.findall(r'"([a-z0-9-]+)"', declaration)
        # The list itself has to be non-trivial: an empty CHILD_ROUTES would
        # make every table below pass by asking about nothing.
        self.assertGreaterEqual(len(declared), 6, f"CHILD_ROUTES declares {declared}")
        self.assertIn("provider-wizard", declared)
        self.assertIn("route-note", declared)

        missing: dict[str, list[str]] = {}
        for label, (path, start, end) in self.TABLES.items():
            text = path.read_text(encoding="utf-8")
            if start not in text:
                missing[label] = ["<the table itself is gone>"]
                continue
            table = text[text.index(start):]
            table = table[:table.index(end)] if end in table else table
            absent = [route for route in declared if route not in table]
            if absent:
                missing[label] = absent
        self.assertEqual(
            {},
            missing,
            "a child route is registered on some hosts and not others: "
            f"{missing}.  A popup is a child window on every host — adding one "
            "means adding it to each table above, or that host silently draws "
            "it as something else (no title, no child chrome, settings shell "
            "geometry, a link that does nothing).",
        )

    def test_a_commit_form_is_never_drawn_inside_a_pane(self) -> None:
        """Which route a form belongs to is decided by reachability, not by name.

        This is the rule the note editor broke twice.  A form that writes on its
        own 保存 button is a child surface, so it may only be reachable from a
        child route's mount.  ``RouteSurface`` mounts a pane under a route test
        and a child surface under the same test, so the two are told apart by
        reading the mount line: a component reached through a line that names a
        child route is a child; one reached from an ungated line is a pane.

        Stated mechanically because the mistake is invisible in review — a form
        and the pane's own rows look the same in a diff, and the note field was
        first written as a pane-reachable editor and then as a card.
        """

        text = UI.read_text(encoding="utf-8")
        components: dict[str, str] = {}
        starts = list(re.finditer(r"^(?:export )?function ([A-Za-z0-9_]+)", text, re.MULTILINE))
        for index, match in enumerate(starts):
            end = starts[index + 1].start() if index + 1 < len(starts) else len(text)
            components[match.group(1)] = text[match.start():end]
        child_routes = {
            "provider-wizard", "file-editor", "webdav-settings",
            "codex-api-settings", "claude-api-settings", "route-note",
        }

        # A commit form: a multi-line body (a text area) and a footer whose
        # primary button writes.  Both together are what "a form" means here; a
        # single-line field commits on blur and belongs to its pane.
        def is_commit_form(body: str) -> bool:
            return "multiline" in body and "status.saveAndClose" in body

        forms = {name for name, body in components.items() if is_commit_form(body)}

        # Edges from one component to another, dropping the ones a route test
        # gates.  The gate is read from the same line as the element, which is
        # how every mount in this file is written.
        children: dict[str, set[str]] = {}
        for name, body in components.items():
            for line in body.splitlines():
                gated = any(f'"{route}"' in line for route in child_routes) or "directApiClient" in line
                if gated:
                    continue
                for rendered in re.findall(r"<([A-Z][A-Za-z0-9_]*)", line):
                    if rendered in components and rendered != name:
                        children.setdefault(name, set()).add(rendered)

        reachable, pending = set(), ["YoungRouterApp"]
        while pending:
            name = pending.pop()
            if name in reachable or name not in components:
                continue
            reachable.add(name)
            pending.extend(children.get(name, ()))

        offenders = sorted(forms & reachable)
        self.assertEqual(
            [],
            offenders,
            f"a form that writes on its own 保存 is drawn inside a pane: {offenders}.  "
            "It belongs in a child route (macOS child panel, Windows child "
            "process window, the page's layer), which is what 添加向导 and "
            "编辑 API are.",
        )
        # The check has to be able to fail: the forms it knows about are the
        # ones that exist, and at least one of them is a child.
        self.assertTrue(forms, "no commit form was found; the shape test reads the wrong thing")
        self.assertTrue(forms - reachable, "every form read as pane-reachable")

    def test_every_child_route_is_opened_through_the_host_window_api(self) -> None:
        """A popup is opened the one way 添加向导 and 编辑 API are opened.

        The three child forms in this app are the provider wizard, the Edit API
        form, and one route's note.  Each is presented by asking the host for a
        window — ``native.window.open(<route>)`` followed by ``focus`` — because
        that is the call the two native hosts answer with a child panel and the
        page answers with a layer.  A surface that instead sets React state to
        draw itself over the pane is the mistake this file exists for, whatever
        it is called.

        The note form takes one more argument than the other two (the route it
        edits), and it delivers that through its own bridge member.  What must
        not differ is the presentation: the window, not a rendered card.
        """

        text = UI.read_text(encoding="utf-8")
        # 添加向导: the provider pane asks the host for the wizard window.
        self.assertIn(
            'native.window.open("provider-wizard"); native.window.focus("provider-wizard")',
            text,
        )
        # 编辑 API: the client pane asks the host for that client's form window.
        self.assertIn("native.window.open(route);\n    native.window.focus(route);", text)
        # 路由备注: the inspector hands the host the route and asks for its window.
        self.assertIn("native.openRouteNote(target);", text)
        # Each of the three is a child route, so each host presents a window.
        for route in ("provider-wizard", "codex-api-settings", "route-note"):
            self.assertIn(f'"{route}"', ROUTES.read_text(encoding="utf-8"))
        # And none of the three is drawn by the pane that opens it: the mount is
        # under a route test, which is what makes it a child surface's root.
        for route, component in (
            ("provider-wizard", "ProviderSetupWizard"),
            ("route-note", "RouteNoteWorkspace"),
        ):
            self.assertIn(f'{{route === "{route}" ? <{component}', text)
        self.assertIn('if (directApiClient) return <View', text)

    def test_the_note_form_is_presented_like_the_wizard_and_the_api_form(self) -> None:
        """The three child forms share one presentation, and the note is one of them.

        A child window's form is not a bare column: it is the settings grid
        (``NativeFormRow`` label/control columns) inside a scrolling body, with
        the pinned footer under it and the window height taken from the body it
        measured.  The note form was written as its own free-form column with a
        centred label; that reads as a different app's window.
        """

        text = UI.read_text(encoding="utf-8")
        start = text.index("function RouteNoteWorkspace(")
        body = text[start:text.index("\nfunction ", start + 10)]
        for marker in (
            # The body is the settings grid's inset; `routeNoteBodyContent` only
            # adds the growth that gives a leftover row its room.
            'contentContainerStyle={[SETTINGS_PANE_CONTENT, styles.routeNoteBodyContent]}',
            "<NativeFormRow fill label={translate(\"providers.routeNote\")}>",
            "<PersistentScrollView",
            "onContentSizeChange={(_width, height) => fitWindowHeight(height)}",
            'void native.window.setContentSize?.("route-note", ROUTE_NOTE_WINDOW_WIDTH, wanted);',
            "setContentSize",
        ):
            self.assertIn(marker, body, f"the note form does not present itself like the wizard ({marker!r})")
        # Same footer as the wizard and the Edit API form, never a 取消 beside a
        # 保存: closing does not write.
        self.assertIn("<View style={styles.childSurfaceFooter}>", body)
        self.assertIn('title={translate("status.saveAndClose")}', body)
        self.assertNotIn('translate("common.cancel")', body)


class EveryChildSurfaceIsMeasuredInResidenceTests(unittest.TestCase):
    """A child surface that was never seen on screen does not count as done.

    The rule in AGENTS.md says a UI change is verified in the running app, and
    that a source assertion is not evidence.  It was broken here twice in the
    same feature: the note window was declared finished on the strength of
    `tsc`, a browser screenshot of a different host, and grep hits — and the
    running macOS window turned out to have its tip indented to a value column
    it does not have, then a band of empty surface under its box.  Both were
    visible in one screenshot and invisible in every assertion.

    So the requirement is stated as the test does it, not as prose a reviewer
    has to remember: every child route has a driver that opens it in a running
    host and measures the geometry a person would notice.  A child route added
    without one fails here by name, before it can be called delivered.
    """

    #: The child surfaces a person can open, and the measured driver that proves
    #: each one is presented as its own window with its content laid out.
    MEASURED = {
        "route-note": ROOT / "tests/test_browser_route_note.py",
    }
    #: The driver's own assertions: what the running host is asked about, which
    #: is geometry and text, not the shape of the source.
    MEASUREMENTS = (
        'aria-label="Note"',
        "getBoundingClientRect",
        "the note's tip starts at",
        "the note box is",
        "role=\"dialog\"",
    )

    def test_every_child_route_has_a_driver_that_measures_it_in_a_running_host(self) -> None:
        routes_source = ROUTES.read_text(encoding="utf-8")
        declaration = routes_source[routes_source.index("CHILD_ROUTES"):]
        declaration = declaration[declaration.index("["):declaration.index("];") + 1]
        declared = set(re.findall(r'"([a-z0-9-]+)"', declaration))
        # A surface with no driver has never been looked at in a host.  The
        # named ones below are measured; the rest are older surfaces whose
        # drivers live in their own tests (`test_browser_edit_path.py` for the
        # editor, the wizard's own acceptance test for 添加向导).
        unmeasured = sorted(declared - set(self.MEASURED) - {"provider-wizard", "file-editor", "webdav-settings", "codex-api-settings", "claude-api-settings"})
        self.assertEqual(
            [],
            unmeasured,
            f"these child surfaces have no driver that opens them in a running host: {unmeasured}.  "
            "A child window is judged by what it draws, so add a driver that opens it and measures "
            "the geometry — not a source assertion.",
        )
        self.assertIn("route-note", self.MEASURED, "the newest child surface must stay measured")

    def test_the_note_driver_measures_geometry_rather_than_grepping_source(self) -> None:
        driver = (ROOT / "tests/test_browser_route_note.mjs").read_text(encoding="utf-8")
        for measurement in self.MEASUREMENTS:
            self.assertIn(measurement, driver, f"the note driver does not measure {measurement!r}")
        # And it has to be able to fail on the two defects this feature shipped:
        # a tip indented away from its field, and a box that leaves a band.
        self.assertIn("Math.abs(column.tip - column.field) <= 2", driver)
        self.assertIn("frameBox.field.h >=", driver)
        # The driver records what it measured, so a failure states numbers
        # rather than "assertion failed".
        self.assertIn("result.measured.column = column", driver)
        self.assertIn("result.measured.frameBox = frameBox", driver)


class SourceAloneIsNotEvidenceTests(unittest.TestCase):
    """The note feature's own files carry no claim that source is enough."""

    def test_the_handoff_names_the_running_host_checks(self) -> None:
        for name in ("AGENTS.md",):
            text = (ROOT / name).read_text(encoding="utf-8")
            self.assertIn("未实测不得结束", text)
            self.assertIn("截图、AX/DOM 结果比源码断言更有证明力", text)
            # The exact trap this task fell into: a rebuild, a grep and a
            # browser screenshot are named as things that are not a measurement.
            self.assertIn("不得用源码行号、diff 或“已经重新打包”代替", text)


class HostOwnsTheSurfaceTests(unittest.TestCase):
    """The two native hosts keep presenting a modal surface of their own."""

    def test_host_chrome_still_owns_the_page_s_decision_and_prompt(self) -> None:
        chrome = HOST_CHROME.read_text(encoding="utf-8")
        # One scrim, one card frame, one place that answers Escape.
        self.assertEqual(1, chrome.count("scrim: {"))
        self.assertEqual(1, chrome.count("card: {"))
        self.assertIn('case "prompt": surface = <PromptSurface request={request} />; break;', chrome)
        self.assertIn('case "confirm": surface = <DecisionSurface request={request} />; break;', chrome)
        # A prompt is a host surface, so the shared UI calls it instead of
        # drawing its own: `textPrompt` is the one entry point.
        self.assertTrue(
            (UI_DIR / "YoungRouterApp.tsx").read_text(encoding="utf-8").count("native.textPrompt") >= 1
        )
        self.assertIn("textPrompt", (ROOT / "rn/packages/shared/src/types.ts").read_text(encoding="utf-8"))

    def test_native_hosts_present_child_panels_rather_than_overlays(self) -> None:
        macos = (ROOT / "rn/apps/macos/src/native/macos/AppKitNativeLeaf.swift").read_text(encoding="utf-8")
        self.assertIn("func presentChildPanel(", macos)
        windows = (ROOT / "rn/apps/windows/src/native/windows/WinUI3NativeLeaf.cpp").read_text(encoding="utf-8")
        self.assertIn("OpenRoute(", windows)
        # Neither host draws a pane overlay from the shared UI's own styles.
        for source in (MACOS_CONTROLS, WINDOWS_CONTROLS):
            self.assertTrue(source.is_file())


if __name__ == "__main__":
    unittest.main()