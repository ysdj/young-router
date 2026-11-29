import React from "react";
import {
  StyleSheet,
  type NativeSyntheticEvent,
  type StyleProp,
  type TextInputProps,
  type ViewStyle,
} from "react-native";
import NativeAppKitButton from "./macos/NativeButtonNativeComponent";
import NativeAppKitCheckbox from "./macos/NativeCheckboxNativeComponent";
import NativeAppKitPicker from "./macos/NativePickerNativeComponent";
import NativeAppKitSegmentedControl from "./macos/NativeSegmentedNativeComponent";
import NativeAppKitSelectableRow from "./macos/NativeSelectableRowNativeComponent";
import NativeAppKitTextField from "./macos/NativeTextFieldNativeComponent";
import NativeAppKitSwitch from "./macos/NativeToggleNativeComponent";
import NativeAppKitTable from "./macos/NativeTableNativeComponent";
import NativeAppKitTextEditor from "./macos/NativeTextEditorNativeComponent";
import NativeAppKitPersistentScrollIndicator from "./macos/NativePersistentScrollIndicatorNativeComponent";
import NativeAppKitBusySpinner from "./macos/NativeBusySpinnerNativeComponent";
import NativeAppKitSecureTextInput from "./macos/NativeSecureTextInputNativeComponent";
import NativeAppKitSplitView from "./macos/NativeSplitViewNativeComponent";
import NativeAppKitWindowDrag from "./macos/NativeWindowDragNativeComponent";

export type NativeButtonProps = {
  title: string;
  symbol?: string;
  symbolWithTitle?: boolean;
  /** Draw the symbol after the title (menu buttons read "Title ▾"). */
  symbolTrailing?: boolean;
  /**
   * The hosts that draw their own controls turn this into their picker's
   * shape.  AppKit already has a menu button -- the one this host's other menu
   * triggers are -- so the flag stops here instead of reaching the view: what
   * draws the chevron on macOS is `symbol` with `symbolTrailing`.
   */
  menuTrigger?: boolean;
  /**
   * The rows a host that paints its own list would draw, and the row it
   * reports.  macOS opens its own menu from `onPress` -- the page turns these
   * into a real `<select>` -- so both stop here rather than reaching a view
   * that has no list to put them in.
   */
  menuItems?: string[];
  onMenuChoose?: (index: number) => void;
  /** The button's name for assistive technology; a button states no hover tip. */
  accessibilityLabel?: string;
  disabled?: boolean;
  /**
   * The button's own action is running: the control keeps its title, width,
   * and enabled look and draws a small leading spinner instead.
   */
  busy?: boolean;
  primary?: boolean;
  destructive?: boolean;
  compact?: boolean;
  link?: boolean;
  onPress?: () => void;
  style?: StyleProp<ViewStyle>;
};

type NativeSegmentedProps = {
  labels: string[];
  selectedValue: string;
  disabled?: boolean;
  compact?: boolean;
  overlayLayer?: boolean;
  onChange?: (event: NativeSyntheticEvent<{ value: string; index: number }>) => void;
  style?: StyleProp<ViewStyle>;
};

type NativePickerProps = {
  labels: string[];
  selectedValue: string;
  /** Indices listed but not choosable (a relay whose login has lapsed). */
  disabledIndices?: number[];
  disabled?: boolean;
  compact?: boolean;
  overlayLayer?: boolean;
  /** The row the picker belongs to; the native control reads it for VoiceOver. */
  accessibilityLabel?: string;
  onChange?: (event: NativeSyntheticEvent<{ value: string; index: number }>) => void;
  style?: StyleProp<ViewStyle>;
};

export const AppKitButton = React.forwardRef<any, NativeButtonProps>(function AppKitButton({ menuTrigger: _menuTrigger, menuItems: _menuItems, onMenuChoose: _onMenuChoose, ...props }, ref): React.JSX.Element {
  return <NativeAppKitButton {...props} ref={ref as never} style={[props.link ? styles.linkButton : styles.button, props.style]} />;
});

export function AppKitSegmentedControl({ labels, selectedValue, disabled, compact, overlayLayer = false, onChange, style, ref }: NativeSegmentedProps & { overlayLayer?: boolean; ref?: React.Ref<any> }): React.JSX.Element {
  return <NativeAppKitSegmentedControl ref={ref as never} labels={labels} selectedValue={selectedValue} disabled={disabled} compact={compact} overlayLayer={overlayLayer} onChange={onChange} style={[styles.segmented, style]} />;
}

export function AppKitPicker({ labels, selectedValue, disabledIndices = [], disabled, compact, overlayLayer = false, accessibilityLabel, onChange, style }: NativePickerProps): React.JSX.Element {
  return <NativeAppKitPicker labels={labels} selectedValue={selectedValue} disabledIndices={disabledIndices} disabled={disabled} compact={compact} overlayLayer={overlayLayer} accessibilityLabel={accessibilityLabel} onChange={onChange} style={[styles.picker, style]} />;
}

