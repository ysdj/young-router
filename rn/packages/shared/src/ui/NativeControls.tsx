import React, { useCallback, useEffect, useRef, useState } from "react";
import {
  ActivityIndicator,
  FlatList,
  Image,
  NativeModules,
  Platform,
  Pressable,
  ScrollView,
  StyleSheet,
  Text,
  TextInput,
  View,
  type NativeSyntheticEvent,
  type StyleProp,
  type TextInputProps,
  type ViewStyle,
} from "react-native";
import {
  AppKitBusySpinner,
  AppKitButton,
  AppKitCheckbox,
  AppKitPersistentScrollIndicator,
  AppKitPicker,
  AppKitSegmentedControl,
  AppKitSecureTextInput,
  AppKitSelectableRow,
  AppKitSplitView,
  AppKitTable,
  AppKitTextEditor,
  AppKitTextField,
  AppKitToggle,
  AppKitWindowDragBand,
} from "./AppKitControls";
import WinUISecureTextInput from "./windows/NativeSecureTextInputNativeComponent";
import { UI_FONT_SIZE, UI_TIP_FONT_SIZE } from "./typography";
import { getBrowserSecretReader, getBrowserSecretStager } from "../platform/browserSecrets";
import { LIST_SELECTION_KEYS, listSelectionActionForKey, listSelectionEqual, listSelectionModifiers, normalizeListSelection, reduceListSelection, type ListSelectionAction, type ListSelectionKeyboardEvent, type ListSelectionModifiers, type ListSelectionState } from "./listSelection";

type ButtonProps = {
  title: string;
  symbol?: "check" | "close" | "copy" | "edit" | "help" | "import" | "info" | "minus" | "pause" | "play" | "plus" | "power-off" | "power-on" | "refresh" | "trash" | "chevron-up" | "chevron-down" | "chevron-up-down";
  /** Keep the title visible next to a leading symbol instead of icon-only. */
  symbolWithTitle?: boolean;
  /** Draw that symbol after the title (menu buttons read "Title ▾"). */
  symbolTrailing?: boolean;
  /**
   * This button opens a menu, and is drawn as this app's picker: the title at
   * the leading edge, the arrow a picker draws at the trailing edge, both in
   * the picker's bezel.  Beside a column of pickers a button whose triangle
   * trails its label reads as a second control family.
   *
   * The AppKit leaf ignores it: macOS draws its menu button from
   * `symbol`/`symbolTrailing`, which is what the other menu triggers on that
   * host already are.
   */
  menuTrigger?: boolean;
  /**
   * The rows of the menu this trigger opens, for a host that draws the list
   * itself.  On the page they are a real `<select>`'s options (`WebMenuPicker`),
   * so the list is the browser's own -- the same one every picker on the page
   * opens -- rather than a card this app paints.
   */
  menuItems?: string[];
  /** The row chosen from `menuItems`. */
  onMenuChoose?: (index: number) => void;
  /**
   * The button's name for assistive technology, and the only place a glyph
   * button keeps its words.
   *
   * A button states no hover tip on any host.  A tip under the pointer that
   * repeats the title the reader can already see is noise, and one that
   * appears because a control exists teaches nothing: on this app's buttons the
   * words are either drawn or named here.
   */
  accessibilityLabel?: string;
  disabled?: boolean;
  /**
   * The button's own action is running. The control deliberately stays
   * enabled: it keeps its title, width, and color and centers a small spinner
   * with the title (the loading button early iOS used). Callers keep whatever
   * guard their action needs, because the button stays live.
   */
  busy?: boolean;
  primary?: boolean;
  destructive?: boolean;
  compact?: boolean;
  link?: boolean;
  /**
   * ``plainLink`` keeps link behavior (pointer cursor, accessibility role) but
   * is the quiet variant: it draws no inline bezel, left-aligns the title for
   * a long value such as a file path that owns its whole column, reads in
   * secondary ink at the row's own weight instead of the accent-colored,
   * semibold navigation link, and stays underlined at rest — the underline is
   * what says "link", and neither the ink nor the decoration reacts to hover.
   */
  plainLink?: boolean;
  /**
   * ``tight`` lets a caller that owns its own short label hug the native
   * bezel; the default reservation stays for translated labels, which must
   * never truncate. ``flex`` skips the reservation entirely and lets the
   * caller's own container bound the control, so a long value such as a file
   * path truncates inside its column instead of widening the row.
   */
  titleWidth?: "auto" | "tight" | "flex";
  onPress?: () => void;
  style?: StyleProp<ViewStyle>;
};

type SegmentedProps = {
  labels: string[];
  selectedValue: string;
  disabled?: boolean;
  compact?: boolean;
  overlayLayer?: boolean;
  onChange?: (event: NativeSyntheticEvent<{ value: string; index: number }>) => void;
  style?: StyleProp<ViewStyle>;
};

type ToggleProps = {
  value: boolean;
  disabled?: boolean;
  /** Answers the write it started: a promise settles when the write does, and
   *  ``false`` states that it was refused (see ``useChosenValue``). */
  onValueChange?: ChoiceHandler;
  style?: StyleProp<ViewStyle>;
  accessibilityLabel?: string;
};

type SelectableRowProps = {
  title: string;
  detail?: string;
  selected?: boolean;
  disabled?: boolean;
  onPress?: () => void;
  style?: StyleProp<ViewStyle>;
};

type CheckboxProps = {
  label: string;
  value: boolean;
  disabled?: boolean;
  compact?: boolean;
  labelVisible?: boolean;
  /** Answers the write it started (see ``ToggleProps.onValueChange``). */
  onValueChange?: ChoiceHandler;
  style?: StyleProp<ViewStyle>;
};

/** Rough advance width of a native control label, in points. */
export function nativeControlTextWidth(label: string): number {
  return Array.from(label).reduce((width, character) => {
    if (/\s/u.test(character)) return width + 4;
    return width + (/[^\u0000-\u024f]/u.test(character) ? 13 : 7.5);
  }, 0);
}

function isCompactGlyphTitle(title: string): boolean {
  const trimmed = title.trim();
  return trimmed.length > 0 && Array.from(trimmed).length <= 2 && !/[\p{L}\p{N}]/u.test(trimmed);
}

// Fabric lays out opaque native controls before AppKit/WinUI can report their
// intrinsic content size. Give translated labels enough shared layout width so
// buttons and checkboxes do not turn complete actions into truncated fragments.
function nativeButtonMinimumWidth(title: string, compact = false): number {
  return Math.max(72, Math.ceil((compact ? 32 : 38) + nativeControlTextWidth(title) * 1.15));
}

// A native button draws its title inside a fixed bezel, so a reservation wider
// than the text reads as empty padding around the label. Callers that keep
// their own label short can ask for the bezel-hugging width instead; the
// shared default above stays for translated labels.
function nativeButtonTightWidth(title: string, plainLink = false): number {
  // A plain link draws no inline bezel, so it needs no bezel padding: the caller
  // that measures the leftover width gets that room back for its own text.
  if (plainLink) return Math.ceil(nativeControlTextWidth(title)) + 2;
  return Math.max(44, Math.ceil(nativeControlTextWidth(title) + 20));
}

// A busy button draws the spinner as its leading content, so the native
// control centers the icon together with the title as one group — the loading
// button early iOS showed. The shared reservation above already leaves room
// for that leading 12 pt icon, so a busy button keeps the exact width of its
// idle state; only a caller that reserves the bezel-hugging width has to add
// the slot itself, and it does so whether or not its action is running so the
// control never resizes mid-flight.
const BUSY_SPINNER_SIZE = 12;
const BUSY_SPINNER_GAP = 3;
const BUSY_SPINNER_BEZEL_ROOM = 4;
const BUSY_SPINNER_SLOT = 2 * (BUSY_SPINNER_SIZE + BUSY_SPINNER_GAP + BUSY_SPINNER_BEZEL_ROOM);

// The wheel's own geometry, mirrored from `AppKitBusySpinner.drawWheel`
// (`rn/apps/macos/src/native/macos/AppKitNativeLeaf.swift`): twelve round-capped
// spokes from an inner to an outer radius, graded from a faint tail to the head.
// The page draws the same wheel rather than the system one, so a wait looks like
// the app's wait on the page too.
const BUSY_WHEEL_SPOKES = 12;
const BUSY_WHEEL_RIM_INSET = 0.75;
const BUSY_WHEEL_INNER_RATIO = 0.42;
const BUSY_WHEEL_STROKE_RATIO = 0.3;

/**
 * The page's animation compiler only exists in React Native for Web, and its
 * style sheet is the only place a CSS animation can be declared (`inline` drops
 * `animationKeyframes`).  React Native's own style types describe native layout,
 * so this is the one cast that lets the page's wheel state its own keyframes
 * beside its geometry instead of in the page template (`apps/web/build.mjs`),
 * where the two would drift.
 */
const webStyleSheet = StyleSheet.create as unknown as (
  entries: Record<string, Record<string, unknown>>,
) => Record<string, ViewStyle>;

/**
 * One turn of the wheel, in the app's own steps.
 *
 * AppKit draws twelve pre-rotated frames and swaps one per `1/12` s, so the
 * wheel turns 30° at a time rather than gliding.  `steps(12)` is that same swap:
 * the browser holds each rotation for a frame's worth of time and never
 * interpolates between two of them.
 */
const WEB_WHEEL_TURN = Platform.OS === "web"
  ? webStyleSheet({
      turn: {
        animationKeyframes: [
          { "0%": { transform: "rotate(0deg)" }, "100%": { transform: "rotate(-360deg)" } },
        ],
        // One turn is one second: twelve steps of 1/12 s, the same budget
        // `AppKitBusySpinner.stepInterval` gives each frame.
        animationDuration: "1s",
        animationTimingFunction: `steps(${BUSY_WHEEL_SPOKES}, end)`,
        animationIterationCount: "infinite",
      },
    }).turn
  : undefined;

/**
 * The app's busy wheel as the page draws it.
 *
 * React Native for Web's `ActivityIndicator` is not this app's wheel: it paints
 * a 20 pt system ring that ignores the 12 pt slot a button reserves for it, so
 * it painted 8 pt past the bezel — the 中转站关联 account row showed a box with
 * a ring spilling out of both its ends where a 24 pt control belongs.  This
 * draws `AppKitBusySpinner`'s twelve graded spokes at the size the caller
 * reserved, in the ink of the control the wheel belongs to.
 */
function WebBusyWheel({ ink, size = BUSY_SPINNER_SIZE, accessibilityLabel, style }: { ink: string; size?: number; accessibilityLabel?: string; style?: StyleProp<ViewStyle> }): React.JSX.Element {
  const outer = size / 2 - BUSY_WHEEL_RIM_INSET;
  const inner = outer * BUSY_WHEEL_INNER_RATIO;
  const stroke = Math.max(1.1, outer * BUSY_WHEEL_STROKE_RATIO);
  // AppKit strokes one line from the inner to the outer radius with a round cap,
  // so the cap's own radius reaches past both ends: the spoke stands out from
  // the hub by half a stroke and meets the rim at the box's own edge.  A capsule
  // that stopped at those two points left the hole too small and the wheel read
  // as a filled ring.
  const bar = {
    left: (size - stroke) / 2,
    top: size / 2 - outer - stroke / 2,
    width: stroke,
    height: outer - inner + stroke,
    borderRadius: stroke / 2,
  };
  const spokes = Array.from({ length: BUSY_WHEEL_SPOKES }, (_, step) => ({
    // The tail is faint and the head is solid: the grade is what makes a wheel
    // of identical spokes read as turning.
    alpha: 0.16 + 0.84 * (step / (BUSY_WHEEL_SPOKES - 1)),
    rotation: (step * 360) / BUSY_WHEEL_SPOKES,
  }));
  return <View
    accessibilityRole="progressbar"
    accessibilityLabel={accessibilityLabel}
    style={[styles.webWheel, { width: size, height: size }, WEB_WHEEL_TURN, style]}
  >
    {spokes.map((spoke) => <View key={spoke.rotation} style={[styles.webWheelSpoke, { width: size, height: size, transform: [{ rotate: `${spoke.rotation}deg` }] }]}>
      <View style={[styles.webWheelBar, bar, { backgroundColor: ink, opacity: spoke.alpha }]} />
    </View>)}
  </View>;
}

function nativeButtonBusyMinimumWidth(title: string, reservation: number, plainLink: boolean): number {
  if (plainLink) return reservation;
  return Math.max(reservation, Math.ceil(nativeControlTextWidth(title)) + BUSY_SPINNER_SLOT);
}

/**
 * The width a checkbox draws before its label, on this host.
 *
 * It is a control metric, not an estimate: AppKit's small checkbox draws a
 * 14.5 pt box and a 4.5 pt gap before the title, while the Windows and page
 * checkboxes draw a 16 pt box and a 6 pt gap.  The reservation used to keep a
 * flat 26 pt here, and the extra 4–7 pt of padding was invisible until another
 * control sat beside a checkbox — the 并发上限 row's help mark then read 10 pt
 * farther from 跟随全局 than the same mark reads from the edge of every other
 * control in the pane.  The label is what needs the cushion (see below), and
 * `nativeControlTextWidth` still gives it.
 */
function nativeCheckboxLeadingWidth(): number {
  return Platform.OS === "macos" ? 19 : 22;
}

function nativeCheckboxMinimumWidth(label: string): number {
  const textWidth = nativeControlTextWidth(label);
  return Math.ceil(nativeCheckboxLeadingWidth() + Math.max(24, textWidth));
}

function StaticBooleanIndicator({ value }: { value: boolean }): React.JSX.Element {
  return <View style={[styles.staticBooleanIndicator, value && styles.staticBooleanIndicatorChecked]}><Text style={styles.staticBooleanIndicatorText}>{value ? "x" : ""}</Text></View>;
}

type RadioProps = {
  label: string;
  value: boolean;
  disabled?: boolean;
  onValueChange?: (value: boolean) => void;
  style?: StyleProp<ViewStyle>;
};

type PickerProps = {
  labels: string[];
  selectedValue: string;
  /** Indices listed but not choosable (a relay whose login has lapsed). */
  disabledIndices?: number[];
  disabled?: boolean;
  compact?: boolean;
  /** A macOS overlay that must remain above native content controls. */
  overlayLayer?: boolean;
  /** The row the picker belongs to; it names the control for a screen reader. */
  accessibilityLabel?: string;
  onChange?: (event: NativeSyntheticEvent<{ value: string; index: number }>) => void;
  style?: StyleProp<ViewStyle>;
};

const pickerLabelWidth = (labels: string[], selectedValue: string): number => Math.ceil(Math.min(180, Math.max(80, ...([selectedValue, ...labels].map((label) => label.length * 13 * 0.72 + 32)))));

type TableColumn = {
  label: string;
  width: number;
};

type TableRow = {
  key: string;
  cells: string[];
  /**
   * One optional hover text per cell, for a cell that shows less than it means.
   *
   * The AppKit table raises a cell's own text under the pointer only while the
   * column could not hold it — a cell the table drew in full states nothing
   * twice.  A cell that abbreviates (`M→C`) passes the long form here instead,
   * so hovering it answers the question the abbreviation raised.  An empty
   * entry keeps the default rule, cell by cell.
   */
  tooltips?: string[];
  spanning?: boolean;
};

/**
 * React Native for Web filters DOM-only `title` off Text. Keep the hint on the
 * rendered text node, showing explicit abbreviations and otherwise only text
 * the browser actually clipped.
 */
export function webTextHoverProps(tooltip?: string, clippedText?: string): {
  onMouseEnter: React.MouseEventHandler<HTMLElement>;
  onMouseLeave: React.MouseEventHandler<HTMLElement>;
} | undefined {
  if (Platform.OS !== "web" || (!tooltip && !clippedText)) return undefined;
  return {
    onMouseEnter: ({ currentTarget }) => {
      currentTarget.title = tooltip || (currentTarget.scrollWidth > currentTarget.clientWidth ? clippedText ?? "" : "");
    },
    onMouseLeave: ({ currentTarget }) => currentTarget.removeAttribute("title"),
  };
}

type TableProps = {
  columns: TableColumn[];
  rows: TableRow[];
  selectedKey?: string;
  /** Every selected row; `selectedKey` remains the active row for the inspector. */
  selectedKeys?: readonly string[];
  striped?: boolean;
  /**
   * Compact density: 22 pt rows for a plain table, and 26 pt rows for a source
   * list — the pane's own rail against the sidebar's regular 30 pt.
   */
  compact?: boolean;
  followBottom?: boolean;
  /** One explicit table scroll request; -1 keeps the current viewport. */
  scrollToRow?: number;
  /**
   * A scroll that is delivered once, when `token` changes.
   *
   * `scrollToRow` states where the table should be, so both hosts re-apply it
   * on every update — which is right for a table that is being rebuilt, and
   * wrong for a request: the online-usage tab asked to land on row 0 when a
   * page turned, and then the 15-second poll re-applied that 0 on every refresh,
   * dragging the reader back to the top of a table they had scrolled.  A token
   * makes the request an event instead of a state.
   */
  scrollRequest?: { row: number; token: number };
  framed?: boolean;
  /** Sidebar source-list chrome: no header, single full-width column. */
  sourceList?: boolean;
  /** Per-row SF Symbol names (macOS) / semantic icon names (Windows). */
  rowSymbols?: string[];
  /** Per-row sRGB hex colors for each source-list symbol: the macOS badge, the glyph's ink elsewhere. */
  rowSymbolColors?: string[];
  /** Per-row bundled icon-tile asset names; preferred over symbol/color. */
  rowImageNames?: string[];
  cellHorizontalPadding?: number;
  firstColumnHorizontalPadding?: number;
  preserveColumnWidths?: boolean;
  scrollTrailingColumnOverflow?: boolean;
  disabledRowKeys?: string[];
  /**
   * Rows painted in the same secondary ink, still selectable: an entry that is
   * switched off is the door back to its own switch, so it dims without
   * losing the click the way `disabledRowKeys` does.
   */
  secondaryRowKeys?: string[];
  secondaryCellKeys?: string[];
  /**
   * One optional second line per row, printed small under the row's own text.
   * A source list that names its entries by title and dates them underneath
   * asks for this; a row with an empty entry keeps the one-line rhythm.
   */
  rowDetails?: string[];
  /** Rows whose text renders in the warning (brown) color. */
  alertRowKeys?: string[];
  /**
   * Spanning (group) rows that are entries of their own: they keep the
   * spanning layout but a click selects them like an ordinary row (the
   * routes table's public-model rows).  Every other spanning row stays a
   * section header the native table refuses to select.
   */
  selectableSpanningRowKeys?: string[];
  onSelectionChange?: (key: string, index: number) => void;
  onSelectedKeysChange?: (keys: string[], key: string, index: number) => void;
  onRowDoublePress?: (key: string, index: number) => void;
  /**
   * The list was scrolled to its end (oldest row).  A log tab that holds one
   * page of history asks for the next one here, so the reader keeps scrolling
   * instead of finding a table that simply stops.  Only the React table
   * (Windows and the browser) reports it; the AppKit table is a native view
   * whose scroll position this shared layer cannot read, so its hosts offer
   * the same request as a button.
   */
  onEndReached?: () => void;
  style?: StyleProp<ViewStyle>;
};

