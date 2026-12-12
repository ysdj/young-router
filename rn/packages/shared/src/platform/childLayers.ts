/**
 * The browser host's child surfaces.
 *
 * The native hosts present the provider wizard, the raw document editor and
 * 分组管理 as their own movable windows over the settings window, and the
 * reasons are recorded in AGENTS.md: an overlay over a pane is clipped by that
 * pane, cannot be dragged, and leaves the window behind it alive. A browser has
 * no windows, so the same surface is drawn here as one layer over the page:
 * fixed to the viewport so no pane can clip it, carrying its own title bar so
 * it can be dragged, and locking the page behind it while it is open.
 *
 * It is not a route and it is not an address. Every route is one address in
 * this host, so a child surface that took one would add an entry to browser
 * history — Back would then step out of the dialog instead of out of the app.
 *
 * This module is DOM only. The React root inside each layer is mounted by the
 * caller (`platformEntry.web.ts`), which is where `react-dom` belongs: nothing
 * under `packages/shared` may import a web renderer, or the two native bundles
 * would try to resolve it.
 */

import type { AppRoute } from "../types";
import { pushPresentation, trapWithin } from "./presentationStack";

const LAYER_SIZE: Partial<Record<AppRoute, { width: number; height: number }>> = {
  // The native route layouts, so the same pane content fits before its first
  // scrollbar appears.
  "provider-wizard": { width: 620, height: 460 },
  "file-editor": { width: 900, height: 560 },
  "webdav-settings": { width: 600, height: 470 },
  // The frame includes the layer's own 30 pt title bar, so this is the native
  // content height (320) plus that bar: the form's first fit resolves to the
  // same body and the layer does not jump when it opens.
  "codex-api-settings": { width: 540, height: 350 },
  "claude-api-settings": { width: 540, height: 350 },
  // One route's note: a label, the text area that is the body, and its tip
  // above the pinned footer.
  "route-note": { width: 520, height: 320 },
};
const DEFAULT_SIZE = { width: 720, height: 520 };
const MARGIN = 24;

/** Add one pointer delta to a layer's existing translation within its bounds. */
export function nextLayerOffset(
  current: { x: number; y: number },
  delta: { x: number; y: number },
  limits: { x: number; y: number },
): { x: number; y: number } {
  const clamp = (value: number, limit: number): number => Math.max(-limit, Math.min(limit, value));
  return {
    x: clamp(current.x + delta.x, limits.x),
    y: clamp(current.y + delta.y, limits.y),
  };
}

type Layer = {
  scrim: HTMLElement;
  close: () => void;
  /**
   * Take a new content size.  `width`/`height` are the *body's* size — the
   * window's content area on a native host — so the title bar this layer draws
   * itself is added here rather than by every caller.
   */
  resize: (width: number, height: number) => void;
};

/** The layer's own title bar: the native window's title bar has no body height. */
const TITLE_BAR_HEIGHT = 30;

const layers = new Map<string, Layer>();
// The body's `overflow` before the first layer locked it.  Held once for the
// whole stack rather than per layer: see `presentChildLayer`.
let bodyOverflowBeforeLayers: string | null = null;

export type ChildLayerOptions = {
  route: string;
  title: string;
  closeLabel: string;
  /** The layer's own size; a sheet that is mostly a list asks for its own. */
  size?: { width: number; height: number };
  /**
   * The surface's own "may I close?": a window that would drop a draft asks
   * first, so the title bar's × and Escape go through the question instead of
   * closing over it.  Omitted, the layer closes itself.
   */
  requestClose?: () => void;
  /**
   * Mount the route's own React root into `container`, and return the function
   * that unmounts it. The caller supplies this so the shared package never
   * imports a DOM renderer.
   */
  mount: (container: HTMLElement) => () => void;
  onDismiss: () => void;
};

/**
 * Present `route` over the page, or focus the layer that already shows it.
 *
 * `mount` is given the layer's body element, so the caller renders the very
 * component a native host would have mounted in a new window — same props,
 * same route, same entry point.
 */