export function AppKitCheckbox({ label, value, disabled, compact, labelVisible, onValueChange, style }: { label: string; value: boolean; disabled?: boolean; compact?: boolean; labelVisible?: boolean; onValueChange?: (value: boolean) => void; style?: StyleProp<ViewStyle> }): React.JSX.Element {
  return <NativeAppKitCheckbox label={label} labelVisible={labelVisible} value={value} disabled={disabled} compact={compact} onValueChange={(event) => onValueChange?.(event.nativeEvent.value)} style={[styles.checkbox, style]} />;
}

export function AppKitTextField({ style, onChangeText, onSubmitEditing, onBlur, search = false, borderless = false, ...props }: TextInputProps & { search?: boolean; borderless?: boolean }): React.JSX.Element {
  return <NativeAppKitTextField value={props.value} placeholder={props.placeholder} multiline={props.multiline} secureTextEntry={props.secureTextEntry} search={search} borderless={borderless} disabled={props.editable === false} onChangeText={(event) => onChangeText?.(event.nativeEvent.text)} onBlur={() => onBlur?.({} as never)} onSubmitEditing={(event) => onSubmitEditing?.({ ...event, nativeEvent: { text: event.nativeEvent.text } } as never)} accessibilityLabel={props.accessibilityLabel} style={[styles.textField, style]} />;
}

export function AppKitToggle({ value, disabled, onValueChange, style, accessibilityLabel }: { value: boolean; disabled?: boolean; onValueChange?: (value: boolean) => void; style?: StyleProp<ViewStyle>; accessibilityLabel?: string }): React.JSX.Element {
  return <NativeAppKitSwitch value={value} disabled={disabled} onValueChange={(event) => onValueChange?.(event.nativeEvent.value)} accessibilityLabel={accessibilityLabel} style={style} />;
}

export function AppKitSelectableRow({ title, detail, selected, disabled, onPress, style }: { title: string; detail?: string; selected?: boolean; disabled?: boolean; onPress?: () => void; style?: StyleProp<ViewStyle> }): React.JSX.Element {
  return <NativeAppKitSelectableRow title={title} detail={detail} selected={selected} disabled={disabled} onPress={() => onPress?.()} style={[styles.selectableRow, style]} />;
}

export function AppKitTable({ columnLabels, columnWidths, rowKeys, cells, cellTooltips, selectedKey, selectedKeys, alternatingRows, compact, followBottom, scrollToRow, borderless, sourceList, rowSymbols, rowSymbolColors, rowImageNames, cellHorizontalPadding, firstColumnHorizontalPadding, preserveColumnWidths, scrollTrailingColumnOverflow, disabledRowKeys, secondaryRowKeys, secondaryCellKeys, rowDetails, alertRowKeys, spanningRowKeys, selectableSpanningRowKeys, onSelectedKeysChange, onRowDoublePress, style }: { columnLabels: string[]; columnWidths: number[]; rowKeys: string[]; cells: string[]; cellTooltips?: string[]; selectedKey: string; selectedKeys?: readonly string[]; alternatingRows?: boolean; compact?: boolean; followBottom?: boolean; scrollToRow?: number; borderless?: boolean; sourceList?: boolean; rowSymbols?: string[]; rowSymbolColors?: string[]; rowImageNames?: string[]; cellHorizontalPadding?: number; firstColumnHorizontalPadding?: number; preserveColumnWidths?: boolean; scrollTrailingColumnOverflow?: boolean; disabledRowKeys?: string[]; secondaryRowKeys?: string[]; secondaryCellKeys?: string[]; /** One optional second line per row, under its text. */ rowDetails?: string[]; /** Rows whose text renders in the secondary line, under its own text. */ alertRowKeys?: string[]; spanningRowKeys?: string[]; /** Spanning rows that are entries of their own and select like ordinary rows. */ selectableSpanningRowKeys?: string[]; onSelectedKeysChange?: (event: NativeSyntheticEvent<{ keys: string[]; key: string; index: number }>) => void; onRowDoublePress?: (event: NativeSyntheticEvent<{ key: string; index: number }>) => void; style?: StyleProp<ViewStyle> }): React.JSX.Element {
  return <NativeAppKitTable columnLabels={columnLabels} columnWidths={columnWidths} rowKeys={rowKeys} cells={cells} cellTooltips={cellTooltips} selectedKey={selectedKey} selectedKeys={selectedKeys} alternatingRows={alternatingRows} compact={compact} followBottom={followBottom} scrollToRow={scrollToRow} borderless={borderless} sourceList={sourceList} rowSymbols={rowSymbols} rowSymbolColors={rowSymbolColors} rowImageNames={rowImageNames} cellHorizontalPadding={cellHorizontalPadding} firstColumnHorizontalPadding={firstColumnHorizontalPadding} preserveColumnWidths={preserveColumnWidths} scrollTrailingColumnOverflow={scrollTrailingColumnOverflow} disabledRowKeys={disabledRowKeys} secondaryRowKeys={secondaryRowKeys} secondaryCellKeys={secondaryCellKeys} rowDetails={rowDetails} alertRowKeys={alertRowKeys} spanningRowKeys={spanningRowKeys} selectableSpanningRowKeys={selectableSpanningRowKeys} onSelectedKeysChange={onSelectedKeysChange} onRowDoublePress={onRowDoublePress} style={[styles.table, style]} />;
}