type TextEditorProps = {
  value: string;
  documentKey?: string;
  readOnly?: boolean;
  wrap?: boolean;
  onChangeText?: (text: string) => void;
  style?: StyleProp<ViewStyle>;
};

export type SecureTextInputState = Readonly<{
  revision: number;
  present: boolean;
  status: string;
  error: string;
  commitRequest: number;
}>;

export type SecureTextInputProps = {
  domain: string;
  field: string;
  target?: string;
  label: string;
  placeholder?: string;
  multiline?: boolean;
  plainText?: boolean;
  autoCommit?: boolean;
  disabled?: boolean;
  commitRequest?: number;
  resetRequest?: number;
  onSecretState?: (state: SecureTextInputState) => void;
  style?: StyleProp<ViewStyle>;
};

type SplitViewProps = {
  paneWidth: number;
  minPaneWidth: number;
  maxPaneWidth: number;
  paneOpen?: boolean;
  disabled?: boolean;
  onPaneWidthChange?: (width: number) => void;
  children: React.ReactNode;
  style?: StyleProp<ViewStyle>;
};


// The glyph face is Windows' own symbol font, which exists on Windows and
// nowhere else.  A browser was asked for it anyway, and a font that does not
// exist does not fall back to the page's face for a symbol: every icon button
// in the web page was measured with a substituted font, so `+` and `−` sat a
// pixel off their labels and the toolbar buttons beside them had three
// different heights.  The web page draws Unicode glyphs instead
// (`WEB_BUTTON_GLYPHS`), and a Unicode glyph belongs to the page's own text
// face.
const GLYPH_FONT_FAMILY = Platform.OS === "web" ? undefined : "Segoe MDL2 Assets";

// The WinUI button's symbols were Segoe Fluent Icons glyphs. Keep the same
// glyphs on the React Native leaf so an icon button does not become a word.
const WINDOWS_BUTTON_GLYPHS: Record<NonNullable<ButtonProps["symbol"]>, string> = {
  check: "\uE73E",
  close: "\uE711",
  copy: "\uE8C8",
  edit: "\uE70F",
  help: "\uE897",
  import: "\uE8B5",
  info: "\uE946",
  minus: "\uE738",
  pause: "\uE769",
  play: "\uE768",
  plus: "\uE710",
  "power-off": "\uE7E8",
  "power-on": "\uE7E8",
  refresh: "\uE72C",
  trash: "\uE74D",
  "chevron-up": "\uE70E",
  "chevron-down": "\uE70D",
  "chevron-up-down": "\uE70D",
};

// Unicode has no font dependency: the browser must not draw Windows' private
// glyph codes as empty boxes, and an icon-only action must keep its own name.
// The two power marks are absent on purpose: Unicode spells them with U+23FB,
// which a phone's fallback face need not carry, so ButtonGlyph draws them.
const WEB_BUTTON_GLYPHS: Record<Exclude<NonNullable<ButtonProps["symbol"]>, "power-off" | "power-on">, string> = {
  check: "✓", close: "×", copy: "⧉", edit: "✎", help: "?",
  import: "↓", info: "i", minus: "−", pause: "Ⅱ", play: "▶",
  plus: "+", refresh: "↻", trash: "⌫",
  "chevron-up": "⌃", "chevron-down": "⌄", "chevron-up-down": "↕",
};

// The two symbols that are a mark inside a ring: macOS draws `questionmark.circle`
// and `info.circle`, and Segoe's help and info glyphs are circled too.  The page
// printed the bare character, so a help tip beside a field read as a question
// mark in the sentence instead of the icon the other two hosts draw.  The ring
// is drawn rather than typed: no circled question mark is in every system face,
// and the ones that are spelled in Unicode arrive as colour emoji.
const WEB_RINGED_GLYPHS: Partial<Record<NonNullable<ButtonProps["symbol"]>, string>> = { help: "?", info: "i" };

/**
 * The power mark, drawn instead of typed.
 *
 * The page used to print U+23FB, and a phone whose faces do not carry that
 * code point drew the sign-out bezel empty -- there was no fallback glyph to
 * measure, so nothing said the button was there.  A circle and the stem that
 * crosses its top edge are the same 13 pt mark the ringed help and info symbols
 * occupy, and no font has to carry them.
 */
function PowerGlyph({ ink }: { ink: string }): React.JSX.Element {
  return <View style={styles.windowsButtonPower}>
    <View style={[styles.windowsButtonPowerRing, { borderColor: ink }]} />
    <View style={[styles.windowsButtonPowerStem, { backgroundColor: ink }]} />
  </View>;
}

/** One button symbol, drawn the way this host's face can draw it. */
function ButtonGlyph({ symbol, ink }: { symbol: NonNullable<ButtonProps["symbol"]>; ink: string }): React.JSX.Element {
  if (Platform.OS === "web") {
    if (symbol === "power-off" || symbol === "power-on") return <PowerGlyph ink={ink} />;
    const mark = WEB_RINGED_GLYPHS[symbol];
    if (mark !== undefined) return <View style={[styles.windowsButtonRing, { borderColor: ink }]}><Text style={[styles.windowsButtonRingMark, { color: ink }]}>{mark}</Text></View>;
    return <Text style={[styles.windowsButtonGlyph, { color: ink }]}>{WEB_BUTTON_GLYPHS[symbol]}</Text>;
  }
  return <Text style={[styles.windowsButtonGlyph, { color: ink }]}>{WINDOWS_BUTTON_GLYPHS[symbol]}</Text>;
}

function WindowsButton({ title, symbol, symbolWithTitle, symbolTrailing, menuTrigger, menuItems, onMenuChoose, accessibilityLabel, disabled, busy, primary, destructive, compact, link, plainLink, titleWidth: _titleWidth, onPress, style, ref }: ButtonProps & { ref?: React.Ref<any> }): React.JSX.Element {
  const showsTitle = symbolWithTitle === true || !symbol;
  // A destructive (and a primary) button fills its bezel with that colour, so
  // the label has to be the on-accent ink: reading in `danger` on a `danger`
  // fill is red on red — the one button the user must be able to read.
  //
  // A plain link is the quiet variant: it carries no accent ink, only the
  // underline, so it reads as the value the row shows rather than as a
  // navigation target beside it.
  const ink = disabled ? WINDOWS_CONTROL.textDisabled : destructive ? WINDOWS_CONTROL.fill : primary ? WINDOWS_CONTROL.fill : plainLink ? WINDOWS_CONTROL.textSecondary : link ? WINDOWS_CONTROL.accent : WINDOWS_CONTROL.text;
  // The page's menu trigger is the app's own picker (`WebMenuPicker`): it is a
  // `<select>`, so the list it opens is the browser's own and not a card this
  // app paints beside it.
  if (Platform.OS === "web" && menuItems !== undefined && onMenuChoose !== undefined) {
    return <WebMenuPicker
      ref={ref as never}
      title={title}
      items={menuItems}
      busy={busy === true}
      disabled={disabled === true}
      accessibilityLabel={accessibilityLabel ?? title}
      onChoose={onMenuChoose}
      style={style}
    />;
  }
  // The host that draws its own pickers draws its own menu trigger too: the
  // picker's bezel and its two children, with the picker's own arrow.  The
  // title keeps the picker's `flex`, which is what puts the arrow on the
  // trailing edge and the label on the leading one -- including while the busy
  // wheel takes the leading slot.
  if (menuTrigger === true) {
    return <Pressable
      ref={ref as never}
      disabled={disabled}
      onPress={onPress}
      onAccessibilityTap={onPress}
      accessibilityRole={link ? "link" : "button"}
      accessibilityLabel={accessibilityLabel ?? title}
      accessibilityState={{ disabled: disabled === true }}
      aria-haspopup="menu"
      style={[styles.windowsPicker, compact && styles.windowsPickerCompact, disabled && styles.windowsPickerDisabled, style]}
    >
      {busy === true ? <View style={styles.menuTriggerWheel}><BusyWheel ink={ink} /></View> : null}
      <Text numberOfLines={1} style={[styles.windowsPickerText, { color: ink }]}>{title}</Text>
      <Text style={styles.windowsPickerChevron}>{"\u25BE"}</Text>
    </Pressable>;
  }
  return <Pressable
    ref={ref as never}
    disabled={disabled}
    onPress={onPress}
    onAccessibilityTap={onPress}
    accessibilityRole={link ? "link" : "button"}
    accessibilityLabel={accessibilityLabel ?? title}
    accessibilityState={{ disabled: disabled === true }}
    style={[styles.windowsButton, compact && styles.windowsButtonCompact, link && styles.windowsButtonLink, plainLink && styles.windowsButtonPlainLink, primary && styles.windowsButtonPrimary, destructive && styles.windowsButtonDestructive, disabled && styles.windowsButtonDisabled, busy && styles.buttonBusy, style]}
  >
    {/* The wheel is the app's own on the page and the platform's ring on
        Windows; both are 12 pt, because that is the slot the button reserves. */}
    {busy === true ? <BusyWheel ink={ink} /> : null}
    {/* A symbol-only button *is* its glyph, so a busy one draws the wheel in
        that glyph's place.  Drawing both put two circles in a 24 pt bezel --
        the refresh arrow behind a spinner -- which is what a managed row's
        reader saw while the worker was answering. */}
    {symbol && !symbolTrailing && !(busy === true && !showsTitle) ? <ButtonGlyph symbol={symbol} ink={ink} /> : null}
    {showsTitle ? <Text numberOfLines={1} style={[styles.windowsButtonTitle, (link || plainLink) && styles.windowsButtonLinkTitle, { color: ink }, plainLink && styles.windowsButtonPlainLinkTitle]}>{title}</Text> : null}
    {symbol && symbolTrailing && !(busy === true && !showsTitle) ? <ButtonGlyph symbol={symbol} ink={ink} /> : null}
  </Pressable>;
}

const WindowsSegmentedControl = React.forwardRef<any, SegmentedProps>(function WindowsSegmentedControl({ labels, selectedValue, disabled, compact = true, onChange, style }, ref): React.JSX.Element {
  const selectedIndex = labels.indexOf(selectedValue);
  const choose = (label: string, index: number): void => {
    if (index === selectedIndex) return;
    onChange?.({ nativeEvent: { value: label, index } } as NativeSyntheticEvent<{ value: string; index: number }>);
  };
  const tabRefs = React.useRef<Array<any>>([]);
  const focusTab = (event: { key?: string; preventDefault?: () => void }, index: number): void => {
    if (event.key !== "ArrowLeft" && event.key !== "ArrowRight" && event.key !== "Home" && event.key !== "End") return;
    event.preventDefault?.();
    const next = event.key === "Home" ? 0 : event.key === "End" ? labels.length - 1 : (index + (event.key === "ArrowRight" ? 1 : -1) + labels.length) % labels.length;
    if (labels[next] !== undefined) {
      tabRefs.current[next]?.focus?.();
      choose(labels[next], next);
    }
  };
  // A native segmented control is one fixed-width strip; here the strip may be
  // wider than the row it sits in, so the caller's width reservation is dropped
  // and the segments size to their own labels. Without this the last tab was
  // clipped ("在线用量" ended mid-glyph) instead of scrolling into view.
  const tabs = <View ref={ref} style={[styles.windowsSegmented, compact && styles.windowsSegmentedCompact, disabled && styles.windowsDisabled, style, Platform.OS === "web" && { width: "auto", minWidth: 0 }]} accessibilityRole="tablist">
    {labels.map((label, index) => {
      const selected = index === selectedIndex;
      return <Pressable
        key={`${label}:${index}`}
        ref={(instance: any) => { tabRefs.current[index] = instance; }}
        disabled={disabled}
        onPress={() => choose(label, index)}
        onAccessibilityTap={() => choose(label, index)}
        {...(Platform.OS === "web" ? {
          onKeyDown: (event: { key?: string; preventDefault?: () => void }) => focusTab(event, index),
          tabIndex: !disabled && index === Math.max(0, selectedIndex) ? 0 : -1,
        } : {})}
        accessibilityRole="tab"
        accessibilityLabel={label}
        accessibilityState={{ selected, disabled: disabled === true }}
        aria-selected={selected}
        aria-disabled={disabled === true || undefined}
        style={[styles.windowsSegment, selected && styles.windowsSegmentSelected, index === 0 && styles.windowsSegmentFirst, index === labels.length - 1 && styles.windowsSegmentLast, Platform.OS === "web" && styles.webSegment, Platform.OS === "web" && { minWidth: Math.ceil(nativeControlTextWidth(label)) + 26 }]}
      >
        <Text numberOfLines={1} style={[styles.windowsSegmentText, selected && styles.windowsSegmentTextSelected, disabled && styles.windowsDisabledText]}>{label}</Text>
      </Pressable>;
    })}
  </View>;
  return Platform.OS === "web" ? <ScrollView horizontal showsHorizontalScrollIndicator style={styles.webSegmentedScroll} contentContainerStyle={styles.webSegmentedContent}>{tabs}</ScrollView> : tabs;
});

function WindowsToggle({ value, disabled, onValueChange, style, accessibilityLabel }: ToggleProps): React.JSX.Element {
  const toggle = (): void => { void onValueChange?.(!value); };
  return <Pressable
    style={[styles.windowsToggle, disabled && styles.windowsDisabled, style]}
    disabled={disabled}
    onPress={toggle}
    onAccessibilityTap={toggle}
    accessibilityRole="switch"
    accessibilityLabel={accessibilityLabel}
    accessibilityState={{ checked: value, disabled: disabled === true }}
    // React Native for Web reads the flat aria names, not `accessibilityState`
    // (see the row comment below): without these a switch drew its state but
    // announced none, so every one of them read as "off" to a screen reader.
    aria-checked={value}
    aria-disabled={disabled === true || undefined}
  >
    <View style={[styles.windowsToggleTrack, value && styles.windowsToggleTrackOn]}>
      <View style={[styles.windowsToggleKnob, value && styles.windowsToggleKnobOn]} />
    </View>
  </Pressable>;
}

function WindowsCheckbox({ label, value, disabled, compact = true, labelVisible = true, onValueChange, style }: CheckboxProps): React.JSX.Element {
  const sizedStyle = [{ minWidth: labelVisible ? nativeCheckboxMinimumWidth(label) : 24 }, style];
  const toggle = (): void => { void onValueChange?.(!value); };
  return <Pressable
    style={[styles.checkboxFallback, compact && styles.windowsCheckboxCompact, sizedStyle]}
    disabled={disabled}
    onPress={toggle}
    onAccessibilityTap={toggle}
    accessibilityRole="checkbox"
    accessibilityLabel={label}
    accessibilityState={{ checked: value, disabled: disabled === true }}
    aria-checked={value}
    aria-disabled={disabled === true || undefined}
  >
    <View style={[styles.windowsCheckboxBox, value && styles.windowsCheckboxBoxChecked, disabled && styles.windowsDisabled]}>
      {value ? <Text style={styles.windowsCheckboxMark}>{"\u2713"}</Text> : null}
    </View>
    {labelVisible ? <Text numberOfLines={1} style={[styles.windowsCheckboxLabel, disabled && styles.windowsDisabledText]}>{label}</Text> : null}
  </Pressable>;
}

type WindowsActionMenuBridge = {
  showActionMenu?: (
    title: string,
    items: string[],
    anchor: { x: number; y: number; width: number; height: number },
  ) => Promise<number | undefined>;
  /** The same menu with rows listed but not pickable. */
  showDisabledActionMenu?: (
    title: string,
    items: string[],
    anchor: { x: number; y: number; width: number; height: number },
    disabledIndices: number[],
  ) => Promise<number | undefined>;
};

