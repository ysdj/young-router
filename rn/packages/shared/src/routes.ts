import type { AppRoute, LogTab } from "./types";

export interface RouteDefinition {
  id: AppRoute;
  titleKey: string;
}

export const ROUTES: readonly RouteDefinition[] = [
  { id: "general-settings", titleKey: "status.general" },
  { id: "providers-models", titleKey: "status.providers" },
  { id: "runtime-settings", titleKey: "status.runtime" },
  { id: "codex-settings", titleKey: "status.codex" },
  { id: "claude-settings", titleKey: "status.claude" },
  { id: "data-management", titleKey: "status.dataManagement" },
  { id: "provider-wizard", titleKey: "providers.wizard.title" },
  // WebDAV's detail form is its own child window, opened from the sync pane it
  // belongs to; it is a route because a child surface is a window, never an
  // overlay over the pane that opened it.
  { id: "webdav-settings", titleKey: "webdav.detailsTitle" },
  { id: "codex-api-settings", titleKey: "settings.directApiTitle" },
  { id: "claude-api-settings", titleKey: "settings.directApiTitle" },
  // A route's note is a form with a text area, so it is a child window like the
  // wizard and the WebDAV detail form -- never a card drawn over the inspector
  // that opens it.
  { id: "route-note", titleKey: "providers.routeNoteTitle" },
  { id: "logs", titleKey: "status.logs" },
];

export const CHILD_ROUTES: readonly AppRoute[] = ["provider-wizard", "file-editor", "webdav-settings", "codex-api-settings", "claude-api-settings", "route-note"];

export const MENU_ROUTES: readonly RouteDefinition[] = ROUTES.filter(({ id }) => id !== "claude-settings" && !CHILD_ROUTES.includes(id));

/**
 * Panes of the single settings window. The native hosts keep one window for
 * every entry here; the shared settings shell renders the left menu list and
 * the matching detail surface on the right.
 */
export const SETTINGS_PANES: readonly RouteDefinition[] = MENU_ROUTES;

export const SETTINGS_PANE_ROUTES: readonly AppRoute[] = SETTINGS_PANES.map(({ id }) => id);

/**
 * Sidebar presentation for the settings shell. ``symbol`` is an SF Symbol on
 * macOS and maps to a Segoe Fluent Icons glyph on Windows; ``color`` is the
 * sRGB badge color behind the symbol; ``image`` is the bundled icon tile the
 * hosts prefer when it is available.
 */
export const SETTINGS_PANE_PRESENTATION: Partial<Record<AppRoute, { symbol: string; color: string; image: string }>> = {
  "general-settings": { symbol: "slider.horizontal.3", color: "#34C759", image: "SidebarGeneral" },
  "providers-models": { symbol: "square.stack.3d.up", color: "#0A84FF", image: "SidebarProviders" },
  "runtime-settings": { symbol: "gearshape.2", color: "#8E8E93", image: "SidebarRuntime" },
  "codex-settings": { symbol: "terminal", color: "#5E5CE6", image: "SidebarCodex" },
  "data-management": { symbol: "arrow.up.arrow.down", color: "#30B0C7", image: "SidebarData" },
  "logs": { symbol: "list.bullet.rectangle", color: "#FF9F0A", image: "SidebarLogs" },
};

export function isSettingsPaneRoute(route: AppRoute | undefined): boolean {
  return route !== undefined && SETTINGS_PANE_ROUTES.includes(route);
}

/** Every non-home, non-sheet route renders inside the settings shell. */
export function isSettingsShellRoute(route: AppRoute | undefined): boolean {
  return route !== undefined && route !== "home" && !CHILD_ROUTES.includes(route);
}

export function routeMenuActions(
  translate: (key: string) => string,
): Array<{ id: string; title: string; enabled: true }> {
  return MENU_ROUTES.map(({ id, titleKey }) => ({
    id: `open-${id}`,
    title: translate(titleKey),
    enabled: true,
  }));
}

export const DESKTOP_ROUTES: readonly AppRoute[] = ["home", ...ROUTES.map(({ id }) => id)];

export const LOG_TABS: readonly LogTab[] = [
  "requests",
  // 路由跟踪 reads the same request stream as 请求 and sits beside it: the two
  // answer the same question at different depths (what was sent, and which
  // route carried it), so the tab that used to sit four places away moved
  // next to the one it explains.
  "route-trace",
  "service",
  "actions",
  "recovery",
  "online-usage",
  "scheduled-tasks",
];

export function canonicalWindowRoute(route: AppRoute): AppRoute {
  if (route === "claude-settings") return "codex-settings";
  // The former Service Provider Management surfaces are integrated into the
  // unified provider workspace; legacy deep links land there.
  if (route === "relay-accounts") return "providers-models";
  if (route === "relay-add") return "provider-wizard";
  return route;
}

/** Canonical route for a page address, which can distinguish assistant panes in one window. */
export function canonicalPageRoute(route: AppRoute): AppRoute {
  if (route === "claude-settings") return route;
  return canonicalWindowRoute(route);
}