export function presentChildLayer(options: ChildLayerOptions): void {
  const existing = layers.get(options.route);
  if (existing) {
    // Asking again is the same window being focused, which is what
    // `focusWindow` means on the native hosts.
    existing.scrim.style.display = "";
    return;
  }

  const size = options.size ?? LAYER_SIZE[options.route as AppRoute] ?? DEFAULT_SIZE;

  // Fixed to the viewport, so the pane that opened it cannot clip it — the
  // failure an in-pane overlay has on both native hosts.
  const previouslyFocused = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  const root = document.getElementById("root");
  if (root) root.inert = true;

  const scrim = document.createElement("div");
  // `!important`: React Native for Web injects its own base rules for `body`,
  // `div` and friends, and a plain inline `display` there loses the cascade to
  // a later sheet — which left this layer pinned to the viewport's top-left
  // corner instead of centred. An attribute sheet cannot outrank `!important`,
  // and this is the one element in the page that is not React's to style.
  scrim.style.cssText = [
    "position:fixed!important", "inset:0!important", "z-index:1000!important",
    "align-items:center!important", "justify-content:center!important",
    "margin:0!important", "padding:0!important",
    "background:rgba(0,0,0,0.28)",
  ].join(";");
  // Set through the property, not the `cssText` shorthand: a declaration list
  // that also carries `!important` elsewhere drops this one, and the layer then
  // renders as a block at the viewport's top-left corner.
  scrim.style.setProperty("display", "flex", "important");

  const frame = document.createElement("div");
  frame.setAttribute("role", "dialog");
  frame.setAttribute("aria-modal", "true");
  frame.setAttribute("aria-label", options.title);
  frame.tabIndex = -1;
  frame.style.cssText = [
    `width:min(${size.width}px, calc(100vw - ${MARGIN * 2}px))`,
    // `vh` first as the fallback, `dvh` second for browsers that know it: on a
    // phone `100vh` is the viewport with the toolbars already expanded, so a
    // layer sized from it runs under them.  The later declaration wins where it
    // parses, and the earlier one keeps the layer centred on everything else.
    `height:min(${size.height}px, calc(100vh - ${MARGIN * 2}px))`,
    `height:min(${size.height}px, calc(100dvh - ${MARGIN * 2}px))`,
    // Centred by geometry, not by the scrim's flex: a page's own stylesheet can
    // win the cascade over the scrim's `display`, and a layer that loses it then
    // sits in the corner. Absolute offsets do not depend on that.
    "position:absolute", "left:50%", "top:50%",
    "display:flex", "flex-direction:column", "overflow:hidden",
    "border-radius:8px",
    // Literals, not `var(--yr-*)`: those properties are defined in no
    // stylesheet, so each one resolved to its own fallback anyway — a layer of
    // indirection that named nothing.
    "background:#ffffff",
    // The edge, not just the fill.  A white sheet over a dimmed white page is
    // two light rectangles, and a 1 pt #d4d4d8 separator under the scrim's wash
    // reads as a colour change with no boundary.  The outline is therefore
    // stated by a solid 1 pt stroke that is darker than any pane rule, and the
    // shadow — a tight ring plus a wide falloff — says which rectangle is in
    // front of the other.
    "border:1px solid #a9a9b0",
    "box-shadow:0 0 0 1px rgba(0,0,0,0.06), 0 1px 2px rgba(0,0,0,0.18), 0 18px 44px rgba(0,0,0,0.34)",
    // The one placement that must survive any stylesheet: dead centre.
    "transform:translate(-50%,-50%)!important",
  ].join(";");

  // The title bar is the drag handle and carries the one control that dismisses
  // the layer — the same two things a native child panel offers.
  const titleBar = document.createElement("div");
  titleBar.style.cssText = [
    "flex:0 0 auto", "display:flex", "align-items:center", "gap:8px",
    `height:${TITLE_BAR_HEIGHT}px`, "padding:0 6px 0 12px",
    "border-bottom:1px solid #e5e5e5",
    "background:#f3f3f3", "cursor:grab", "user-select:none",
  ].join(";");
  const title = document.createElement("div");
  title.textContent = options.title;
  title.style.cssText = "flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font:600 13px/1.4 system-ui, sans-serif";
  const close = document.createElement("button");
  close.type = "button";
  close.textContent = "\u00d7";
  close.setAttribute("aria-label", options.closeLabel);
  close.style.cssText = "width:22px;height:22px;display:flex;align-items:center;justify-content:center;border:0;border-radius:4px;background:transparent;color:#808080;font:16px/18px system-ui, sans-serif;cursor:default";
  titleBar.append(title, close);

  const body = document.createElement("div");
  body.style.cssText = "flex:1;min-height:0;display:flex;overflow:hidden";
  frame.append(titleBar, body);
  scrim.append(frame);
  document.body.append(scrim);

  // The page behind must not scroll while a layer is up, exactly as
  // `NativeChildPanelShield` keeps the parent window from being used. The lock
  // is held once for the whole stack: layers can be dismissed out of order, so
  // restoring each layer's own captured value would unlock the page under a
  // layer still on screen, or leave `overflow: hidden` behind after the last one.
  if (layers.size === 0) bodyOverflowBeforeLayers = document.body.style.overflow;
  document.body.style.overflow = "hidden";

  const unmount = options.mount(body);
  close.focus();

  const dismiss = (): void => {
    if (!layers.delete(options.route)) return;
    releasePresentation();
    unmount();
    scrim.remove();
    if (layers.size === 0) {
      if (root) root.inert = false;
      previouslyFocused?.focus();
      document.body.style.overflow = bodyOverflowBeforeLayers ?? "";
    }
    options.onDismiss();
  };

  // Escape and Tab belong to the topmost layer only: the stack answers once,
  // for the surface a person is actually looking at.
  const trap = trapWithin(frame, close);
  const askClose = (): void => {
    if (options.requestClose) {
      options.requestClose();
      return;
    }
    dismiss();
  };
  // Escape answers through `askClose`, not `dismiss`: a surface that states a
  // "may I close?" asks it for the key too, which is what its own documentation
  // above promises and what the title bar's × already did.
  const releasePresentation = pushPresentation({ dismiss: askClose, trap });
  close.addEventListener("click", askClose);

  // Dragging, the gesture a native child panel accepts on its title bar. The
  // layer is centred by layout, so the drag is clamped to the room the viewport
  // actually has around it rather than to the window's own edges.
  let offset = { x: 0, y: 0 };
  let drag: { pointer: number; x: number; y: number; offsetX: number; offsetY: number } | undefined;
  titleBar.addEventListener("pointerdown", (event) => {
    if (event.target === close) return;
    // Keep the layer's existing offset so a later drag starts where the last
    // one left it instead of replacing the accumulated translation.
    drag = { pointer: event.pointerId, x: event.clientX, y: event.clientY, offsetX: offset.x, offsetY: offset.y };
    titleBar.setPointerCapture(event.pointerId);
    titleBar.style.cursor = "grabbing";
  });
  titleBar.addEventListener("pointermove", (event) => {
    if (!drag || drag.pointer !== event.pointerId) return;
    // The layer is centred by the flex container, so its travel is the space
    // the viewport has on each side of that centred position — half the gap,
    // not the gap. Clamping to the unhalved value let the title bar be dragged
    // out through the window edge, which is how a panel got lost off-screen.
    const bounds = frame.getBoundingClientRect();
    const limitX = Math.max(0, (window.innerWidth - bounds.width) / 2);
    const limitY = Math.max(0, (window.innerHeight - bounds.height) / 2);
    // The frame is centred with `translate`, so a drag composes with the
    // existing offset instead of replacing it — otherwise the first pixel of
    // a later movement snapped the layer back toward the centre.
    offset = nextLayerOffset(
      { x: drag.offsetX, y: drag.offsetY },
      { x: event.clientX - drag.x, y: event.clientY - drag.y },
      { x: limitX, y: limitY },
    );
    frame.style.transform = `translate(calc(-50% + ${offset.x}px), calc(-50% + ${offset.y}px))`;
  });
  const endDrag = (): void => { drag = undefined; titleBar.style.cursor = "grab"; };
  titleBar.addEventListener("pointerup", endDrag);
  titleBar.addEventListener("pointercancel", endDrag);

  const resize = (width: number, height: number): void => {
    const frameWidth = Math.max(1, Math.round(width));
    const frameHeight = Math.max(TITLE_BAR_HEIGHT + 1, Math.round(height) + TITLE_BAR_HEIGHT);
    frame.style.setProperty("width", `min(${frameWidth}px, calc(100vw - ${MARGIN * 2}px))`);
    // Both declarations, for the reason stated above: an unsupported unit is
    // dropped and leaves the previous value in place.
    frame.style.setProperty("height", `min(${frameHeight}px, calc(100vh - ${MARGIN * 2}px))`);
    frame.style.setProperty("height", `min(${frameHeight}px, calc(100dvh - ${MARGIN * 2}px))`);
  };

  layers.set(options.route, { scrim, close: dismiss, resize });
}

/**
 * Resize one child layer to the body size a form measured for itself.
 *
 * The shared UI asks for a *content* size, exactly as it asks a native window
 * for one, so a form that fits its own height leaves no empty band in the
 * layer either.  Returns false when that surface is not on screen (a native
 * host's "no such window").
 */
export function resizeChildLayer(route: string, width: number, height: number): boolean {
  const layer = layers.get(route);
  if (!layer) return false;
  layer.resize(width, height);
  return true;
}

/** End one child layer; returns false when that surface was not on screen. */
export function dismissChildLayer(route: string): boolean {
  const layer = layers.get(route);
  if (!layer) return false;
  layer.close();
  return true;
}