function WindowsPicker({ labels, selectedValue, disabledIndices = [], disabled, compact = true, accessibilityLabel, onChange, style }: PickerProps): React.JSX.Element {
  const triggerRef = React.useRef<View>(null);
  const selectedIndex = labels.indexOf(selectedValue);
  const choose = (index: number): void => {
    // A listed-but-unavailable row answers nothing: the native menu greys it,
    // and a click that arrives anyway must not select it.
    if (disabledIndices.includes(index)) return;
    const value = labels[index] ?? "";
    onChange?.({ nativeEvent: { value, index } } as NativeSyntheticEvent<{ value: string; index: number }>);
  };
  const openMenu = (): void => {
    if (disabled || labels.length === 0) return;
    const bridge = (NativeModules as { LiteLLMNativeLeaf?: WindowsActionMenuBridge }).LiteLLMNativeLeaf;
    triggerRef.current?.measureInWindow((x, y, width, height) => {
      // A picker with nothing unavailable keeps the original call: the host
      // that predates this method must still open its menu.
      const opened = disabledIndices.length > 0 && bridge?.showDisabledActionMenu
        ? bridge.showDisabledActionMenu(selectedValue || " ", labels, { x, y, width, height }, disabledIndices)
        : bridge?.showActionMenu?.(selectedValue || " ", labels, { x, y, width, height });
      void opened
        ?.then((index) => {
          if (typeof index === "number" && index >= 0 && index < labels.length) choose(index);
        })
        .catch(() => undefined);
    });
  };
  return <Pressable
    ref={triggerRef}
    disabled={disabled}
    onPress={openMenu}
    onAccessibilityTap={openMenu}
    accessibilityRole="button"
    accessibilityLabel={accessibilityLabel ? `${accessibilityLabel}: ${selectedValue}` : selectedValue}
    accessibilityState={{ disabled: disabled === true, selected: selectedIndex >= 0 }}
    style={[styles.windowsPicker, compact && styles.windowsPickerCompact, disabled && styles.windowsPickerDisabled, style]}
  >
    <Text numberOfLines={1} style={[styles.windowsPickerText, disabled && styles.windowsDisabledText]}>{selectedValue}</Text>
    <Text style={styles.windowsPickerChevron}>{"\u25BE"}</Text>
  </Pressable>;
}

const NativeButtonWithRef = React.forwardRef<any, ButtonProps>(function NativeButtonWithRef({ titleWidth: titleWidthRequest, ...props }, ref): React.JSX.Element {
  const compact = props.compact ?? true;
  const buttonProps = {
    ...props,
    compact,
    disabled: props.disabled === true,
    busy: props.busy === true,
    primary: props.primary === true,
    destructive: props.destructive === true,
    link: props.link === true,
    plainLink: props.plainLink === true,
    symbolWithTitle: props.symbolWithTitle === true,
    symbolTrailing: props.symbolTrailing === true,
    menuTrigger: props.menuTrigger === true,
  };
  // A caller may enlarge a button, but must never reduce a translated title to
  // an ellipsis. Symbol-only and compact glyph buttons intentionally use their
  // caller/native icon size rather than the text-button minimum width. A
  // symbol-with-title button reserves room for the leading icon.
  const showsTitle = props.symbolWithTitle === true || !props.symbol;
  const reservation = titleWidthRequest === "tight"
    ? nativeButtonTightWidth(props.title, props.plainLink === true)
    : nativeButtonMinimumWidth(props.title, compact);
  const reservedWidth = (props.busy === undefined ? reservation : nativeButtonBusyMinimumWidth(props.title, reservation, props.plainLink === true)) + (props.symbol ? 22 : 0);
  const titleWidth = showsTitle && !(compact && isCompactGlyphTitle(props.title))
    ? titleWidthRequest === "flex"
      ? { minWidth: 0, flexShrink: 1 }
      : props.menuTrigger === true
        // A menu trigger is a picker, and a picker's box is a number its caller
        // decides.  A floor is not enough there: a `<select>` sizes itself to
        // its widest row, so the longest check name would set the trigger's
        // width instead of the one its own label earned.
        ? { width: reservedWidth, flexShrink: 0 }
        : { minWidth: reservedWidth, flexShrink: 0 }
    : undefined;
  const style = [props.link ? styles.linkButton : styles.button, props.style, titleWidth];
  if (Platform.OS === "windows") {
    return <WindowsButton {...buttonProps} ref={ref as never} style={style} />;
  }
  if (Platform.OS === "macos") {
    return <AppKitButton {...buttonProps} ref={ref as never} style={[props.style, titleWidth]} />;
  }
  if (Platform.OS === "web") {
    // The page draws the same button as every other host, and states no hover
    // label for it: the browser's `title` is a tip, and a button carries none.
    return <WindowsButton {...buttonProps} ref={ref as never} style={style} />;
  }
  return <Pressable ref={ref as never} disabled={props.disabled} onPress={props.onPress} style={[style, props.busy === true && styles.buttonBusy]} accessibilityRole={props.link ? "link" : "button"}>{props.busy === true ? <ActivityIndicator size="small" style={styles.buttonBusyIndicator} /> : null}<Text style={styles.controlText}>{props.title}</Text></Pressable>;
});

// Keep the long-standing function export while allowing desktop callers to
// pass a native ref for anchored menus. React 19 exposes ref as a prop.
export function NativeButton(props: ButtonProps & { ref?: React.Ref<any> }): React.JSX.Element {
  return <NativeButtonWithRef {...props} ref={props.ref} />;
}

/**
 * The app's own busy wheel as a standalone control.
 *
 * Every wait the app reports draws the same wheel: the busy button, the
 * provider wizard's model step, and the 分组管理 sheet's 密钥 row all render
 * `AppKitBusySpinner`'s frames (`AppKitNativeLeaf.swift`).  A standalone wait
 * therefore mounts the native view that draws those frames rather than
 * `ActivityIndicator`, which renders AppKit's system progress indicator —
 * different spoke count, weight, and fade — inside a 12 pt box it paints past,
 * which is also what clipped the leading spokes against the row's left edge.
 * `label` is the accessibility name, because a wheel has no words.
 */
export function NativeBusySpinner({ label, style }: { label: string; style?: StyleProp<ViewStyle> }): React.JSX.Element {
  if (Platform.OS === "macos") {
    return <AppKitBusySpinner accessibilityLabel={label} running style={[styles.busySpinner, style]} />;
  }
  // A page draws the app's own wheel (`WebBusyWheel`); Windows draws its one
  // busy affordance, the host's `ProgressRing` (AGENTS.md).  Neither is allowed
  // to be bigger than the slot the caller reserved, because that slot is what
  // keeps a row of controls on one line while something is loading.
  return <BusyWheel ink={WINDOWS_CONTROL.text} accessibilityLabel={label} style={[styles.busySpinner, style]} />;
}

/** One 12 pt busy wheel, drawn by the host that can draw this app's own. */
function BusyWheel({ ink, accessibilityLabel, style }: { ink: string; accessibilityLabel?: string; style?: StyleProp<ViewStyle> }): React.JSX.Element {
  if (Platform.OS === "web") return <WebBusyWheel ink={ink} accessibilityLabel={accessibilityLabel} style={style} />;
  return <ActivityIndicator accessibilityLabel={accessibilityLabel} size="small" color={ink} style={[styles.busySpinner, style]} />;
}

const NativeSegmentedControlWithRef = React.forwardRef<any, SegmentedProps>(function NativeSegmentedControlWithRef({ labels, selectedValue, disabled, compact = true, onChange, style }, ref): React.JSX.Element {
  if (Platform.OS === "windows" || Platform.OS === "web") {
    return <WindowsSegmentedControl ref={ref} labels={labels} selectedValue={selectedValue} disabled={disabled} compact={compact} onChange={onChange} style={style} />;
  }
  if (Platform.OS === "macos") {
    return <AppKitSegmentedControl ref={ref} labels={labels} selectedValue={selectedValue} disabled={disabled} compact={compact} onChange={onChange} style={style} />;
  }
  return <Pressable ref={ref as never} style={[styles.button, style]} disabled={disabled} accessibilityRole="tab"><Text style={styles.controlText}>{labels.join(" / ")} ({selectedValue})</Text></Pressable>;
});

export function NativeSegmentedControl(props: SegmentedProps & { ref?: React.Ref<any> }): React.JSX.Element {
  return <NativeSegmentedControlWithRef {...props} ref={props.ref} />;
}

type TextFieldProps = TextInputProps & {
  search?: boolean;
  /** Draw this field without its native bezel when another border owns it. */
  borderless?: boolean;
};

/**
 * The ink a browser field draws its hint in.
 *
 * React Native for Web paints `::placeholder` as
 * `color: var(--placeholderTextColor)` and fills that variable from the field's
 * own `placeholderTextColor`.  Neither browser leaf passed one, so the
 * declaration was invalid at computed-value time and the hint inherited the
 * field's own `#1b1b1b`: an empty 配置供应商 read as one that already had
 * `https://api.example.com/v1` typed into it.  AppKit and WinUI answer this
 * themselves (`NSColor.placeholderTextColor`, the control's placeholder
 * foreground), so only this host has to state it.
 */
// Read where it is used, not where it is declared: `WINDOWS_CONTROL` is a
// module constant defined further down this file, and a top-level read of
// it here evaluated to `undefined` -- the page threw on load and drew
// nothing at all.
const webPlaceholderInk = (): string => WINDOWS_CONTROL.textSecondary;

export function NativeTextField({ style, onChangeText, onSubmitEditing, onBlur, onFocus, search = false, borderless = false, ...props }: TextFieldProps): React.JSX.Element {
  const [focused, setFocused] = React.useState(false);
  if (Platform.OS === "windows") {
    // Windows text input is React Native's own Composition leaf: RichEdit
    // backed, with IME, selection, and secure entry already working inside the
    // island. A WinUI TextBox cannot be constructed there. The frame is a React
    // view so borders and invalid states stay in the shared style layer.
    // RNW 0.85 preview's UIA ValuePattern.SetValue crashes the host for this
    // leaf (read-only ValuePattern reads are safe); exercise typing with the
    // keyboard, not an automation SetValue, until that provider is fixed.
    const flatStyle = StyleSheet.flatten(style);
    const inputStyle = [
      styles.windowsTextFieldInput,
      flatStyle?.color !== undefined && { color: flatStyle.color },
      props.multiline === true && styles.windowsTextFieldInputMultiline,
    ];
    // The frame is the only height the field can trust: the page styles reach
    // this leaf with their own `minHeight` (26 for a wizard row), so the frame
    // and the inner input both carry an explicit height instead of inheriting
    // one. Without that, RichEdit centres its single line against the taller
    // frame and the glyphs sit on the bottom edge, clipped.
    return <View style={[styles.windowsTextField, focused && styles.windowsTextFieldFocused, style, props.editable === false && styles.windowsTextFieldDisabled]}>
      <TextInput {...props} style={inputStyle} onFocus={(event) => { setFocused(true); onFocus?.(event); }} onChangeText={onChangeText} onSubmitEditing={onSubmitEditing} onBlur={(event) => { setFocused(false); onBlur?.(event); }} />
    </View>;
  }
  if (Platform.OS === "macos") {
    return <AppKitTextField {...props} onBlur={onBlur} search={search} borderless={borderless} style={style} onChangeText={onChangeText} onSubmitEditing={onSubmitEditing} />;
  }
  return <View style={[styles.windowsTextField, focused && styles.windowsTextFieldFocused, style, props.editable === false && styles.windowsTextFieldDisabled]}>
    <TextInput {...props} placeholderTextColor={props.placeholderTextColor ?? webPlaceholderInk()} style={[styles.webTextFieldInput, props.multiline === true && styles.webTextFieldInputMultiline]} onFocus={(event) => { setFocused(true); onFocus?.(event); }} onChangeText={onChangeText} onSubmitEditing={onSubmitEditing} onBlur={(event) => { setFocused(false); onBlur?.(event); }} />
  </View>;
}

export function NativeToggle({ value, disabled, onValueChange, style, accessibilityLabel }: ToggleProps): React.JSX.Element {
  const [shown, choose] = useChosenValue(value, onValueChange);
  if (Platform.OS === "windows" || Platform.OS === "web") {
    return <WindowsToggle value={shown} disabled={disabled} onValueChange={choose} style={style} accessibilityLabel={accessibilityLabel} />;
  }
  if (Platform.OS === "macos") {
    return <AppKitToggle value={shown} disabled={disabled} onValueChange={choose} style={style} accessibilityLabel={accessibilityLabel} />;
  }
  return <Pressable style={[styles.toggleFallback, style]} disabled={disabled} onPress={() => choose(!value)} accessibilityRole="switch" accessibilityLabel={accessibilityLabel} accessibilityState={{ checked: shown, disabled }}><StaticBooleanIndicator value={shown} /></Pressable>;
}

export function NativeSelectableRow({ title, detail, selected, disabled, onPress, style }: SelectableRowProps): React.JSX.Element {
  if (Platform.OS === "macos") {
    return <AppKitSelectableRow title={title} detail={detail} selected={selected} disabled={disabled} onPress={onPress} style={style} />;
  }
  return <Pressable style={[styles.selectableRow, selected && styles.selectableRowSelected, style]} disabled={disabled} onPress={onPress} accessibilityRole="button" accessibilityLabel={detail ? `${title}, ${detail}` : title} accessibilityState={{ selected: selected === true, disabled: disabled === true }} aria-selected={selected === true} aria-disabled={disabled === true || undefined}><View style={styles.selectableText}><Text style={styles.selectableTitle}>{title}</Text>{detail ? <Text style={styles.selectableDetail}>{detail}</Text> : null}</View></Pressable>;
}

/**
 * What a switch's handler may answer about the write it started.
 *
 * A promise is the answer: it settles when the write does, and ``false`` (or a
 * rejection) states that the write was refused.  A handler that answers nothing
 * states nothing, and the control falls back to a frame budget instead of
 * waiting for a confirmation that will never come.
 */
type ChoiceAnswer = void | boolean | Promise<unknown>;
type ChoiceHandler = (value: boolean) => ChoiceAnswer;

/**
 * How long a control shows a press whose handler answers nothing.
 *
 * One round trip on a published page, a frame in the native window.  A control
 * that never shows its own press reads as a dead control, so the press is
 * echoed either way; this budget is the only thing an unanswerable handler can
 * be held to.
 */
const CONTROL_ECHO_TIMEOUT_MS = 2000;

/**
 * How long a control keeps showing a press whose write was accepted, while the
 * row it belongs to catches up.
 *
 * The write answering ``true`` is Core taking the edit, not the projection
 * already carrying it: an Apply sits behind its own debounce and one more round
 * trip, and on a published page that is seconds.  So the clock does not start
 * at the press.  It starts when the write answers, and it is long enough for the
 * commit behind it -- while still handing the control back to the state when an
 * edit was accepted and then refused by the domain's own validation, which is
 * the case where the box must not keep claiming the value.
 */
const CONTROL_CONFIRM_GRACE_MS = 6000;

/**
 * Where a press stands: the write has not answered, it answered and was taken,
 * or the handler cannot be waited on at all.
 */
type ChoicePhase = "waiting" | "accepted" | "unanswerable";
type Choice = { value: boolean; phase: ChoicePhase };

function thenable(answer: void | boolean | Promise<unknown>): answer is Promise<unknown> {
  return typeof answer === "object" && answer !== null && typeof answer.then === "function";
}

/**
 * The value a person just chose, until the state agrees with it.
 *
 * This is not a claim that the write happened: the status strip still says
 * 正在保存 and the row the edit belongs to still draws the projection.  What
 * the echo follows is the write's own answer, not a clock -- a link that takes
 * three seconds to carry an edit used to have the box flip back at two, and
 * then flip again when the state finally arrived, which read as a switch that
 * would not stay where it was put.  So:
 *
 * - while the write is in flight the echo holds, however long that takes;
 * - a refusal (a rejected promise, or ``false``) withdraws it at once;
 * - an accepted write holds it until the state agrees, or for
 *   ``CONTROL_CONFIRM_GRACE_MS`` after the answer, whichever comes first -- a
 *   projection that never adopts an accepted value is a refusal Core stated
 *   later, and the box stops arguing with it;
 * - a handler that answers nothing is held to ``CONTROL_ECHO_TIMEOUT_MS``.
 */
function useChosenValue(value: boolean, onValueChange?: ChoiceHandler): [boolean, (next: boolean) => void] {
  const [chosen, setChosen] = useState<Choice | undefined>(undefined);
  // One press at a time: a second press while the first write is in flight
  // owns the echo, and the first write's late answer must not clear it.
  const press = useRef(0);
  useEffect(() => {
    if (chosen === undefined) return;
    if (chosen.value === value) {
      setChosen(undefined);
      return;
    }
    if (chosen.phase === "waiting") return;
    const timer = setTimeout(() => setChosen(undefined), chosen.phase === "accepted" ? CONTROL_CONFIRM_GRACE_MS : CONTROL_ECHO_TIMEOUT_MS);
    return () => clearTimeout(timer);
  }, [chosen, value]);
  const choose = useCallback((next: boolean) => {
    const token = press.current + 1;
    press.current = token;
    setChosen({ value: next, phase: "waiting" });
    let answer: ChoiceAnswer;
    try {
      answer = onValueChange?.(next);
    } catch {
      if (press.current === token) setChosen(undefined);
      return;
    }
    if (!thenable(answer)) {
      setChosen((current) => (current !== undefined && press.current === token ? { value: next, phase: "unanswerable" } : current));
      return;
    }
    const settled = (accepted: boolean): void => {
      if (press.current !== token) return;
      setChosen((current) => (current === undefined || current.value !== next ? current : accepted ? { value: next, phase: "accepted" } : undefined));
    };
    answer.then((result) => settled(result !== false), () => settled(false));
  }, [onValueChange]);
  return [chosen === undefined ? value : chosen.value, choose];
}

export function NativeCheckbox({ label, value, disabled, compact = true, labelVisible = true, onValueChange, style }: CheckboxProps): React.JSX.Element {
  const sizedStyle = [{ minWidth: labelVisible ? nativeCheckboxMinimumWidth(label) : 24 }, style];
  // The press is echoed here, in every host at once: a page and a window draw
  // the same control, and only one of them has a link between the press and
  // the state.
  const [shown, choose] = useChosenValue(value, onValueChange);
  if (Platform.OS === "windows" || Platform.OS === "web") {
    return <WindowsCheckbox label={label} labelVisible={labelVisible} value={shown} disabled={disabled} compact={compact} onValueChange={choose} style={sizedStyle} />;
  }
  if (Platform.OS === "macos") {
    return <AppKitCheckbox label={label} labelVisible={labelVisible} value={shown} disabled={disabled} compact={compact} onValueChange={choose} style={sizedStyle} />;
  }
  return <Pressable style={[styles.checkboxFallback, sizedStyle]} disabled={disabled} onPress={() => choose(!value)} accessibilityRole="checkbox" accessibilityLabel={label} accessibilityState={{ checked: shown, disabled }}><StaticBooleanIndicator value={shown} />{labelVisible ? <Text style={styles.controlText}>{label}</Text> : null}</Pressable>;
}