export function AppKitTextEditor({ value, documentKey, readOnly, wrap, onChangeText, style }: { value: string; documentKey?: string; readOnly?: boolean; wrap?: boolean; onChangeText?: (text: string) => void; style?: StyleProp<ViewStyle> }): React.JSX.Element {
  return <NativeAppKitTextEditor value={value} documentKey={documentKey} readOnly={readOnly} wrap={wrap} onChangeText={(event) => onChangeText?.(event.nativeEvent.text)} style={[styles.editor, style]} />;
}

export function AppKitPersistentScrollIndicator({ style }: { style?: StyleProp<ViewStyle> }): React.JSX.Element {
  return <NativeAppKitPersistentScrollIndicator enabled pointerEvents="none" style={style} />;
}

/// The app's one busy wheel (`AppKitBusySpinner`), mounted as a native view so a
/// standalone wait spins exactly like the 分组管理 sheet's and the busy button's.
export function AppKitBusySpinner({ accessibilityLabel, running = true, style }: { accessibilityLabel?: string; running?: boolean; style?: StyleProp<ViewStyle> }): React.JSX.Element {
  return <NativeAppKitBusySpinner accessibilityLabel={accessibilityLabel} running={running} pointerEvents="none" style={style} />;
}

export type SecureTextInputState = {
  revision: number;
  present: boolean;
  status: string;
  error: string;
  commitRequest: number;
};

export function AppKitSecureTextInput({ domain, field, target = "", label, placeholder, multiline = false, plainText = false, autoCommit = false, disabled, commitRequest, resetRequest, onSecretState, style }: { domain: string; field: string; target?: string; label: string; placeholder?: string; multiline?: boolean; plainText?: boolean; autoCommit?: boolean; disabled?: boolean; commitRequest?: number; resetRequest?: number; onSecretState?: (event: NativeSyntheticEvent<SecureTextInputState>) => void; style?: StyleProp<ViewStyle> }): React.JSX.Element {
  return <NativeAppKitSecureTextInput domain={domain} field={field} target={target} label={label} placeholder={placeholder} multiline={multiline} plainText={plainText} autoCommit={autoCommit} disabled={disabled} commitRequest={commitRequest} resetRequest={resetRequest} onSecretState={onSecretState} style={[styles.textField, style]} />;
}

export function AppKitSplitView({ paneWidth, minPaneWidth, maxPaneWidth, paneOpen, disabled, onPaneWidthChange, children, style }: { paneWidth: number; minPaneWidth: number; maxPaneWidth: number; paneOpen?: boolean; disabled?: boolean; onPaneWidthChange?: (width: number) => void; children?: React.ReactNode; style?: StyleProp<ViewStyle> }): React.JSX.Element {
  return <NativeAppKitSplitView paneWidth={paneWidth} minPaneWidth={minPaneWidth} maxPaneWidth={maxPaneWidth} paneOpen={paneOpen} disabled={disabled} onPaneWidthChange={(event) => onPaneWidthChange?.(event.nativeEvent.width)} style={[styles.splitView, style]}>{children}</NativeAppKitSplitView>;
}

/**
 * The drag handle for a title band the surface paints itself.
 *
 * A full-height content window has no AppKit title bar over that band, so the
 * band's own press has to start the window's drag session; the leaf does that
 * and draws nothing.  It is the macOS leaf only: whether a host needs it is the
 * platform layer's call (`NativeWindowDragBand`).
 */
export function AppKitWindowDragBand({ style }: { style?: StyleProp<ViewStyle> }): React.JSX.Element {
  return <NativeAppKitWindowDrag style={style} />;
}

const styles = StyleSheet.create({
  button: { minWidth: 28, height: 24 },
  linkButton: { minWidth: 72, minHeight: 22 },
  segmented: { width: 224, height: 24 },
  picker: { minWidth: 160, height: 24 },
  checkbox: { minHeight: 20 },
  textField: { minHeight: 24 },
  selectableRow: { minHeight: 28 },
  table: { minHeight: 120 },
  editor: { minHeight: 160 },
  splitView: { minHeight: 120 },
});