/**
 * One choice out of a list, drawn as a radio.
 *
 * A checklist says "any number of these"; a station hands out one key per
 * provider, so the list of them is one answer, not several.  The box is drawn
 * rather than taken from AppKit because the only native radio this app could
 * reach is a control inside a table cell: the same geometry is what a window,
 * a page, and Windows all show, and it keeps the row height and the hit target
 * the checkbox rows already have.
 */
export function NativeRadio({ label, value, disabled, onValueChange, style }: RadioProps): React.JSX.Element {
  return <Pressable
    style={[styles.radioRow, style]}
    disabled={disabled}
    onPress={() => { if (!value) onValueChange?.(true); }}
    accessibilityRole="radio"
    accessibilityLabel={label}
    accessibilityState={{ checked: value === true, disabled: disabled === true }}
    aria-checked={value === true}
    aria-disabled={disabled === true || undefined}
  >
    <View style={[styles.radioBox, value === true && styles.radioBoxChecked, disabled === true && styles.radioBoxDisabled]}>
      {value === true ? <View style={[styles.radioDot, disabled === true && styles.radioDotDisabled]} /> : null}
    </View>
    <Text numberOfLines={1} style={styles.controlText}>{label}</Text>
  </Pressable>;
}

export function NativePicker({ labels, selectedValue, disabledIndices, disabled, compact = true, overlayLayer = false, accessibilityLabel, onChange, style }: PickerProps): React.JSX.Element {
  if (Platform.OS === "windows") {
    return <WindowsPicker labels={labels} selectedValue={selectedValue} disabledIndices={disabledIndices} disabled={disabled} compact={compact} accessibilityLabel={accessibilityLabel} onChange={onChange} style={style} />;
  }
  if (Platform.OS === "macos") {
    return <AppKitPicker labels={labels} selectedValue={selectedValue} disabledIndices={disabledIndices} disabled={disabled} compact={compact} overlayLayer={overlayLayer} accessibilityLabel={accessibilityLabel} onChange={onChange} style={[compact && style === undefined ? { minWidth: pickerLabelWidth(labels, selectedValue) } : null, style]} />;
  }
  if (Platform.OS === "web") return <WebPicker labels={labels} selectedValue={selectedValue} disabledIndices={disabledIndices} disabled={disabled} accessibilityLabel={accessibilityLabel} onChange={onChange} style={style} />;
  return <NativeSegmentedControl labels={labels} selectedValue={selectedValue} disabled={disabled} compact={compact} onChange={onChange} style={style} />;
}

/**
 * The browser's picker: a real `<select>`, which is the one form control every
 * browser draws, keyboard-drives, and screen-reads the same way.
 *
 * The segmented fallback it replaces rendered the choices as one read-only
 * sentence ("a / b / c (b)"), so a pane with a picker could not be changed at
 * all in a browser.  `labels` and `selectedValue` are the same pair the native
 * pickers take; the index in the answer is what they report.
 */
function WebPicker({ labels, selectedValue, disabledIndices = [], disabled, accessibilityLabel, onChange, style }: PickerProps): React.JSX.Element {
  return <View style={[styles.webPickerFrame, style]}>
    <select
      aria-label={accessibilityLabel}
      disabled={disabled}
      value={selectedValue}
      onChange={(event) => onChange?.({ nativeEvent: { value: event.target.value, index: labels.indexOf(event.target.value) } } as unknown as NativeSyntheticEvent<{ value: string; index: number }>)}
      style={WEB_SELECT_STYLE}
    >
      {labels.map((label, index) => <option key={label} value={label} disabled={disabledIndices.includes(index)}>{label}</option>)}
    </select>
  </View>;
}

/**
 * The page's menu trigger: a real `<select>`, whose list is the browser's own.
 *
 * Every picker on this page is one, and this app's own menu card was not that
 * list: blue underlined rows in a square card, beside the system's rounded
 * menu, read as a control from another program -- the one dropdown in the pane
 * that looked like nothing else in it.  A `<select>` cannot be styled, but it
 * also cannot be anything *other* than the list the pickers open, which is the
 * whole requirement.
 *
 * The value stays on a hidden row: the closed control has to keep saying what
 * the button *does* (探测), not which row was last chosen.  The row that
 * produced the finding carries its own `✓ ` in the label, because the row a
 * `<select>` marks is the one it holds -- and that one is never listed.
 */
const WebMenuPicker = React.forwardRef<any, {
  /** What the closed control says: the button's own name. */
  title: string;
  /** The menu's rows, in the order the menu shows them. */
  items: string[];
  busy: boolean;
  disabled: boolean;
  accessibilityLabel?: string;
  onChoose: (index: number) => void;
  style?: StyleProp<ViewStyle>;
}>(function WebMenuPicker({ title, items, busy, disabled, accessibilityLabel, onChoose, style }, ref): React.JSX.Element {
  const idle = "\u0000menu";
  return <View ref={ref} style={[styles.webPickerFrame, style]}>
    <select
      aria-label={accessibilityLabel ?? title}
      disabled={disabled}
      value={idle}
      onChange={(event) => {
        const select = event.currentTarget;
        const index = Number(select.value);
        // Choosing a row runs a check; it does not become this control's
        // value, so the element is put back before the next frame.
        select.value = idle;
        if (Number.isInteger(index) && index >= 0 && index < items.length) onChoose(index);
      }}
      style={busy ? WEB_SELECT_BUSY_STYLE : WEB_SELECT_STYLE}
    >
      {/* `hidden` keeps the trigger's own name out of the list the browser
          draws while it stays the value the closed control shows. */}
      <option value={idle} hidden>{title}</option>
      {items.map((label, index) => <option key={`${label}:${index}`} value={index}>{label}</option>)}
    </select>
    {busy ? <View style={styles.webMenuPickerWheel} pointerEvents="none"><BusyWheel ink={WINDOWS_CONTROL.text} /></View> : null}
  </View>;
});

// RNW renders styles as CSS classes; a native `<select>` needs its own, and
// it must follow the pane's palette rather than the browser's default chrome.
//
// The values are literals, not `var(--yr-*)`: those custom properties were
// referenced here and in `childLayers` and defined in no stylesheet, so every
// one of them resolved to its own fallback — a variable layer that only ever
// said "whatever this fallback is". The page has exactly one palette, and it
// is the shared control table's.
const WEB_SELECT_STYLE: React.CSSProperties = {
  width: "100%",
  minHeight: 22,
  padding: "1px 4px",
  // The shared control table's own values (`WINDOWS_CONTROL.stroke` / `.fill` /
  // `.text`), restated because that table is declared below this constant.
  border: "1px solid #d1d1d1",
  borderRadius: 4,
  background: "#ffffff",
  // A `<select>` does not inherit ink from the pane around it; `inherit` gave
  // it the browser's own text colour, near-black in one place and the page's
  // body colour in another.
  color: "#1b1b1b",
  font: "inherit",
};

// The same control while its action runs: the leading padding is where the
// app's wheel sits, and the label keeps its own edge beyond it.
const WEB_SELECT_BUSY_STYLE: React.CSSProperties = { ...WEB_SELECT_STYLE, padding: "1px 4px 1px 21px" };


// The Windows sidebar draws the platform's own navigation glyphs, one per SF
// Symbol the shared presentation names.  Each entry is the Fluent/MDL2 mark
// that means the same thing — not the macOS tile's shape scaled down: \uE700
// is the hamburger menu, so General read as a collapsed menu instead of
// settings, and a document (\uE8A5) stood in for the log list.  A missing name
// falls back to a neutral dot instead of borrowing another row's mark.
const WINDOWS_SOURCE_GLYPHS: Record<string, string> = {
  "slider.horizontal.3": "\uE9E9",
  "square.stack.3d.up": "\uE81E",
  "gearshape.2": "\uE713",
  terminal: "\uE756",
  "arrow.up.arrow.down": "\uE895",
  "list.bullet.rectangle": "\uE8FD",
};

function windowsSourceSymbol(symbol: string): string {
  return WINDOWS_SOURCE_GLYPHS[symbol] ?? "•";
}

function windowsSourceImage(imageName: string): number | undefined {
  // The sidebar tiles ship with the shared UI, so Metro bundles the bytes and
  // `Image` resolves them without a package-relative `ms-appx` URI.  The old
  // URI pointed at the package root, while the app payload lives under
  // `YoungRouter\`, so every tile silently rendered as an empty box.
  return WINDOWS_SOURCE_IMAGES[imageName];
}

const WINDOWS_SOURCE_IMAGES: Record<string, number> = {
  SidebarGeneral: require("./assets/sidebar/SidebarGeneral.png"),
  SidebarProviders: require("./assets/sidebar/SidebarProviders.png"),
  SidebarRuntime: require("./assets/sidebar/SidebarRuntime.png"),
  SidebarCodex: require("./assets/sidebar/SidebarCodex.png"),
  SidebarData: require("./assets/sidebar/SidebarData.png"),
  SidebarLogs: require("./assets/sidebar/SidebarLogs.png"),
};

// A virtualized table re-renders its mounted window on every scroll frame, so a
// row must not re-render just because its parent did.  The key lists arrive as
// Sets (see `WindowsTable`) so a row's lookups are O(1) rather than a scan per
// cell, which is what made a long log list stall while rows were mounted.
// A source list's columns are usually written inline at the call site, so a
// parent render hands the row a fresh array of the same widths.  Comparing the
// widths by value keeps that parent render from re-mounting every row — the
// cost a wide log table paid on each snapshot publish.
function sameColumns(left: TableColumn[], right: TableColumn[]): boolean {
  if (left === right) return true;
  if (left.length !== right.length) return false;
  for (let index = 0; index < left.length; index += 1) {
    if (left[index].label !== right[index].label || left[index].width !== right[index].width) return false;
  }
  return true;
}

type WindowsTableRowProps = {
  row: TableRow;
  index: number;
  rowHeight: number;
  columns: TableColumn[];
  sourceList: boolean;
  stripedRows: boolean;
  selected: boolean;
  disabled: boolean;
  secondaryRow: boolean;
  alert: boolean;
  rowSymbol?: string;
  rowSymbolColor?: string;
  rowImageName?: string;
  secondaryCellKeys: Set<string>;
  detail?: string;
  selectableSpanning: boolean;
  cellPadding: number;
  firstColumnPadding: number;
  onSelect: (row: TableRow, index: number, modifiers: ListSelectionModifiers) => void;
  onNavigate?: (event: ListKeyboardEvent, index: number) => void;
  onRowFocus?: (node: HTMLElement) => void;
  onRowNode?: (key: string, node: HTMLElement | null) => void;
};

function sameTableRow(previous: WindowsTableRowProps, next: WindowsTableRowProps): boolean {
  return previous.row === next.row
    && previous.index === next.index
    && previous.rowHeight === next.rowHeight
    && previous.sourceList === next.sourceList
    && previous.stripedRows === next.stripedRows
    && previous.selected === next.selected
    && previous.disabled === next.disabled
    && previous.secondaryRow === next.secondaryRow
    && previous.alert === next.alert
    && previous.rowSymbol === next.rowSymbol
    && previous.rowSymbolColor === next.rowSymbolColor
    && previous.rowImageName === next.rowImageName
    && previous.secondaryCellKeys === next.secondaryCellKeys
    && previous.detail === next.detail
    && previous.selectableSpanning === next.selectableSpanning
    && previous.cellPadding === next.cellPadding
    && previous.firstColumnPadding === next.firstColumnPadding
    && previous.onSelect === next.onSelect
    && previous.onNavigate === next.onNavigate
    && previous.onRowFocus === next.onRowFocus
    && previous.onRowNode === next.onRowNode
    && sameColumns(previous.columns, next.columns);
}

/**
 * The header's trailing gutter, dragged to set a column's width.
 *
 * It is 6 pt of hover target — the width of the gutter it lives in — so it
 * never covers the header's own text, and it draws nothing at rest: a table
 * that showed a grip beside every heading would read as a table that is always
 * mid-edit.  A 24 pt minimum keeps a narrowed column available for another
 * drag.
 */
const RESIZE_CURSOR: ViewStyle = { cursor: "col-resize" } as unknown as ViewStyle;

// `View`'s generated TypeScript face omits the hover events its implementation
// declares: the page forwards `onMouseEnter`/`onMouseLeave`, and a leaf reports
// `onHoverIn`/`onHoverOut`.  The handle asks for whichever its platform has.
type HoverableViewProps = React.ComponentProps<typeof View> & {
  onHoverIn?: () => void;
  onHoverOut?: () => void;
  onMouseEnter?: () => void;
  onMouseLeave?: () => void;
};
const HoverableView = View as unknown as React.ComponentType<HoverableViewProps>;

function ColumnResizeHandle({ label, width, onResize }: { label: string; width: number; onResize: (width: number) => void }): React.JSX.Element {
  const [hovered, setHovered] = React.useState(false);
  const start = React.useRef({ x: 0, width });
  const current = React.useRef(width);
  current.current = width;
  return <HoverableView
    onStartShouldSetResponder={() => true}
    onResponderTerminationRequest={() => false}
    // No other view is the responder, so this one is granted by `start` rather
    // than by a `grant` handoff: the origin of the drag is read here.
    onResponderStart={(event) => { start.current = { x: event.nativeEvent.pageX, width: current.current }; }}
    onResponderMove={(event) => onResize(Math.max(24, Math.round(start.current.width + event.nativeEvent.pageX - start.current.x)))}
    // A leaf view reports hover through `onHoverIn`; a browser <div> has no
    // such event and only forwards the pointer ones, so the page asks for
    // those and the hosts keep the pair they know.
    onHoverIn={Platform.OS === "web" ? undefined : () => setHovered(true)}
    onHoverOut={Platform.OS === "web" ? undefined : () => setHovered(false)}
    onMouseEnter={Platform.OS === "web" ? () => setHovered(true) : undefined}
    onMouseLeave={Platform.OS === "web" ? () => setHovered(false) : undefined}
    role="separator"
    accessibilityLabel={label}
    // `cursor` is a browser style: a Windows leaf draws its own resize cursor
    // and warns about a property it does not model, so only the page asks.
    style={[windowsTableStyles.resizeHandle, Platform.OS === "web" ? RESIZE_CURSOR : null, hovered && windowsTableStyles.resizeHandleHovered]}
  />;
}

// One row height for the row itself, the accent pill beside it, and the
// virtualised offsets: three copies of `compact ? 30 : 36` were free to drift.
function windowsRowHeight(compact: boolean): number {
  return compact ? 30 : WINDOWS_CONTROL.sourceRowHeight;
}

type ListKeyboardEvent = ListSelectionKeyboardEvent;

const TABLE_NATIVE_KEYS = Platform.OS === "windows"
  ? [...LIST_SELECTION_KEYS.map((key) => ({ code: key === "a" || key === "A" ? "KeyA" : key, handledEventPhase: 3 }))]
  : LIST_SELECTION_KEYS.map((key) => ({ key }));

const WindowsTableRow = React.memo(function WindowsTableRow({
  row,
  index,
  rowHeight,
  columns,
  sourceList,
  stripedRows,
  selected,
  disabled,
  secondaryRow,
  alert,
  rowSymbol,
  rowSymbolColor,
  rowImageName,
  secondaryCellKeys,
  detail,
  selectableSpanning,
  cellPadding,
  firstColumnPadding,
  onSelect,
  onNavigate,
  onRowFocus,
  onRowNode,
}: WindowsTableRowProps): React.JSX.Element {
  const spanning = row.spanning === true;
  const [hovered, setHovered] = React.useState(false);
  const stripe = stripedRows && !selected && !disabled && index % 2 === 1;
  const textColor = alert ? WINDOWS_CONTROL.warning : (disabled ? WINDOWS_CONTROL.textDisabled : (secondaryRow ? WINDOWS_CONTROL.textSecondary : WINDOWS_CONTROL.text));
  // The row is the whole of this list's interactive surface, so what a screen
  // reader announces has to come from it: without a role, a label and its
  // selected state, a Windows table was a list of anonymous press targets —
  // the source list and the settings rail included.  The label joins every
  // cell there is, because a row's meaning is its cells taken together, and a
  // spanning group row is a heading rather than a choice.
  // A leading tab is a layout mark, not text: it is how a row says "this cell
  // starts where its neighbour's symbol would have".  The cell itself drops it
  // before drawing, and the name a screen reader reads has to drop it too —
  // otherwise every model row is announced with a tab in the middle of it.
  const rowLabel = row.cells
    .map((cell, cellIndex) => {
      const hover = row.tooltips?.[cellIndex];
      // A hover can repeat the visible detail for a distant column.
      return (hover && !row.cells.includes(hover) ? hover : cell).replace(/^\t/u, "");
    })
    .filter((cell) => cell.length > 0)
    .join(", ");
  const rowStyle = [
    windowsTableStyles.row,
    { height: rowHeight },
    sourceList && windowsTableStyles.sourceRow,
    stripe && windowsTableStyles.rowStripe,
    // A NavigationView-style source list selects with a quiet fill and a short
    // accent pill, not the full-height blue bar a data table uses.  The
    // sidebar and the settings rail both go through this branch.
    sourceList && selected && windowsTableStyles.sourceRowSelected,
    sourceList && hovered && !selected && windowsTableStyles.sourceRowHover,
    !sourceList && selected && windowsTableStyles.rowSelected,
    disabled && windowsTableStyles.rowDisabled,
  ];
  const setRowNode = React.useCallback((node: HTMLElement | null) => onRowNode?.(row.key, node), [onRowNode, row.key]);
  return <Pressable
    ref={onRowNode ? setRowNode as never : undefined}
    disabled={disabled || (spanning && !selectableSpanning)}
    onPress={(event) => onSelect(row, index, listSelectionModifiers(event as unknown as ListSelectionKeyboardEvent))}
    onHoverIn={sourceList ? () => setHovered(true) : undefined}
    onHoverOut={sourceList ? () => setHovered(false) : undefined}
    {...(onNavigate && {
      tabIndex: -1,
      ...(Platform.OS === "windows" && { focusable: true, keyDownEvents: TABLE_NATIVE_KEYS }),
      onFocus: (event: React.FocusEvent<HTMLElement>) => onRowFocus?.(event.currentTarget),
      onKeyDown: (event: ListKeyboardEvent) => onNavigate(event, index),
    } as object)}
    accessibilityRole={spanning && !(onNavigate && selectableSpanning) ? "header" : "button"}
    accessibilityLabel={rowLabel}
    accessibilityState={spanning ? { disabled: disabled || !selectableSpanning } : { selected, disabled }}
    // React Native for Web drops `accessibilityState` and reads the aria
    // attributes themselves, so a row that only stated its selection that way
    // was announced as an unselected, enabled button on every page: the
    // sidebar's current pane, the selected provider and a switched-off entry
    // all read alike.  The hosts keep the state they do honour.
    aria-selected={spanning && !selectableSpanning ? undefined : selected}
    aria-disabled={spanning ? (disabled || !selectableSpanning) || undefined : disabled || undefined}
    style={rowStyle}
  >
    {sourceList && selected ? <View style={[windowsTableStyles.sourceSelectionIndicator, { top: rowHeight / 2 - 8 }]} /> : null}
    {!sourceList && selected ? <View pointerEvents="none" style={windowsTableStyles.rowSelectionIndicator} /> : null}
    {spanning ? <Text {...webTextHoverProps(row.tooltips?.[0], row.cells[0])} numberOfLines={1} style={[windowsTableStyles.groupText, { color: textColor }]}>{row.cells[0] ?? ""}</Text> : <View style={windowsTableStyles.cells}>
      {columns.map((column, columnIndex) => {
        const cell = row.cells[columnIndex] ?? "";
        const cellKey = `${row.key}\x1f${columnIndex}`;
        const secondary = secondaryCellKeys.has(cellKey);
        const cellColor = secondary ? WINDOWS_CONTROL.textSecondary : textColor;
        // A leading tab is the layout's own statement that this cell is a
        // child of the group row above it, not a character to print.  Dropping
        // the mark and keeping the column's inset was what put a model at the
        // list's left edge while the key that owns it sat 12 pt in: the
        // hierarchy read upside down.  The mark now adds the indent it stands
        // for, on both fallback hosts.
        const marked = cell.startsWith("\t");
        const visibleCell = marked ? cell.slice(1) : cell;
        const inset = tableColumnInset(columnIndex === 0 ? firstColumnPadding : cellPadding) + (marked ? TABLE_CELL_MARK_INDENT : 0);
        const sourceImage = rowImageName ? windowsSourceImage(rowImageName) : undefined;
        if (columnIndex === 0 && sourceList) {
          // A source list never scrolls sideways: the row has to fit the pane it
          // navigates.  A fixed column width here (plus the cell and row insets)
          // overflowed the sidebar, and that overflow was scrollable, so the
          // whole column slid by a different amount on every selection.
          //
          // It does keep its inset, though.  This branch used to drop it along
          // with the width, so every source-list row — the sidebar and the
          // settings rail — began its text on the row's own leading edge, 4 pt
          // from the pane's border: 视觉路由 read as if it were struck through
          // by the rail's edge.  AppKit insets these cells (`badge` at 8, a
          // text-only rail row at the column's own padding), and the fallback
          // hosts now do the same: 8 pt beside a tile, the column's inset for a
          // row that is only text.
          const leadingInset = sourceImage !== undefined || rowSymbol ? TABLE_MIN_HORIZONTAL_PADDING : inset;
          return <View key={`${row.key}:${columnIndex}`} style={[windowsTableStyles.cellView, windowsTableStyles.sourceCellViewFlex, { paddingLeft: leadingInset, paddingRight: TABLE_MIN_HORIZONTAL_PADDING }]}>
            {/* A source list's tile is the same bundled PNG on every host.
                What must not happen on the web is the glyph fallback below: a
                browser has no "Segoe MDL2 Assets", so a glyph character renders
                as a missing-glyph box beside every sidebar row. A tile is a
                tile, and a missing one leaves the slot empty. The glyph carries
                the row's colour as its own ink, never on a tile behind it: a
                tinted badge around a Segoe mark reads as an emoji. */}
            {sourceImage !== undefined
              ? <Image source={sourceImage} style={windowsTableStyles.sourceImage} />
              : Platform.OS !== "web" && rowSymbol ? <Text style={[windowsTableStyles.symbol, { color: disabled ? WINDOWS_CONTROL.textDisabled : rowSymbolColor || (selected ? WINDOWS_CONTROL.text : WINDOWS_CONTROL.textSecondary) }]}>{windowsSourceSymbol(rowSymbol)}</Text> : null}
            <View style={windowsTableStyles.sourceCellTextColumn}>
              <Text {...webTextHoverProps(row.tooltips?.[columnIndex], visibleCell)} numberOfLines={1} style={[windowsTableStyles.cellText, { color: cellColor }]}>{visibleCell}</Text>
              {detail ? <Text {...webTextHoverProps(undefined, detail)} numberOfLines={1} style={windowsTableStyles.sourceCellDetail}>{detail}</Text> : null}
            </View>
          </View>;
        }
        return <Text key={`${row.key}:${columnIndex}`} {...webTextHoverProps(row.tooltips?.[columnIndex], visibleCell)} numberOfLines={1} style={[windowsTableStyles.cell, { width: column.width, paddingHorizontal: inset, color: cellColor }]}>{visibleCell}</Text>;
      })}
    </View>}
  </Pressable>;
}, sameTableRow);

function WindowsTable({ columns, rows, selectedKey, selectedKeys, stripedRows, compact, followBottom, scrollToRow, framed, sourceList, rowSymbols, rowSymbolColors, rowImageNames, disabledRowKeys, secondaryRowKeys, secondaryCellKeys, rowDetails, selectableSpanningKeys, cellHorizontalPadding, firstColumnHorizontalPadding, onSelect, onSelectionAction, onRowDoublePress, onEndReached, style, alertRowKeys }: {
  columns: TableProps["columns"];
  rows: TableProps["rows"];
  selectedKey: string;
  selectedKeys: string[];
  stripedRows: boolean;
  compact: boolean;
  followBottom: boolean;
  scrollToRow: number;
  framed: boolean;
  sourceList: boolean;
  rowSymbols: string[];
  rowSymbolColors: string[];
  rowImageNames: string[];
  disabledRowKeys: string[];
  secondaryRowKeys: string[];
  secondaryCellKeys: string[];
  rowDetails: string[];
  selectableSpanningKeys: Set<string>;
  cellHorizontalPadding: number;
  firstColumnHorizontalPadding: number;
  onSelect: (row: TableProps["rows"][number], index: number, modifiers: ListSelectionModifiers) => void;
  onSelectionAction: (action: ListSelectionAction) => ListSelectionState;
  onRowDoublePress?: (key: string, index: number) => void;
  onEndReached?: () => void;
  style?: StyleProp<ViewStyle>;
  alertRowKeys: string[];
}): React.JSX.Element {
  const lastPress = React.useRef<{ key: string; at: number } | undefined>(undefined);
  const verticalList = React.useRef<FlatList<TableRow>>(null);
  // One height for the whole list: `getItemLayout` is an arithmetic promise to
  // the list, so a row that grew taller than its neighbours can only exist if
  // every row grew with it.
  const twoLine = rowDetails.some((detail) => detail.length > 0);
  const rowHeight = windowsRowHeight(compact) + (twoLine ? 14 : 0);
  // Keep the user's widths while content and optional columns change. Logs can
  // add or remove a column on a poll, but that does not change the other columns
  // the reader has already sized.
  const [draggedWidths, setDraggedWidths] = React.useState<Record<string, number>>({});
  const laidOutColumns = React.useMemo(
    () => columns.map((column) => (draggedWidths[column.label] === undefined ? column : { ...column, width: draggedWidths[column.label] })),
    [columns, draggedWidths],
  );
  const totalWidth = laidOutColumns.reduce((sum, column) => sum + column.width, 0);
  // Built once per prop change instead of once per mounted row per cell: a
  // log that appends 20 entries a second otherwise rebuilt the same lookups
  // for every visible row on every frame.
  const disabledKeys = React.useMemo(() => new Set(disabledRowKeys), [disabledRowKeys]);
  const selectedKeysSet = React.useMemo(() => new Set(selectedKeys), [selectedKeys]);
  const secondaryRowKeysSet = React.useMemo(() => new Set(secondaryRowKeys), [secondaryRowKeys]);
  const alertKeys = React.useMemo(() => new Set(alertRowKeys), [alertRowKeys]);
  const secondaryKeys = React.useMemo(() => new Set(secondaryCellKeys), [secondaryCellKeys]);
  const frameNode = React.useRef<HTMLElement | null>(null);
  const rowNodes = React.useRef(new Map<string, HTMLElement>());
  const focusedRow = React.useRef<HTMLElement | null>(null);
  const pendingRowFocus = React.useRef<{ key: string; from: HTMLElement } | null>(null);
  // Tab enters the frame even if the selected row is outside the rendered
  // window. While a row has focus, it takes the frame's place in the tab order.
  const setFocusedRow = React.useCallback((node: HTMLElement | null): void => {
    if (focusedRow.current) focusedRow.current.tabIndex = -1;
    focusedRow.current = node;
    if (frameNode.current) frameNode.current.tabIndex = node ? -1 : 0;
    if (node) node.tabIndex = 0;
  }, []);
  const onRowNode = React.useCallback((key: string, node: HTMLElement | null): void => {
    if (!node) {
      if (rowNodes.current.get(key) === focusedRow.current) setFocusedRow(null);
      rowNodes.current.delete(key);
      return;
    }
    rowNodes.current.set(key, node);
    const pending = pendingRowFocus.current;
    if (pending?.key !== key) return;
    pendingRowFocus.current = null;
    if (document.activeElement === pending.from || !pending.from.isConnected && document.activeElement === document.body) {
      node.focus({ preventScroll: true });
    }
  }, [setFocusedRow]);
  // Log refreshes replace the rows without changing their keyboard handlers.
  const rowChoices = React.useRef({ rows, disabledKeys, selectableSpanningKeys, onSelectionAction });
  rowChoices.current = { rows, disabledKeys, selectableSpanningKeys, onSelectionAction };
  const navigateRow = React.useCallback((event: ListKeyboardEvent, index: number): void => {
    const { rows, onSelectionAction } = rowChoices.current;
    const action = listSelectionActionForKey(event);
    if (action?.type === "all") {
      event.preventDefault();
      event.stopPropagation?.();
      onSelectionAction(action);
      return;
    }
    if (action?.type !== "move") return;
    event.preventDefault();
    event.stopPropagation?.();
    const state = onSelectionAction(action);
    const nextKey = state.activeKey;
    const next = nextKey === undefined ? -1 : rows.findIndex((row) => row.key === nextKey);
    if (next < 0 || next === index) return;
    const node = Platform.OS === "web" ? rowNodes.current.get(nextKey!) : undefined;
    if (node) {
      pendingRowFocus.current = null;
      node.focus();
    } else {
      const currentTarget = Platform.OS === "web" ? event.currentTarget as HTMLElement | undefined : undefined;
      pendingRowFocus.current = currentTarget ? { key: nextKey!, from: currentTarget } : null;
      verticalList.current?.scrollToIndex({
        index: next,
        animated: false,
        viewPosition: action.direction === "first" ? 0 : action.direction === "last" ? 1 : action.direction === "down" ? 1 : 0,
      });
    }
  }, []);
  React.useEffect(() => {
    if (scrollToRow < 0) return;
    // `FlatList.scrollToIndex` throws on an index past the data, and the old
    // `scrollTo({ y })` did not: a log tab that keeps a target while its rows
    // shrink (a filter, a cleared tab, a shorter page) would otherwise throw
    // out of this effect. That escape leaves React through the host's C++
    // boundary and aborts the process, so the target is clamped here and a
    // miss is a no-op rather than a crash.
    if (scrollToRow >= rows.length) return;
    verticalList.current?.scrollToIndex({ index: scrollToRow, animated: false });
  }, [scrollToRow, rows.length]);
  React.useEffect(() => {
    if (!followBottom) return;
    verticalList.current?.scrollToEnd({ animated: false });
  }, [followBottom, rows.length]);
  // The selectable set is read through a ref so the one stable callback keeps
  // its identity across a table re-render: a new closure here was enough to
  // invalidate every mounted row.
  const selectableSpanningRef = React.useRef(selectableSpanningKeys);
  selectableSpanningRef.current = selectableSpanningKeys;
  const select = React.useCallback((row: TableProps["rows"][number], index: number, modifiers: ListSelectionModifiers): void => {
    if (row.spanning && !selectableSpanningRef.current.has(row.key)) return;
    const now = Date.now();
    if (lastPress.current?.key === row.key && now - lastPress.current.at < 360) onRowDoublePress?.(row.key, index);
    lastPress.current = { key: row.key, at: now };
    rowChoices.current.onSelectionAction({ type: "press", key: row.key, ...modifiers });
  }, [onRowDoublePress]);
  // The vertical thumb, the same 4 pt capsule `PersistentScrollView` draws:
  // the FlatList's overflow is the browser's own `overflow: auto`, and macOS
  // Chrome paints that as an overlay bar that only appears mid-scroll — a list
  // with more rows than it shows had no affordance at all saying so. The
  // metrics are read off the list node: RNW's `onScroll` fires, but the
  // content/viewport pair is cheaper here and stays right when rows resize.
  const listNode = React.useRef<HTMLElement | null>(null);
  // The capsule is drawn in the table's frame, and the frame is taller than the
  // scrolling list: the column header is a sibling above the list, inside the
  // horizontal scroller.  The thumb's travel therefore has to be measured from
  // the list's own top edge, not the frame's -- a capsule anchored to the frame
  // started inside the header and, at the end of a list, stopped a whole header
  // (30 pt) short of the bottom, which reads as a scroll that cannot finish.
  const setFrameRef = React.useCallback((instance: unknown) => {
    frameNode.current = Platform.OS === "web" && instance instanceof HTMLElement ? instance : null;
  }, []);
  const [scrollMetrics, setScrollMetrics] = React.useState({ overflow: false, top: 0, height: 0, offset: 0 });
  const readScrollMetrics = React.useCallback(() => {
    const node = listNode.current;
    if (!node) return;
    // Reading `scrollHeight` forces the browser to lay the list out, and this
    // runs from a mount effect *and* from the ResizeObserver the mount installs
    // -- so every table a pane mounts measured itself twice, before and after
    // its own first paint.  A measurement that finds the same thumb is not a new
    // thumb: returning the state it already holds is React's own bailout, and
    // without it every table re-rendered its whole mounted window (and laid it
    // out again) for a capsule that had not moved.
    const overflow = node.scrollHeight > node.clientHeight + 1;
    const height = overflow ? Math.max(24, (node.clientHeight * node.clientHeight) / node.scrollHeight) : 0;
    // Where the list sits inside the frame it shares with the header: 0 for a
    // source list (no header, no horizontal scroller), the header's height for
    // every data table.  A frame that cannot be read (a native host) leaves the
    // capsule where it was, at the frame's top.
    const frame = frameNode.current;
    const top = frame ? Math.max(0, Math.round(node.getBoundingClientRect().top - frame.getBoundingClientRect().top)) : 0;
    const range = Math.max(1, node.scrollHeight - node.clientHeight);
    const travel = Math.max(0, node.clientHeight - height - 4);
    const offset = Math.min(travel, (node.scrollTop / range) * travel);
    setScrollMetrics((current) => (
      current.overflow === overflow && current.top === top && current.height === height && Math.abs(current.offset - offset) < 0.5
        ? current
        : { overflow, top, height, offset }
    ));
  }, []);
  React.useEffect(() => {
    readScrollMetrics();
    // Rows arriving, resizing, or the pane changing height all move the ratio.
    if (!listNode.current || typeof ResizeObserver === "undefined") return undefined;
    const observer = new ResizeObserver(readScrollMetrics);
    observer.observe(listNode.current);
    return () => observer.disconnect();
  }, [readScrollMetrics, rows.length]);
  const renderRow = React.useCallback(({ item, index }: { item: TableRow; index: number }): React.JSX.Element => <WindowsTableRow
    row={item}
    index={index}
    rowHeight={rowHeight}
    columns={laidOutColumns}
    sourceList={sourceList}
    stripedRows={stripedRows}
    selected={selectedKeysSet.has(item.key)}
    disabled={disabledKeys.has(item.key)}
    secondaryRow={secondaryRowKeysSet.has(item.key)}
    alert={alertKeys.has(item.key)}
    rowSymbol={rowSymbols[index]}
    rowSymbolColor={rowSymbolColors[index]}
    rowImageName={rowImageNames[index]}
    secondaryCellKeys={secondaryKeys}
    detail={rowDetails[index] || undefined}
    selectableSpanning={selectableSpanningKeys.has(item.key)}
    cellPadding={cellHorizontalPadding}
    firstColumnPadding={firstColumnHorizontalPadding}
    onSelect={select}
    onNavigate={Platform.OS === "web" || Platform.OS === "windows" ? navigateRow : undefined}
    onRowFocus={Platform.OS === "web" ? setFocusedRow : undefined}
    onRowNode={Platform.OS === "web" ? onRowNode : undefined}
  />, [alertKeys, cellHorizontalPadding, laidOutColumns, disabledKeys, firstColumnHorizontalPadding, navigateRow, onRowNode, rowDetails, rowHeight, rowImageNames, rowSymbols, rowSymbolColors, secondaryKeys, secondaryRowKeysSet, selectableSpanningKeys, select, selectedKeysSet, setFocusedRow, sourceList, stripedRows]);
  const keyExtractor = React.useCallback((row: TableRow): string => row.key, []);
  const body = <View style={[windowsTableStyles.horizontalBody, !sourceList && { minWidth: totalWidth }]}>
    {!sourceList ? <View style={[windowsTableStyles.header, { minWidth: totalWidth }]}>
      {/* A header cell is inset by the same number its column's cells are, and
          only by that number: the header row used to add its own 8 on top of
          this, so every header sat 8 pt to the right of the text under it and
          a table whose first column has no leading inset began its headings in
          the wrong place.  The inset lives on a cell wrapper rather than on the
          Text so the drag handle can sit on the cell's trailing edge, in the
          gutter between this column and the next. */}
      {laidOutColumns.map((column, columnIndex) => <View key={column.label} style={[windowsTableStyles.headerCell, { width: column.width, paddingLeft: tableColumnInset(columnIndex === 0 ? firstColumnHorizontalPadding : cellHorizontalPadding) }]}>
        <Text numberOfLines={1} style={windowsTableStyles.headerText}>{column.label}</Text>
        <ColumnResizeHandle label={column.label} width={column.width} onResize={(width) => setDraggedWidths((current) => ({ ...current, [column.label]: width }))} />
      </View>)}
    </View> : null}
    <FlatList
      ref={(instance) => {
        verticalList.current = instance;
        // The ref is the VirtualizedList, not a node: its scroll component (the
        // RNW ScrollView) answers `getScrollableNode`, which is the element the
        // browser's own `overflow: auto` lives on.  On the native leaves this
        // host never renders, so a node that has none simply leaves the thumb
        // unassembled.  The platform check comes first: a native bundle has no
        // `HTMLElement`, and `instanceof` evaluates that operand before it could
        // return false.
        const scrollable = (instance as unknown as { getScrollableNode?: () => unknown } | null)?.getScrollableNode?.();
        listNode.current = Platform.OS === "web" && scrollable instanceof HTMLElement ? scrollable : null;
      }}
      data={rows}
      renderItem={renderRow}
      keyExtractor={keyExtractor}
      style={windowsTableStyles.verticalList}
      contentContainerStyle={windowsTableStyles.body}
      {...(Platform.OS === "web" && { tabIndex: -1 })}
      nestedScrollEnabled
      initialNumToRender={24}
      maxToRenderPerBatch={24}
      windowSize={7}
      getItemLayout={(_data, index) => ({ length: rowHeight, offset: rowHeight * index, index })}
      scrollEventThrottle={16}
      onScroll={readScrollMetrics}
      // The end of the list is the oldest row of a log tab: ask for the next
      // page once the reader gets there.  The threshold is in screens, so it
      // fires before the last row is the only thing left to draw.
      onEndReached={onEndReached}
      onEndReachedThreshold={0.6}
      // A target that scrolls out of range while the list is still laying
      // out is dropped instead of thrown: `scrollToIndex` fails loudly by
      // design, and a thrown error here escapes into the host process.
      onScrollToIndexFailed={() => undefined}
      // The capsule beside the frame is this table's one scroll affordance in
      // the browser: the host draws the browser's own bar as soon as it is told
      // to, and a browser configured to always show scroll bars (or a platform
      // that draws them that way) put a second, system-coloured bar beside the
      // capsule -- two scrollbars for one list.  A host that hides them still
      // scrolls: the wheel, the trackpad and the keyboard all reach the list.
      showsVerticalScrollIndicator={Platform.OS !== "web"}
    />
  </View>;
  // The thumb belongs to the table's frame, not to the rows: drawn inside the
  // horizontally scrolled body it travelled with the columns and stood at the
  // trailing edge of the *content* -- 160 pt off the pane's edge on the logs
  // table, where nobody could see it, while the browser's own bar answered for
  // the list instead.  Out here it stays on the frame's edge the way every
  // persistent scroller in this app does, and the metrics are the same list's.
  const scrollThumb = scrollMetrics.overflow && scrollMetrics.height > 0
    ? <View pointerEvents="none" style={[windowsTableStyles.tableScrollThumb, { top: scrollMetrics.top + 2, height: scrollMetrics.height, transform: [{ translateY: scrollMetrics.offset }] }]} />
    : null;
  const frameFocus = Platform.OS === "web" || Platform.OS === "windows" ? {
    tabIndex: rows.length > 0 ? 0 : -1,
    onFocus: (event: React.FocusEvent<HTMLElement>) => {
      if (event.target !== event.currentTarget) return;
      const row = rowNodes.current.get(selectedKey);
      if (!row || row.getAttribute("aria-disabled") === "true") return;
      const visible = listNode.current?.getBoundingClientRect();
      const bounds = row.getBoundingClientRect();
      if (visible && bounds.bottom > visible.top && bounds.top < visible.bottom) row.focus({ preventScroll: true });
    },
    onBlur: (event: React.FocusEvent<HTMLElement>) => {
      if (!event.currentTarget.contains(event.relatedTarget)) {
        pendingRowFocus.current = null;
        setFocusedRow(null);
      }
    },
    ...(Platform.OS === "windows" && { focusable: true, keyDownEvents: TABLE_NATIVE_KEYS }),
    onKeyDown: (event: ListKeyboardEvent & { target?: unknown }) => {
      if (Platform.OS !== "web" || event.target === event.currentTarget) navigateRow(event, -1);
    },
  } as object : undefined;
  return <View ref={setFrameRef} {...frameFocus} style={[windowsTableStyles.root, !framed && windowsTableStyles.borderless, style]}>
    {/* A source list is a navigation pane, so it lays its rows out at the pane's
        own width and never scrolls horizontally.  Wrapping it in the data
        table's horizontal scroller made the sidebar slide sideways by a
        per-selection amount once a row was a few points too wide. */}
    {sourceList ? body : <ScrollView horizontal showsHorizontalScrollIndicator {...(Platform.OS === "web" && { tabIndex: -1 })} style={windowsTableStyles.horizontalScroll} contentContainerStyle={windowsTableStyles.horizontalContent}>{body}</ScrollView>}
    {scrollThumb}
  </View>;
}

// The Windows control layer's one palette and metric set (Fluent 2, light).
//
// Every Windows-only style below reads these instead of repeating a hex value:
// the surface had drifted into four border greys (#c8c8c8, #d0d5dd, #d4d4d8,
// #e4e7ec), three body inks (#1a1a1a, #1f2937, #111827), three corner radii
// (3, 4, 6) and two focus colours (#0078d4 beside the accent #005fb8), so a
// button, a field and a table frame from the same pane never quite matched.
// The values are Fluent 2's own solid fills and strokes, flattened because the
// composition host paints over a solid window rather than a themed brush.
export const WINDOWS_CONTROL = {
  /** ControlStrokeColorDefault: the 1 pt bezel of a button, field or picker. */
  stroke: "#d1d1d1",
  /** ControlStrokeColorSecondary: dividers, row rules, the pane's right edge. */
  strokeSubtle: "#e5e5e5",
  /** ControlStrongStrokeColorDefault: a checkbox or radio box outline. */
  strokeStrong: "#8a8a8a",
  /** ControlFillColorDefault. */
  fill: "#ffffff",
  /** The quiet header band above a table. */
  fillSubtle: "#fafafa",
  /** SolidBackgroundFillColorBase: the shell, its sidebar and its status bar. */
  fillSolid: "#f3f3f3",
  /** SubtleFillColorSecondary: the selected row of a source list. */
  fillSelected: "#e9e9e9",
  /** One step lighter, so hover trails selection instead of matching it. */
  fillHover: "#ececec",
  /** TextFillColorPrimary. */
  text: "#1b1b1b",
  /**
   * The secondary ink: a row that is set aside, a column heading, a hint.
   *
   * It was `#5d5d5d` — 36% ink beside 89% ink — and a pane whose rows say
   * "nothing switched on" and rows that say nothing of the kind became the same
   * block of near-black at 13 pt.  The AppKit table has always drawn this state
   * in `NSColor.secondaryLabelColor`, which is 50% black in the light
   * appearance; that is the value here, so one list reads the same on all three
   * hosts and grey is visibly not black.
   */
  textSecondary: "#808080",
  /** TextFillColorTertiary: glyphs beside a label. */
  textTertiary: "#8a8a8a",
  /** TextFillColorDisabled. */
  textDisabled: "#98a2b3",
  /** AccentFillColorDefault. */
  accent: "#005fb8",
  /** A selected segment's wash behind accent ink. */
  accentSubtle: "#eaf3ff",
  /** SystemFillColorCritical. */
  danger: "#c42b1c",
  /** SystemFillColorCaution, for a row that needs attention. */
  warning: "#8a5a00",
  /** ControlCornerRadius. */
  radius: 4,
  /** The compact control height every Windows button, field and picker shares. */
  controlHeight: 24,
  /** A row of a source list, matching the shell's own 36 pt navigation row. */
  sourceRowHeight: 36,
} as const;

/**
 * The smallest inset a table column gets, on every host.
 *
 * The AppKit table has always clamped both paddings to 8 (`LiteLLMTableMinimumHorizontalPadding`),
 * so a pane that asked for 0 on macOS still put 8 pt between the frame and the
 * first character.  The two fallback hosts took the request literally, and the
 * model list — whose first column is declared with a 0 inset — began its text
 * on the frame's own stroke.  The clamp lives here so the three hosts agree on
 * one number instead of on one author's intent.
 */
const TABLE_MIN_HORIZONTAL_PADDING = 8;
/**
 * The indent a leading `\t` mark stands for, in a cell that has one.
 *
 * The mark says "this row is filed under the group above it".  AppKit prints
 * the character itself and the tab stop indents it; the fallback hosts dropped
 * it, which left the child of a group at the left edge and the group heading
 * indented — the hierarchy upside down.
 */
const TABLE_CELL_MARK_INDENT = 12;

function tableColumnInset(requested: number): number {
  return Math.max(TABLE_MIN_HORIZONTAL_PADDING, requested);
}

const windowsTableStyles = StyleSheet.create({
  root: { minHeight: 120, overflow: "hidden", borderWidth: 1, borderColor: WINDOWS_CONTROL.stroke, borderRadius: WINDOWS_CONTROL.radius, backgroundColor: WINDOWS_CONTROL.fill },
  borderless: { borderWidth: 0, borderRadius: 0, backgroundColor: "transparent" },
  header: { flexDirection: "row", alignItems: "center", minHeight: 30, backgroundColor: WINDOWS_CONTROL.fillSubtle, borderBottomWidth: 1, borderBottomColor: WINDOWS_CONTROL.strokeSubtle },
  headerCell: { flexDirection: "row", alignItems: "center", height: "100%" },
  headerText: { flex: 1, minWidth: 0, color: WINDOWS_CONTROL.textSecondary, fontSize: UI_TIP_FONT_SIZE, fontWeight: "600" },
  // The drag target is the gutter itself: 6 pt wide, full height of the header,
  // and invisible until the pointer is over it.
  resizeHandle: { width: 6, alignSelf: "stretch" },
  resizeHandleHovered: { backgroundColor: WINDOWS_CONTROL.stroke },
  horizontalScroll: { flex: 1, minHeight: 0 },
  horizontalContent: { flexGrow: 1, minHeight: 0 },
  horizontalBody: { flex: 1, minHeight: 0 },
  verticalList: { flex: 1, minHeight: 0 },
  // The table's persistent 4 pt capsule, over the rows' trailing edge.  A
  // browser's own `overflow: auto` bar is an overlay that shows itself only
  // mid-scroll, so a list with more rows than it shows read as a list that
  // ended — the keys list in the provider inspector, four rows of nine.
  // The capsule's `top` is the list's own top edge inside the frame, measured
  // when the table lays out: the column header above the list is not part of
  // the scroller, and a bar anchored to the frame's top did not line up with
  // either end of the list it describes.
  tableScrollThumb: { position: "absolute", right: 2, width: 4, borderRadius: 2, backgroundColor: "rgba(96,96,96,0.55)" },
  body: { flexGrow: 1 },
  row: { minWidth: "100%", borderBottomWidth: 1, borderBottomColor: WINDOWS_CONTROL.strokeSubtle, justifyContent: "center" },
  // A source list is a navigation surface, not a data table: no row rules,
  // a small inset, and a rounded quiet fill.  It is what Windows Settings,
  // Explorer's navigation pane, and NavigationView draw.
  sourceRow: { minWidth: 0, marginHorizontal: 4, borderRadius: 4, borderBottomWidth: 0 },
  sourceRowSelected: { backgroundColor: WINDOWS_CONTROL.fillSelected },
  sourceRowHover: { backgroundColor: WINDOWS_CONTROL.fillHover },
  sourceSelectionIndicator: { position: "absolute", left: 0, width: 3, height: 16, borderRadius: 1.5, backgroundColor: WINDOWS_CONTROL.accent },
  rowStripe: { backgroundColor: WINDOWS_CONTROL.fillSubtle },
  rowSelected: { backgroundColor: WINDOWS_CONTROL.accentSubtle },
  rowSelectionIndicator: { position: "absolute", left: 0, top: 0, bottom: 0, width: 3, backgroundColor: WINDOWS_CONTROL.accent },
  rowDisabled: { opacity: 0.72 },
  // The cells row adds no inset of its own: a cell's inset is the table's
    // `cellHorizontalPadding`, applied per column below, and a container that
    // also padded pushed every cell (and the header above it) off by 8.
  cells: { flexDirection: "row", alignItems: "center" },
  sourceCellTextColumn: { flex: 1, minWidth: 0, justifyContent: "center" },
  sourceCellDetail: { color: WINDOWS_CONTROL.textSecondary, fontSize: UI_TIP_FONT_SIZE, lineHeight: 14 },
  cellView: { flexDirection: "row", alignItems: "center", minWidth: 0 },
  sourceCellViewFlex: { flex: 1, minWidth: 0 },
  cellText: { flexShrink: 1, minWidth: 0, fontSize: UI_FONT_SIZE },
  cell: { color: WINDOWS_CONTROL.text, fontSize: UI_FONT_SIZE },
  sourceImage: { width: 20, height: 20, marginRight: 8, borderRadius: 4 },
  symbol: { width: 20, height: 20, marginRight: 8, fontFamily: GLYPH_FONT_FAMILY, fontSize: 16, lineHeight: 20, textAlign: "center", transform: [{ translateY: 1 }] },
  groupText: { paddingHorizontal: 12, color: WINDOWS_CONTROL.textSecondary, fontSize: UI_TIP_FONT_SIZE, fontWeight: "600" },
});

// The empty lists are module constants, not fresh `[]` defaults: a new array
// on every render invalidated the memoized lookup Sets in `WindowsTable` (and
// with them every mounted row) even when no prop changed.
const EMPTY_STRINGS: string[] = [];

export function NativeTable({ columns, rows, selectedKey = "", selectedKeys, striped = true, compact = true, followBottom = false, scrollToRow = -1, scrollRequest, framed = true, sourceList = false, rowSymbols = EMPTY_STRINGS, rowSymbolColors = EMPTY_STRINGS, rowImageNames = EMPTY_STRINGS, cellHorizontalPadding = 8, firstColumnHorizontalPadding = 8, preserveColumnWidths = false, scrollTrailingColumnOverflow = false, disabledRowKeys = EMPTY_STRINGS, secondaryRowKeys = EMPTY_STRINGS, secondaryCellKeys = EMPTY_STRINGS, rowDetails = EMPTY_STRINGS, selectableSpanningRowKeys = EMPTY_STRINGS, onSelectionChange, onSelectedKeysChange, onRowDoublePress, onEndReached, style, alertRowKeys = EMPTY_STRINGS }: TableProps): React.JSX.Element {
  // Striped rows belong to the list surface, not to its contents: the native
  // table paints its alternating bands across the whole viewport, so an empty
  // list shows the same stripes and reads as a list that happens to have no
  // rows. Deriving this from `rows.length` made every empty list a blank white
  // block, indistinguishable from the pane behind it.
  const stripedRows = striped && !sourceList;
  // One Set per data change, not one per render: `WindowsTable` hands it to
  // every row, so a fresh Set defeated the row memo and re-rendered the whole
  // mounted window whenever the parent published anything.
  const spanningRowKeys = React.useMemo(() => rows.filter((row) => row.spanning).map((row) => row.key), [rows]);
  const selectableSpanningKeys = React.useMemo(() => {
    const spanning = new Set(spanningRowKeys);
    return new Set(selectableSpanningRowKeys.filter((key) => spanning.has(key)));
  }, [spanningRowKeys, selectableSpanningRowKeys]);
  const rowKeys = React.useMemo(() => rows.map((row) => row.key), [rows]);
  const disabledKeys = React.useMemo(() => new Set(disabledRowKeys), [disabledRowKeys]);
  const selectableKeys = React.useMemo(() => new Set(rows
    .filter((row) => !disabledKeys.has(row.key) && (!row.spanning || selectableSpanningKeys.has(row.key)))
    .map((row) => row.key)), [disabledKeys, rows, selectableSpanningKeys]);
  const selectionOptions = React.useMemo(() => ({ isSelectable: (key: string) => selectableKeys.has(key) }), [selectableKeys]);
  const selectedKeysControlled = selectedKeys !== undefined;
  const [internalSelection, setInternalSelection] = React.useState<ListSelectionState>(() => ({
    selectedKeys: selectedKeys ?? (selectedKey ? [selectedKey] : []),
    activeKey: selectedKey || selectedKeys?.[0],
    anchorKey: selectedKey || selectedKeys?.[0],
  }));
  const sourceSelection: ListSelectionState = selectedKeysControlled
    ? { ...internalSelection, selectedKeys: selectedKeys! }
    : internalSelection;
  const selection = normalizeListSelection(rowKeys, sourceSelection, selectionOptions);
  const selectionRef = React.useRef(selection);
  selectionRef.current = selection;
  React.useEffect(() => {
    if (!listSelectionEqual(internalSelection, selection)) setInternalSelection(selection);
  }, [internalSelection, selection]);
  const previousSelectedKey = React.useRef(selectedKey);
  const lastReportedSelection = React.useRef<{ from: string; key: string } | undefined>(undefined);
  React.useEffect(() => {
    if (previousSelectedKey.current === selectedKey) return;
    const previous = previousSelectedKey.current;
    previousSelectedKey.current = selectedKey;
    const reported = lastReportedSelection.current;
    lastReportedSelection.current = undefined;
    if (reported?.from === previous && reported.key === selectedKey) return;
    if (selectedKeysControlled) {
      selectionRef.current = { ...selectionRef.current, activeKey: selectedKey || undefined, anchorKey: selectedKey || undefined };
      setInternalSelection(selectionRef.current);
    } else {
      const next = selectedKey && rowKeys.includes(selectedKey)
        ? reduceListSelection(rowKeys, selectionRef.current, { type: "press", key: selectedKey }, selectionOptions)
        : reduceListSelection(rowKeys, selectionRef.current, { type: "clear" }, selectionOptions);
      selectionRef.current = next;
      setInternalSelection(next);
    }
  }, [rowKeys, selectedKey, selectedKeysControlled, selectionOptions]);
  const reportSelection = React.useCallback((next: ListSelectionState): void => {
    const key = next.activeKey ?? "";
    const index = key ? rowKeys.indexOf(key) : -1;
    if (key) lastReportedSelection.current = { from: selectedKey, key };
    onSelectionChange?.(key, index);
    onSelectedKeysChange?.([...next.selectedKeys], key, index);
  }, [onSelectedKeysChange, onSelectionChange, rowKeys, selectedKey]);
  const applySelectionAction = React.useCallback((action: ListSelectionAction): ListSelectionState => {
    const next = reduceListSelection(rowKeys, selectionRef.current, action, selectionOptions);
    if (listSelectionEqual(next, selectionRef.current)) return next;
    selectionRef.current = next;
    if (!selectedKeysControlled) setInternalSelection(next);
    reportSelection(next);
    return next;
  }, [reportSelection, rowKeys, selectedKeysControlled, selectionOptions]);
  const receiveNativeSelection = React.useCallback((keys: readonly string[], key: string, index: number): void => {
    const next = normalizeListSelection(rowKeys, {
      ...selectionRef.current,
      selectedKeys: keys,
      activeKey: key || undefined,
      anchorKey: key || selectionRef.current.anchorKey,
    }, selectionOptions);
    selectionRef.current = next;
    if (!selectedKeysControlled) setInternalSelection(next);
    if (key) lastReportedSelection.current = { from: selectedKey, key };
    onSelectionChange?.(key, index);
    onSelectedKeysChange?.([...next.selectedKeys], key, index);
  }, [onSelectedKeysChange, onSelectionChange, rowKeys, selectedKey, selectedKeysControlled, selectionOptions]);
  // A scroll *request* is an event, not a state.  `scrollToRow` states where the
  // table should be, and both hosts honour that on every update — which is
  // right for a table rebuilt under the reader, and wrong for a request: the
  // online-usage tab asked to land on the first row of a new page, and the
  // fifteen-second poll re-applied that row on every refresh, dragging the
  // reader back to the top.  A request is therefore delivered to the host for
  // one update and withdrawn afterwards, on both the React and the AppKit path.
  const [scrollDelivery, setScrollDelivery] = React.useState<{ row: number; token: number } | null>(null);
  const deliveredScrollToken = React.useRef<number | undefined>(undefined);
  React.useEffect(() => {
    if (scrollRequest === undefined) return;
    if (deliveredScrollToken.current === scrollRequest.token) return;
    setScrollDelivery(scrollRequest);
  }, [scrollRequest]);
  React.useEffect(() => {
    if (scrollDelivery === null) return undefined;
    // Long enough for the rows the request names to be in the same commit as
    // the request (a page turn stages both), and short enough that the next
    // poll cannot re-apply it.
    const timer = setTimeout(() => {
      deliveredScrollToken.current = scrollDelivery.token;
      setScrollDelivery(null);
    }, 150);
    return () => clearTimeout(timer);
  }, [scrollDelivery]);
  const effectiveScrollToRow = scrollDelivery !== null ? scrollDelivery.row : scrollRequest !== undefined ? -1 : scrollToRow;
  const activeSelectionKey = selection.activeKey ?? selectedKey;
  const visibleSelectedKeys = [...selection.selectedKeys];
  if (Platform.OS === "windows" || Platform.OS === "web") {
    // This React table is the only Windows table path, and the browser's too:
    // a browser has no AppKit table to delegate to, and the fallback below is a
    // one-line-per-row list that drops every column this app reads.  The
    // Windows leaf is already a virtualized React table, so the browser host
    // gets the same rows, columns, stripes and selection instead of a stub.
    return <WindowsTable columns={columns} rows={rows} selectedKey={activeSelectionKey} selectedKeys={visibleSelectedKeys} stripedRows={stripedRows} compact={compact} followBottom={followBottom} scrollToRow={effectiveScrollToRow} framed={framed} sourceList={sourceList} rowSymbols={rowSymbols} rowSymbolColors={rowSymbolColors} rowImageNames={rowImageNames} disabledRowKeys={disabledRowKeys} secondaryRowKeys={secondaryRowKeys} secondaryCellKeys={secondaryCellKeys} rowDetails={rowDetails} selectableSpanningKeys={selectableSpanningKeys}
      // A caller that names its own inset expects it on the web too: these two
      // reached only the macOS table, so a list that asked for 6 or 0 was drawn
      // at this table's fixed 8 and its header 16 — the pane's own alignment
      // was a value the browser silently ignored.
      cellHorizontalPadding={cellHorizontalPadding} firstColumnHorizontalPadding={firstColumnHorizontalPadding}
      onSelect={(row, index, modifiers) => applySelectionAction({ type: "press", key: row.key, ...modifiers })} onSelectionAction={applySelectionAction} onRowDoublePress={onRowDoublePress} onEndReached={onEndReached} alertRowKeys={alertRowKeys} style={[styles.table, style]} />;
  }
  // The macOS bridge props are built per render, and the list above them can be
  // thousands of rows: building them before the platform branch made a Windows
  // log table flatten every cell into a second copy nobody read.
  if (Platform.OS === "macos") {
    // Every key here must also appear in the macOS wrapper's own parameter list:
    // `AppKitControls.tsx` forwards props by hand, so a prop added on one host and
    // forgotten on the other arrives empty instead of failing to compile.
    const nativeProps = {
      columnLabels: columns.map((column) => column.label),
      columnWidths: columns.map((column) => column.width),
      rowKeys: rows.map((row) => row.key),
      // The native tables address cells positionally by row * columnCount, so
      // every row owns exactly one columnCount slice.  A spanning (group) row
      // carries one value for its full-width cell, and a trailing spacer column
      // carries none, so both are padded here — an unpadded row shifted every
      // row after it into its neighbour's columns.
      cells: rows.flatMap((row) => {
        const cells = row.spanning ? [row.cells[0] ?? ""] : row.cells.slice(0, columns.length);
        return [...cells, ...Array(Math.max(0, columns.length - cells.length)).fill("")];
      }),
      // Same positional rule as `cells`, for the same reason: the native table
      // indexes a cell's tooltip by row * columnCount.  A table whose cells all
      // say what they mean sends nothing, not a second copy of the grid.
      cellTooltips: rows.some((row) => (row.tooltips?.length ?? 0) > 0)
        ? rows.flatMap((row) => {
          const tooltips = row.spanning ? [row.tooltips?.[0] ?? ""] : (row.tooltips ?? []).slice(0, columns.length);
          return [...tooltips, ...Array(Math.max(0, columns.length - tooltips.length)).fill("")];
        })
        : EMPTY_STRINGS,
      selectedKey: activeSelectionKey,
      selectedKeys: visibleSelectedKeys,
      alternatingRows: stripedRows,
      compact,
      followBottom,
      // The request, not the standing target: the native table re-applies a
      // non-negative row on every prop update, exactly like the React one.
      scrollToRow: effectiveScrollToRow,
      borderless: !framed,
      sourceList,
      rowSymbols,
      rowSymbolColors,
      rowImageNames,
      disabledRowKeys,
      secondaryRowKeys,
      secondaryCellKeys,
      // An all-empty list is the same as none: the native table reads a non-empty
      // list as "these rows are two lines tall", so the padding below never has to
      // invent a second line the UI did not ask for.
      rowDetails: rows.some((_, index) => (rowDetails[index] ?? "").length > 0)
        ? rows.map((_, index) => rowDetails[index] ?? "")
        : EMPTY_STRINGS,
      alertRowKeys,
      spanningRowKeys,
      selectableSpanningRowKeys: Array.from(selectableSpanningKeys),
    };
    return <AppKitTable {...nativeProps} cellHorizontalPadding={cellHorizontalPadding} firstColumnHorizontalPadding={firstColumnHorizontalPadding} preserveColumnWidths={preserveColumnWidths} scrollTrailingColumnOverflow={scrollTrailingColumnOverflow} onSelectedKeysChange={(event) => receiveNativeSelection(event.nativeEvent.keys, event.nativeEvent.key, event.nativeEvent.index)} onRowDoublePress={(event) => onRowDoublePress?.(event.nativeEvent.key, event.nativeEvent.index)} style={[styles.table, style]} />;
  }
  return <View style={[styles.tableFallback, !framed && styles.tableFallbackUnframed, style]}>{rows.map((row, index) => {
    const selected = visibleSelectedKeys.includes(row.key);
    const stripe = stripedRows && !selected && index % 2 === 1 ? styles.tableFallbackStripe : undefined;
    if (row.spanning) {
      if (!selectableSpanningKeys.has(row.key)) {
        return <View key={row.key} style={[styles.tableFallbackGroupRow, stripe]}><Text numberOfLines={1} style={[styles.selectableTitle, styles.tableFallbackGroupText]}>{row.cells[0] ?? ""}</Text></View>;
      }
      return <Pressable key={row.key} onPress={(event) => applySelectionAction({ type: "press", key: row.key, ...listSelectionModifiers(event as unknown as ListSelectionKeyboardEvent) })} onLongPress={() => onRowDoublePress?.(row.key, index)}><NativeSelectableRow title={row.cells[0] ?? ""} selected={selected} style={[styles.tableFallbackGroupRow, stripe]} /></Pressable>;
    }
    return <Pressable key={row.key} onPress={(event) => applySelectionAction({ type: "press", key: row.key, ...listSelectionModifiers(event as unknown as ListSelectionKeyboardEvent) })} onLongPress={() => onRowDoublePress?.(row.key, index)}><NativeSelectableRow title={row.cells[0] ?? ""} detail={row.cells.slice(1).join(" | ")} selected={selected} style={stripe} /></Pressable>;
  })}</View>;
}

export function NativeTextEditor({ value, documentKey, readOnly, wrap = true, onChangeText, style }: TextEditorProps): React.JSX.Element {
  if (Platform.OS === "macos") {
    return <AppKitTextEditor value={value} documentKey={documentKey} readOnly={readOnly} wrap={wrap} onChangeText={onChangeText} style={[styles.editor, style]} />;
  }
  return <TextInput value={value} editable={!readOnly} multiline onChangeText={onChangeText} style={[styles.editorFallback, style]} />;
}

export function NativePersistentScrollIndicator({ style }: { style?: StyleProp<ViewStyle> }): React.JSX.Element {
  if (Platform.OS === "macos") return <AppKitPersistentScrollIndicator style={style} />;
  return <View pointerEvents="none" style={style} />;
}

/** Native password leaves never pass secret text through React. */
export function NativeSecureTextInput({ domain, field, target = "", label, placeholder, multiline = false, plainText = false, autoCommit = false, disabled, commitRequest, resetRequest, onSecretState, style }: SecureTextInputProps): React.JSX.Element {
  if (Platform.OS === "windows") {
    return <WinUISecureTextInput domain={domain} field={field} target={target} label={label} placeholder={placeholder} multiline={multiline} plainText={plainText} autoCommit={autoCommit} disabled={disabled} commitRequest={commitRequest} resetRequest={resetRequest} onSecretState={(event) => onSecretState?.(event.nativeEvent)} style={style} />;
  }
  if (Platform.OS === "macos") {
    return <AppKitSecureTextInput domain={domain} field={field} target={target} label={label} placeholder={placeholder} multiline={multiline} plainText={plainText} autoCommit={autoCommit} disabled={disabled} commitRequest={commitRequest} resetRequest={resetRequest} onSecretState={(event) => onSecretState?.(event.nativeEvent)} style={style} />;
  }
  return <WebSecureTextInput domain={domain} field={field} target={target} label={label} placeholder={placeholder} multiline={multiline} plainText={plainText} autoCommit={autoCommit} disabled={disabled} commitRequest={commitRequest} resetRequest={resetRequest} onSecretState={onSecretState} style={style} />;
}

/**
 * The browser's password field.
 *
 * The native hosts keep the secret inside their own field so it never enters
 * React state; a browser has no such leaf — the value has to live in an
 * `<input>` in this document.  It is therefore the browser host's own copy of
 * the one exception the Windows host already documents (General's plaintext
 * field): the value is held by the control, handed to Core through the
 * read/stage capability leases, and reported to the pane only as a status —
 * never echoed into a snapshot.
 *
 * What it deliberately does not do: cache a value across mounts, write it to
 * storage, or report it back through `onSecretState`.  A pane learns `dirty`,
 * `saving`, `saved`, `error`, exactly like the native leaves tell it.
 */
function WebSecureTextInput({ domain, field, target, label, placeholder, multiline, plainText, autoCommit, disabled, commitRequest, resetRequest, onSecretState, style }: {
  domain: string;
  field: string;
  target: string;
  label: string;
  placeholder?: string;
  multiline: boolean;
  plainText: boolean;
  autoCommit: boolean;
  disabled?: boolean;
  commitRequest?: number;
  resetRequest?: number;
  onSecretState?: (state: SecureTextInputState) => void;
  style?: StyleProp<ViewStyle>;
}): React.JSX.Element {
  // This leaf stages at the same points the native hosts use: the caller's
  // `commitRequest` (a flush, the close path, or the pane's own Set button),
  // and its own end-editing/Enter for an auto-commit field.  Typing only marks
  // it dirty; a quiet-period timer here wrote half-typed secrets.
  const inputRef = React.useRef<TextInput>(null);
  const edited = React.useRef(false);
  // Read and write the uncontrolled field within the host leaf.
  const fieldId = React.useRef(`yr-secret-${nextSecretFieldId()}`);
  const fieldElement = (): HTMLInputElement | HTMLTextAreaElement | undefined => {
    const node = document.getElementById(fieldId.current);
    if (node instanceof HTMLInputElement || node instanceof HTMLTextAreaElement) return node;
  };
  const setFieldValue = (next: string): void => {
    const node = fieldElement();
    if (node) node.value = next;
  };
  const lastCommit = React.useRef(0);
  // The leaf's own stages have their own request numbers: a caller's request is
  // matched against `lastCommit`, so a sequence shared with it made a later
  // caller request look like an already-handled one and the write was skipped.
  const ownRequest = React.useRef(0);
  // Whether the field holds text the caller has not staged yet.
  const dirty = React.useRef(false);
  const lastReset = React.useRef(resetRequest ?? 0);
  const stateListener = React.useRef(onSecretState);
  stateListener.current = onSecretState;
  const report = (status: string, present: boolean, error = "", revision = 0, request = lastCommit.current): void => {
    stateListener.current?.({ revision, present, status, error, commitRequest: request });
  };
  const stage = React.useCallback((request: number): void => {
    const stager = getBrowserSecretStager();
    const value = fieldElement()?.value ?? "";
    dirty.current = false;
    if (!stager) {
      dirty.current = true;
      report("error", value.length > 0, "The secret field is unavailable", 0, request);
      return;
    }
    report("saving", value.length > 0, "", 0, request);
    void stager({ domain, field, target, value }).then((staged) => {
      // `saved` is the completion state emitted by both native secure-input
      // leaves.  `ready` means an idle/read state; using it here made the
      // WebDAV child ignore a password-only stage, leaving Save disabled even
      // after Core accepted the value.
      report("saved", staged.present, "", staged.revision, request);
      // Text typed while this stage was in flight is a newer draft that no
      // stage has written: report it dirty again after `saved`, or the window
      // close would read the old completion and skip it.
      if ((fieldElement()?.value ?? "") !== value) {
        dirty.current = true;
        report("dirty", true);
      }
    }).catch((error: unknown) => {
      // A refused stage leaves the text where it is so the next blur, Submit or
      // close can try again.
      dirty.current = true;
      report("error", value.length > 0, error instanceof Error ? error.message : "The secret could not be saved", 0, request);
    });
  }, [domain, field, target]);
  React.useEffect(() => {
    let current = true;
    edited.current = false;
    dirty.current = false;
    ownRequest.current = 0;
    setFieldValue("");
    inputRef.current?.clear();
    const reader = getBrowserSecretReader();
    if (!reader) return () => { current = false; };
    report("loading", false);
    void reader({ domain, field, target }).then((secret) => {
      if (!current || edited.current || lastCommit.current !== 0) return;
      if (secret.value) setFieldValue(secret.value);
      report("ready", secret.present);
    }).catch(() => { if (current && !edited.current && lastCommit.current === 0) report("error", false, "The secret field is unavailable"); });
    return () => { current = false; };
  }, [domain, field, target]);
  React.useEffect(() => {
    if (lastReset.current === (resetRequest ?? 0)) return;
    lastReset.current = resetRequest ?? 0;
    edited.current = true;
    dirty.current = false;
    setFieldValue("");
    inputRef.current?.clear();
    report("ready", false);
  }, [resetRequest]);
  React.useEffect(() => {
    // This leaf is the one that asked, so its own stage's write must not be
    // mistaken for a caller's request (`lastCommit` tracks the latter).
    const request = commitRequest ?? 0;
    if (request === 0 || request === lastCommit.current) return;
    lastCommit.current = request;
    stage(request);
  }, [commitRequest, stage]);
  // An auto-commit secret stages when the field loses focus or Enter is
  // pressed, exactly like AppKit's controlTextDidEndEditing and WinUI's
  // StageOnBlur/StageOnSubmit.  Nothing is written while it still has focus.
  const commitFromField = (): void => {
    if (!autoCommit || !dirty.current) return;
    ownRequest.current += 1;
    stage(ownRequest.current);
  };
  return <TextInput
    accessibilityLabel={label}
    placeholder={placeholder}
    placeholderTextColor={webPlaceholderInk()}
    nativeID={fieldId.current}
    ref={inputRef}
    editable={disabled !== true}
    multiline={multiline}
    secureTextEntry={!plainText}
    autoCapitalize="none"
    autoCorrect={false}
    onChangeText={(next) => {
      edited.current = true;
      // The typed text is the field's own until a commit point writes it: the
      // status the pane and the pending registry read is `dirty`, and only the
      // blur/Enter/`commitRequest` paths call `stage`.
      dirty.current = true;
      report("dirty", next.length > 0);
    }}
    onBlur={commitFromField}
    onSubmitEditing={multiline ? undefined : commitFromField}
    style={[styles.webSecretField, multiline && styles.webSecretFieldMultiline, style]}
  />;
}

/** One stable DOM id per secret field, so the host can fill it without state. */
let secretFieldSerial = 0;
function nextSecretFieldId(): number {
  secretFieldSerial += 1;
  return secretFieldSerial;
}

export function NativeSplitView({ paneWidth, minPaneWidth, maxPaneWidth, paneOpen = true, disabled, onPaneWidthChange, children, style }: SplitViewProps): React.JSX.Element {
  const panes = React.Children.toArray(children);
  const leading = panes[0];
  const trailing = panes[1];
  if (!paneOpen) {
    return <View style={[styles.splitFallback, style]}><View style={styles.splitTrailing}>{trailing}</View></View>;
  }
  if (Platform.OS === "macos") {
    return <AppKitSplitView paneWidth={paneWidth} minPaneWidth={minPaneWidth} maxPaneWidth={maxPaneWidth} paneOpen={paneOpen} disabled={disabled} onPaneWidthChange={onPaneWidthChange} style={[styles.splitView, style]}><View style={[styles.splitLeading, { width: paneWidth }]}>{leading}</View><View style={styles.splitTrailing}>{trailing}</View></AppKitSplitView>;
  }
  return <View style={[styles.splitFallback, style]}><View style={[styles.splitLeading, { width: paneWidth }]}>{leading}</View><View style={styles.splitTrailing}>{trailing}</View></View>;
}

/**
 * A title band the surface paints as its own chrome, and its drag handle.
 *
 * The macOS settings window is a full-height content window: the band under
 * the transparent title bar is React's own layout, so AppKit's title bar never
 * covered it and a press there moved nothing.  The band is the window's chrome
 * in every other respect too, so it gets the title bar's one other job --
 * dragging the window -- from a transparent leaf the platform draws over it.
 *
 * The other hosts need nothing here: Windows draws a real title bar, and the
 * page has no window to move, so the region renders nothing there rather than
 * an inert view over their chrome.
 */
export function NativeWindowDragBand({ style }: { style?: StyleProp<ViewStyle> }): React.JSX.Element | null {
  return Platform.OS === "macos" ? <AppKitWindowDragBand style={style} /> : null;
}

const styles = StyleSheet.create({
  button: { minWidth: 28, height: 24 },
  buttonBusy: { flexDirection: "row", alignItems: "center", justifyContent: "center", gap: BUSY_SPINNER_GAP },
  buttonBusyIndicator: { width: BUSY_SPINNER_SIZE, height: BUSY_SPINNER_SIZE },
  busySpinner: { width: BUSY_SPINNER_SIZE, height: BUSY_SPINNER_SIZE },
  // The page's own wheel: a fixed box whose spokes are laid out from its centre
  // and turned as one group, so the slot a caller reserved is the box the wheel
  // occupies — never the system ring's own 20 pt.
  webWheel: { position: "relative", pointerEvents: "none" },
  webWheelSpoke: { position: "absolute", top: 0, left: 0 },
  webWheelBar: { position: "absolute" },
  controlText: { fontSize: UI_FONT_SIZE },
  windowsButton: { minHeight: WINDOWS_CONTROL.controlHeight, minWidth: 28, flexDirection: "row", alignItems: "center", justifyContent: "center", gap: 4, paddingHorizontal: 8, borderRadius: WINDOWS_CONTROL.radius, borderWidth: 1, borderColor: WINDOWS_CONTROL.stroke, backgroundColor: WINDOWS_CONTROL.fill },
  windowsButtonCompact: { minHeight: WINDOWS_CONTROL.controlHeight, paddingHorizontal: 6 },
  windowsButtonLink: { borderWidth: 0, backgroundColor: "transparent", paddingHorizontal: 0 },
  windowsButtonPlainLink: { borderWidth: 0, backgroundColor: "transparent", paddingHorizontal: 0, justifyContent: "flex-start" },
  windowsButtonPrimary: { borderColor: WINDOWS_CONTROL.accent, backgroundColor: WINDOWS_CONTROL.accent },
  windowsButtonDestructive: { borderColor: WINDOWS_CONTROL.danger, backgroundColor: WINDOWS_CONTROL.danger },
  windowsButtonDisabled: { opacity: 0.55 },
  windowsButtonGlyph: { fontFamily: GLYPH_FONT_FAMILY, fontSize: UI_FONT_SIZE, lineHeight: 16 },
  // A ringed mark, sized to the glyph it replaces: 13 pt of circle beside a
  // label, with the character centred inside it by its own line height rather
  // than by the 16 pt the plain glyph uses.
  windowsButtonRing: { width: 13, height: 13, borderRadius: 6.5, borderWidth: 1, alignItems: "center", justifyContent: "center" },
  windowsButtonRingMark: { fontSize: 9, lineHeight: 11, fontWeight: "600" },
  // The drawn power mark: the ring is the mark's circle, and the stem starts
  // above it and reaches the centre, so the two read as one symbol.
  windowsButtonPower: { width: 13, height: 13 },
  windowsButtonPowerRing: { width: 13, height: 13, borderRadius: 6.5, borderWidth: 1 },
  windowsButtonPowerStem: { position: "absolute", left: 6, top: -2, width: 1, height: 8, borderRadius: 0.5 },
  windowsButtonTitle: { fontSize: UI_FONT_SIZE, flexShrink: 1 },
  // The menu trigger's wheel: it takes the leading slot while the menu's action
  // runs, so the title does not slide.  On the page it rides over the select's
  // own leading padding (`WEB_SELECT_BUSY_STYLE` reserves it).
  menuTriggerWheel: { marginRight: 4 },
  webMenuPickerWheel: { position: "absolute", left: 5, top: 0, bottom: 0, justifyContent: "center" },
  windowsButtonLinkTitle: { textDecorationLine: "underline" },
  windowsButtonPlainLinkTitle: { textDecorationLine: "underline", fontWeight: "400" },
  windowsSegmented: { flexDirection: "row", alignItems: "stretch", minHeight: WINDOWS_CONTROL.controlHeight, borderRadius: WINDOWS_CONTROL.radius, borderWidth: 1, borderColor: WINDOWS_CONTROL.stroke, overflow: "hidden", backgroundColor: WINDOWS_CONTROL.fill },
  windowsSegmentedCompact: { minHeight: WINDOWS_CONTROL.controlHeight },
  windowsSegment: { flex: 1, minWidth: 0, alignItems: "center", justifyContent: "center", paddingHorizontal: 6, borderRightWidth: 1, borderRightColor: WINDOWS_CONTROL.strokeSubtle },
  windowsSegmentFirst: { borderTopLeftRadius: WINDOWS_CONTROL.radius - 1, borderBottomLeftRadius: WINDOWS_CONTROL.radius - 1 },
  windowsSegmentLast: { borderRightWidth: 0, borderTopRightRadius: WINDOWS_CONTROL.radius - 1, borderBottomRightRadius: WINDOWS_CONTROL.radius - 1 },
  // One ink for both the tab labels and the toolbar buttons beside them: the
  // 12 pt secondary grey read as a different control family next to a 13 pt
  // button label on the same row.
  windowsSegmentSelected: { backgroundColor: WINDOWS_CONTROL.accentSubtle },
  windowsSegmentText: { color: WINDOWS_CONTROL.textSecondary, fontSize: UI_FONT_SIZE },
  windowsSegmentTextSelected: { color: WINDOWS_CONTROL.accent, fontWeight: "600" },
  windowsCheckboxCompact: { minHeight: WINDOWS_CONTROL.controlHeight },
  // Fluent 2's ToggleSwitch: a 40 x 20 track with a 12 pt knob.  RNW's
  // <Switch> draws its own UIKit-shaped control, so the one surface outside
  // this palette was a grey track with a dark knob in both states, beside
  // Fluent buttons that had just been unified.
  windowsToggle: { minWidth: 40, minHeight: WINDOWS_CONTROL.controlHeight, justifyContent: "center" },
  windowsToggleTrack: { width: 40, height: 20, flexDirection: "row", alignItems: "center", justifyContent: "flex-start", paddingHorizontal: 3, borderWidth: 1, borderRadius: 10, borderColor: WINDOWS_CONTROL.strokeStrong, backgroundColor: "transparent" },
  // The knob's travel comes from the track's own alignment, so no
  // absolutely-positioned child can be left behind by a re-render.
  windowsToggleTrackOn: { justifyContent: "flex-end", borderColor: WINDOWS_CONTROL.accent, backgroundColor: WINDOWS_CONTROL.accent },
  windowsToggleKnob: { width: 12, height: 12, borderRadius: 6, backgroundColor: WINDOWS_CONTROL.textSecondary },
  windowsToggleKnobOn: { backgroundColor: WINDOWS_CONTROL.fill },
  windowsCheckboxBox: { width: 16, height: 16, alignItems: "center", justifyContent: "center", borderWidth: 1, borderColor: WINDOWS_CONTROL.strokeStrong, borderRadius: WINDOWS_CONTROL.radius - 2, backgroundColor: WINDOWS_CONTROL.fill },
  windowsCheckboxBoxChecked: { borderColor: WINDOWS_CONTROL.accent, backgroundColor: WINDOWS_CONTROL.accent },
  windowsCheckboxMark: { color: WINDOWS_CONTROL.fill, fontSize: 12, lineHeight: 14, fontWeight: "700" },
  windowsCheckboxLabel: { color: WINDOWS_CONTROL.text, fontSize: UI_FONT_SIZE, flexShrink: 1 },
  windowsDisabled: { opacity: 0.55 },
  windowsDisabledText: { color: WINDOWS_CONTROL.textDisabled },
  windowsPicker: { minHeight: WINDOWS_CONTROL.controlHeight, flexDirection: "row", alignItems: "center", paddingHorizontal: 6, borderWidth: 1, borderColor: WINDOWS_CONTROL.stroke, borderRadius: WINDOWS_CONTROL.radius, backgroundColor: WINDOWS_CONTROL.fill },
  windowsPickerCompact: { minHeight: WINDOWS_CONTROL.controlHeight },
  windowsPickerDisabled: { opacity: 0.55 },
  windowsPickerText: { flex: 1, minWidth: 0, color: WINDOWS_CONTROL.text, fontSize: UI_FONT_SIZE },
  windowsPickerChevron: { color: WINDOWS_CONTROL.textSecondary, fontSize: UI_TIP_FONT_SIZE, marginLeft: 4 },
  linkButton: { minWidth: 72, minHeight: 22 },
  segmented: { minHeight: 24 },
  toggleFallback: { minWidth: 24, minHeight: 24, justifyContent: "center" },
  checkboxFallback: { minHeight: 24, flexDirection: "row", alignItems: "center", gap: 6 },
  // A radio's own box: 13 pt at 1 pt stroke matches the checkbox beside it, and
  // the dot is the selection state a screen reader hears as `checked`.
  radioRow: { minHeight: 24, flexDirection: "row", alignItems: "center", gap: 6 },
  radioBox: { width: 13, height: 13, borderRadius: 6.5, borderWidth: 1, borderColor: WINDOWS_CONTROL.stroke, alignItems: "center", justifyContent: "center" },
  radioBoxChecked: { borderColor: WINDOWS_CONTROL.accent },
  radioBoxDisabled: { borderColor: WINDOWS_CONTROL.strokeSubtle },
  radioDot: { width: 7, height: 7, borderRadius: 3.5, backgroundColor: WINDOWS_CONTROL.accent },
  radioDotDisabled: { backgroundColor: WINDOWS_CONTROL.stroke },
  staticBooleanIndicator: { width: 16, height: 16, borderWidth: 1, borderColor: WINDOWS_CONTROL.strokeStrong, alignItems: "center", justifyContent: "center", backgroundColor: WINDOWS_CONTROL.fill },
  staticBooleanIndicatorChecked: { backgroundColor: WINDOWS_CONTROL.accentSubtle, borderColor: WINDOWS_CONTROL.accent },
  staticBooleanIndicatorText: { fontSize: UI_TIP_FONT_SIZE, lineHeight: 14, color: WINDOWS_CONTROL.text, fontWeight: "700" },
  selectableRow: { minHeight: 28, justifyContent: "center", paddingHorizontal: 8 },
  selectableRowSelected: { backgroundColor: WINDOWS_CONTROL.accentSubtle },
  selectableText: { gap: 2 },
  selectableTitle: { fontSize: UI_FONT_SIZE },
  selectableDetail: { fontSize: UI_FONT_SIZE, opacity: 0.65 },
  table: { minHeight: 120 },
  // Let the surrounding window provide scrolling when a fallback host needs
  // it; `overflow: scroll` would force an empty scrollbar gutter on every
  // table, even when all rows fit.
  tableFallback: { minHeight: 120, borderWidth: 1, borderColor: WINDOWS_CONTROL.stroke, overflow: "hidden" },
  tableFallbackUnframed: { borderWidth: 0 },
  tableFallbackStripe: { backgroundColor: WINDOWS_CONTROL.fillSubtle },
  tableFallbackGroupRow: { minHeight: 26, justifyContent: "center", paddingHorizontal: 8 },
  tableFallbackGroupText: { fontWeight: "400" },
  editor: { minHeight: 160 },
  editorFallback: { minHeight: 160, textAlignVertical: "top", fontSize: UI_FONT_SIZE },
  webPickerFrame: { minHeight: WINDOWS_CONTROL.controlHeight, justifyContent: "center" },
  // The browser host's secret field keeps the pane's own frame: it is the only
  // credential a browser draws, so it must not look like a browser widget.
  webSecretField: { minHeight: WINDOWS_CONTROL.controlHeight, paddingHorizontal: 6, borderWidth: 1, borderColor: WINDOWS_CONTROL.stroke, borderRadius: WINDOWS_CONTROL.radius, backgroundColor: WINDOWS_CONTROL.fill, color: WINDOWS_CONTROL.text, fontSize: UI_FONT_SIZE },
  webSecretFieldMultiline: { minHeight: 108, paddingTop: 4, paddingBottom: 4, textAlignVertical: "top" },
  windowsTextField: { minHeight: WINDOWS_CONTROL.controlHeight, justifyContent: "center", overflow: "hidden", borderWidth: 1, borderColor: WINDOWS_CONTROL.stroke, borderRadius: WINDOWS_CONTROL.radius, backgroundColor: WINDOWS_CONTROL.fill },
  webTextFieldInput: { flex: 1, minWidth: 0, paddingHorizontal: 8, paddingVertical: 3, fontSize: UI_FONT_SIZE, color: WINDOWS_CONTROL.text, backgroundColor: "transparent" },
  webTextFieldInputMultiline: { paddingTop: 6, paddingBottom: 6, textAlignVertical: "top" },
  // The strip fills the row it was given and scrolls inside it: a browser can
  // show a segmented control wider than its container, a native one cannot.
  // `flexGrow: 0` undoes React Native for Web's own ScrollView default, which
  // otherwise eats the whole column and pushed the toolbar to mid-pane.
  webSegmentedScroll: { width: "100%", flexGrow: 0, flexShrink: 1, minWidth: 0 },
  webSegmentedContent: { minWidth: "100%" },
  webSegment: { flexGrow: 1, flexShrink: 0, minWidth: 64 },
  windowsTextFieldFocused: { borderColor: WINDOWS_CONTROL.accent },
  windowsTextFieldDisabled: { opacity: 0.5 },
  // RNW's Windows single-line leaf ignores `textAlignVertical`, and its own
  // vertical placement is `paddingTop + (contentFrame - naturalHeight) / 2`,
  // where the natural height measures as zero. The line therefore sits at
  // `(frame + paddingTop - paddingBottom) / 2 + half a line`, so the only way to
  // centre it at any frame height is a constant difference between the two
  // paddings: 21 DIP, i.e. one line plus its leading. Measured on the installed
  // build at 192 DPI, this puts a 24 DIP field's ink on the optical centre of
  // its bezel instead of against the bottom edge.
  windowsTextFieldInput: { flex: 1, minWidth: 0, paddingHorizontal: 8, paddingTop: 0, paddingBottom: 21, fontSize: UI_FONT_SIZE, color: WINDOWS_CONTROL.text, backgroundColor: "transparent" },
  // A multiline leaf aligns to the top instead (the host returns early for it),
  // so it only needs even padding around the block of text.
  windowsTextFieldInputMultiline: { paddingTop: 4, paddingBottom: 4, paddingRight: 12, textAlignVertical: "top" },
  splitView: { minHeight: 120, flexDirection: "row" },
  splitFallback: { minHeight: 120, flexDirection: "row" },
  splitLeading: { minWidth: 0, flexShrink: 0 },
  splitTrailing: { minWidth: 0, flex: 1 },
});
