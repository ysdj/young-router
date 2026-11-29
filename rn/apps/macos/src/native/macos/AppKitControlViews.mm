#import "AppKitControlViews.h"

#import <AppKit/AppKit.h>
#import <QuartzCore/QuartzCore.h>
#import <React/RCTComponent.h>
#import <React/RCTUIKit.h>
#import <WebKit/WebKit.h>
#import "YoungRouter-Swift.h"

#import <react/renderer/components/LiteLLMMacControls/ComponentDescriptors.h>
#import <react/renderer/components/LiteLLMMacControls/EventEmitters.h>
#import <react/renderer/components/LiteLLMMacControls/Props.h>
#import <react/renderer/components/LiteLLMMacControls/RCTComponentViewHelpers.h>

#import <algorithm>
#import <set>
#include <cmath>
#include <memory>
#include <objc/runtime.h>
#include <string>
#include <vector>

using namespace facebook::react;

@interface LiteLLMTextEditorViewportState : NSObject
@property(nonatomic) NSPoint origin;
@property(nonatomic) NSRange selection;
@property(nonatomic) BOOL followsBottom;
@end

@implementation LiteLLMTextEditorViewportState
@end

namespace {

constexpr CGFloat LiteLLMUIFontSize = 13.0;
constexpr CGFloat LiteLLMTableMinimumHorizontalPadding = 8.0;
constexpr CGFloat LiteLLMTableHeaderHorizontalPadding = 6.0;
// One leading tab in a cell steps the row hierarchy in.  AppKit's default tab
// interval is 28 pt, which eats the first column's room for its own text, so
// the indent uses one narrow stop instead.
constexpr CGFloat LiteLLMTableRowIndentWidth = 16.0;
// Content-sized log tables can hold thousands of rows.  Measuring every cell on
// each refresh would stall the main thread, so the width scan that sizes the
// trailing column is bounded to the newest rows the table shows first.
constexpr NSUInteger LiteLLMTableMeasuredRowLimit = 200;

NSDictionary<NSString *, id> *ImmediateLayerActions()
{
  static NSDictionary<NSString *, id> *actions;
  static dispatch_once_t onceToken;
  dispatch_once(&onceToken, ^{
    id disabled = NSNull.null;
    actions = @{
      @"backgroundColor": disabled,
      @"bounds": disabled,
      @"contents": disabled,
      @"opacity": disabled,
      @"position": disabled,
      @"shadowColor": disabled,
      @"shadowOffset": disabled,
      @"shadowOpacity": disabled,
      @"shadowPath": disabled,
      @"shadowRadius": disabled,
      @"transform": disabled,
    };
  });
  return actions;
}

void ConfigureImmediateView(NSView *view)
{
  if (view == nil) return;
  view.wantsLayer = YES;
  view.layer.actions = ImmediateLayerActions();
}

NSString *StringFromStdString(const std::string &value)
{
  return [[NSString alloc] initWithBytes:value.data()
                                  length:value.size()
                                encoding:NSUTF8StringEncoding] ?: @"";
}

std::string StdStringFromString(NSString *value)
{
  const char *utf8 = value.UTF8String;
  return utf8 == nullptr ? std::string{} : std::string{utf8};
}

void ConfigureSingleLineTextField(NSTextField *field)
{
  // AppKit animates its native focus ring. The field subclasses below overlay
  // the same focus-colored border without replacing the native gray bezel.
  field.focusRingType = NSFocusRingTypeNone;
  field.maximumNumberOfLines = 1;
  field.usesSingleLineMode = YES;
  field.lineBreakMode = NSLineBreakByTruncatingTail;
  NSTextFieldCell *cell = (NSTextFieldCell *)field.cell;
  cell.wraps = NO;
  cell.scrollable = YES;
}

NSInteger SegmentIndex(const std::vector<std::string> &labels, const std::string &selectedValue)
{
  const auto selected = std::find(labels.begin(), labels.end(), selectedValue);
  return selected == labels.end() ? -1 : static_cast<NSInteger>(std::distance(labels.begin(), selected));
}

// Plaintext values this process already read through Core's native lease,
// keyed by domain/field/target.  A lease read is a two-request Core round
// trip, and a pane re-selects the same key after every window or snapshot
// change, so a value the app already read is shown at once instead of leaving
// the field on its loading hint.  The memo is bounded, and a value the user
// stages or clears replaces it.
static const NSUInteger LiteLLMPlainTextMemoLimit = 256;

static NSMutableDictionary<NSString *, NSString *> *LiteLLMPlainTextSecretMemo(void)
{
  static NSMutableDictionary<NSString *, NSString *> *memo = nil;
  static dispatch_once_t once;
  dispatch_once(&once, ^{ memo = [NSMutableDictionary dictionary]; });
  return memo;
}

static NSString *LiteLLMPlainTextMemoKey(NSString *domain, NSString *field, NSString *target)
{
  return [NSString stringWithFormat:@"%@\u001f%@\u001f%@", domain ?: @"", field ?: @"", target ?: @""];
}

static void LiteLLMRememberPlainText(NSString *domain, NSString *field, NSString *target, NSString *value)
{
  if (domain.length == 0 || field.length == 0) return;
  NSMutableDictionary<NSString *, NSString *> *memo = LiteLLMPlainTextSecretMemo();
  NSString *key = LiteLLMPlainTextMemoKey(domain, field, target);
  if (value.length == 0) {
    [memo removeObjectForKey:key];
    return;
  }
  [memo setObject:value forKey:key];
  while (memo.count > LiteLLMPlainTextMemoLimit) {
    NSString *oldest = memo.allKeys.firstObject;
    if (oldest == nil) break;
    [memo removeObjectForKey:oldest];
  }
}

static void LiteLLMForgetPlainText(NSString *domain, NSString *field, NSString *target)
{
  LiteLLMRememberPlainText(domain, field, target, @"");
}

NSAttributedString *TableHeaderTitle(NSString *title)
{
  NSMutableParagraphStyle *paragraph = [NSMutableParagraphStyle new];
  paragraph.lineBreakMode = NSLineBreakByTruncatingTail;
  paragraph.firstLineHeadIndent = LiteLLMTableHeaderHorizontalPadding;
  paragraph.headIndent = LiteLLMTableHeaderHorizontalPadding;
  paragraph.tailIndent = -LiteLLMTableHeaderHorizontalPadding;

  return [[NSAttributedString alloc] initWithString:title attributes:@{
    NSFontAttributeName: [NSFont systemFontOfSize:LiteLLMUIFontSize weight:NSFontWeightMedium],
    NSForegroundColorAttributeName: NSColor.labelColor,
    NSParagraphStyleAttributeName: paragraph,
  }];
}

NSImage *ButtonSymbolImage(const std::string &symbol)
{
  NSString *symbolName = nil;
  if (symbol == "check") {
    symbolName = @"checkmark";
  } else if (symbol == "close") {
    symbolName = @"xmark";
  } else if (symbol == "copy") {
    symbolName = @"doc.on.doc";
  } else if (symbol == "edit") {
    symbolName = @"pencil";
  } else if (symbol == "import") {
    symbolName = @"tray.and.arrow.down";
  } else if (symbol == "help") {
    symbolName = @"questionmark.circle";
  } else if (symbol == "info") {
    symbolName = @"info.circle";
  } else if (symbol == "power-off") {
    symbolName = @"power";
  } else if (symbol == "power-on") {
    symbolName = @"power.circle.fill";
  } else if (symbol == "minus") {
    symbolName = @"minus";
  } else if (symbol == "pause") {
    symbolName = @"pause.fill";
  } else if (symbol == "play") {
    symbolName = @"play.fill";
  } else if (symbol == "plus") {
    symbolName = @"plus";
  } else if (symbol == "refresh") {
    symbolName = @"arrow.clockwise";
  } else if (symbol == "trash") {
    symbolName = @"trash";
  } else if (symbol == "chevron-up") {
    symbolName = @"chevron.up";
  } else if (symbol == "chevron-down") {
    symbolName = @"chevron.down";
  } else if (symbol == "chevron-up-down") {
    // The indicator a native pull-down button carries.
    symbolName = @"chevron.up.chevron.down";
  }
  return symbolName == nil
      ? nil
      : [NSImage imageWithSystemSymbolName:symbolName accessibilityDescription:nil];
}

// Centers a menu indicator inside the title's own line box.
//
// A trailing image is laid out as part of the button's content line, so one
// taller than the text grows that line downward and pushes the title with it.
// Measured on the probe button: 11 px of bezel above the label against 6 below,
// where a button with no indicator measured 7 and 10.  Drawing the glyph into a
// canvas the height of the font's own line keeps the line unchanged, so the
// title sits where every other button's does.
NSImage *ButtonTrailingSymbolImage(NSImage *symbol, NSFont *font)
{
  if (symbol == nil || font == nil) {
    return symbol;
  }
  const CGFloat lineHeight = ceil(font.ascender - font.descender);
  if (lineHeight <= 0.0 || symbol.size.height <= 0.0) {
    return symbol;
  }
  const NSSize canvasSize = NSMakeSize(symbol.size.width, MAX(lineHeight, symbol.size.height));
  NSImage *centered = [[NSImage alloc] initWithSize:canvasSize];
  [centered lockFocus];
  [symbol drawInRect:NSMakeRect(0.0, (canvasSize.height - symbol.size.height) / 2.0,
                                symbol.size.width, symbol.size.height)
            fromRect:NSZeroRect
           operation:NSCompositingOperationSourceOver
            fraction:1.0];
  [centered unlockFocus];
  // Templates follow the bezel's ink instead of the artwork's own colors.
  // `template` is a C++ keyword, so this file cannot use the dot syntax.
  [centered setTemplate:YES];
  return centered;
}

NSFont *TableCellFont()
{
  return [NSFont systemFontOfSize:LiteLLMUIFontSize weight:NSFontWeightRegular];
}

// The settings sidebar follows the native reference: a 13.5pt medium label, a
// half step above the 13pt body text.
constexpr CGFloat LiteLLMSourceListFontSize = 13.5;
// A source-list row's second line: the app's one tip step, one point under the
// rail's name rather than a size of its own.
constexpr CGFloat LiteLLMSourceListDetailFontSize = 12.0;

NSFont *SourceListFont()
{
  return [NSFont systemFontOfSize:LiteLLMSourceListFontSize weight:NSFontWeightMedium];
}

// The sidebar title keeps the sidebar's own vibrancy ink: the primary label
// color resolved for the vibrant appearance the sidebar material installs.  A
// raw catalog label color is painted opaque black in this table, which reads
// darker than the shell's app title, while the resolved sidebar ink is the same
// tone that title and the system settings sidebar use (about 70% black in the
// light appearance, 90% white in the dark one).
NSColor *SourceListTitleColor(NSAppearance *appearance)
{
  NSAppearanceName match = [appearance bestMatchFromAppearancesWithNames:@[
    NSAppearanceNameAqua,
    NSAppearanceNameDarkAqua,
  ]];
  const BOOL dark = [match isEqualToString:NSAppearanceNameDarkAqua];
  NSAppearance *sidebar = [NSAppearance appearanceNamed:dark ? NSAppearanceNameVibrantDark
                                                            : NSAppearanceNameVibrantLight];
  if (@available(macOS 11.0, *)) {
    __block NSColor *resolved = nil;
    if (sidebar != nil) {
      [sidebar performAsCurrentDrawingAppearance:^{
        resolved = [NSColor.labelColor colorUsingColorSpace:NSColorSpace.sRGBColorSpace];
      }];
    }
    if (resolved != nil) {
      return resolved;
    }
  }
  return NSColor.labelColor;
}

NSAttributedString *TableCellTitle(NSString *title, NSColor *color)
{
  NSMutableParagraphStyle *paragraph = [NSMutableParagraphStyle new];
  paragraph.lineBreakMode = NSLineBreakByTruncatingTail;
  paragraph.defaultTabInterval = LiteLLMTableRowIndentWidth;
  paragraph.tabStops = @[[[NSTextTab alloc] initWithTextAlignment:NSTextAlignmentLeft
                                                        location:LiteLLMTableRowIndentWidth
                                                         options:@{}]];

  return [[NSAttributedString alloc] initWithString:title attributes:@{
    NSFontAttributeName: TableCellFont(),
    NSForegroundColorAttributeName: color,
    NSParagraphStyleAttributeName: paragraph,
  }];
}

// Sidebar badges use a compact rounded square behind a white SF Symbol, the
// shape macOS uses for source-list icons. The shared shell passes sRGB hex
// colors so both hosts render the same badge.
NSColor *SourceListBadgeColor(NSString *hex)
{
  NSString *value = [hex stringByReplacingOccurrencesOfString:@"#" withString:@""];
  if (value.length != 6 && value.length != 8) return NSColor.controlAccentColor;
  unsigned int rgba = 0;
  if (![[NSScanner scannerWithString:value] scanHexInt:&rgba]) return NSColor.controlAccentColor;
  const CGFloat alpha = value.length == 8 ? ((rgba >> 24) & 0xFF) / 255.0 : 1.0;
  return [NSColor colorWithSRGBRed:((rgba >> 16) & 0xFF) / 255.0
                             green:((rgba >> 8) & 0xFF) / 255.0
                              blue:(rgba & 0xFF) / 255.0
                             alpha:alpha];
}

NSAttributedString *SelectableRowTitle(NSString *title, NSString *detail)
{
  NSMutableParagraphStyle *paragraph = [NSMutableParagraphStyle new];
  paragraph.lineBreakMode = NSLineBreakByTruncatingTail;
  paragraph.maximumLineHeight = 16;

  NSDictionary *titleAttributes = @{
    NSFontAttributeName: [NSFont systemFontOfSize:LiteLLMUIFontSize weight:NSFontWeightRegular],
    NSForegroundColorAttributeName: NSColor.labelColor,
    NSParagraphStyleAttributeName: paragraph,
  };
  NSMutableAttributedString *result = [[NSMutableAttributedString alloc] initWithString:title attributes:titleAttributes];
  if (detail.length > 0) {
    NSMutableParagraphStyle *detailParagraph = [paragraph mutableCopy];
    detailParagraph.maximumLineHeight = 14;
    [result appendAttributedString:[[NSAttributedString alloc] initWithString:[@"\n" stringByAppendingString:detail]
                                                                    attributes:@{
      NSFontAttributeName: [NSFont systemFontOfSize:LiteLLMUIFontSize],
      NSForegroundColorAttributeName: NSColor.secondaryLabelColor,
      NSParagraphStyleAttributeName: detailParagraph,
    }]];
  }
  return result;
}

BOOL TextEditorIsFollowingBottom(NSScrollView *scrollView, NSTextView *textView)
{
  [textView.layoutManager ensureLayoutForTextContainer:textView.textContainer];
  NSRect visibleRect = scrollView.contentView.bounds;
  NSRect documentRect = textView.bounds;
  return NSHeight(documentRect) <= NSHeight(visibleRect) ||
      NSMaxY(visibleRect) >= NSMaxY(documentRect) - 4.0;
}

BOOL TableIsFollowingBottom(NSScrollView *scrollView, NSTableView *tableView)
{
  NSRect visibleRect = scrollView.contentView.bounds;
  NSRect documentRect = tableView.bounds;
  return NSHeight(documentRect) <= NSHeight(visibleRect) ||
      NSMaxY(visibleRect) >= NSMaxY(documentRect) - 4.0;
}

void RestoreTextEditorViewport(NSScrollView *scrollView,
                               NSTextView *textView,
                               NSPoint previousOrigin,
                               BOOL followBottom)
{
  [textView.layoutManager ensureLayoutForTextContainer:textView.textContainer];
  NSClipView *clipView = scrollView.contentView;
  NSRect documentRect = textView.bounds;
  CGFloat maximumX = MAX(NSMinX(documentRect), NSMaxX(documentRect) - NSWidth(clipView.bounds));
  CGFloat maximumY = MAX(NSMinY(documentRect), NSMaxY(documentRect) - NSHeight(clipView.bounds));
  NSPoint restoredOrigin = NSMakePoint(
      MIN(MAX(previousOrigin.x, NSMinX(documentRect)), maximumX),
      followBottom
          ? maximumY
          : MIN(MAX(previousOrigin.y, NSMinY(documentRect)), maximumY));
  [clipView scrollToPoint:restoredOrigin];
  [scrollView reflectScrolledClipView:clipView];
}

LiteLLMTextEditorViewportState *CaptureTextEditorViewport(NSScrollView *scrollView,
                                                          NSTextView *textView)
{
  LiteLLMTextEditorViewportState *state = [LiteLLMTextEditorViewportState new];
  state.origin = scrollView.contentView.bounds.origin;
  state.selection = textView.selectedRange;
  state.followsBottom = TextEditorIsFollowingBottom(scrollView, textView);
  return state;
}

void RestoreTextEditorState(NSScrollView *scrollView,
                            NSTextView *textView,
                            LiteLLMTextEditorViewportState *state)
{
  if (state == nil) {
    [textView setSelectedRange:NSMakeRange(0, 0)];
    RestoreTextEditorViewport(scrollView, textView, NSZeroPoint, YES);
    return;
  }

  NSUInteger selectionLocation = MIN(state.selection.location, textView.string.length);
  NSUInteger selectionLength = MIN(state.selection.length, textView.string.length - selectionLocation);
  [textView setSelectedRange:NSMakeRange(selectionLocation, selectionLength)];
  RestoreTextEditorViewport(scrollView, textView, state.origin, state.followsBottom);
}

} // namespace

static NSUserInterfaceItemIdentifier const LiteLLMTabStopIdentifier = @"LiteLLMTabStop";

static BOOL LiteLLMTabStopIsEligible(NSView *view)
{
  if (view == nil || view.window == nil || view.hiddenOrHasHiddenAncestor || NSIsEmptyRect(view.visibleRect)) {
    return NO;
  }
  if ([view isKindOfClass:NSControl.class] && !((NSControl *)view).enabled) {
    return NO;
  }
  if ([view isKindOfClass:NSTextField.class] && !((NSTextField *)view).editable) {
    return NO;
  }
  if ([view isKindOfClass:NSTextView.class] && !((NSTextView *)view).editable) {
    return NO;
  }
  return YES;
}

// A React view that answers a click but must not count as covering the pane
// for the keyboard.  The shared UI's help tip draws a window-sized dismiss
// layer behind its note; a tip is transient, never modal, so Tab has to keep
// walking the controls behind it instead of being trapped on the mark.
static NSString *const LiteLLMTabTransparentHitId = @"young-router-tab-transparent";

// What the user can actually see of a control, in its own coordinates.  The
// middle of `bounds` is the wrong point for a view that grows inside a clip: a
// multiline editor is the document view of its scroll view, so a 2,100 pt
// document has its centre far below a 120 pt viewport, the hit test there
// answers nil, and the editor — visible, editable, and the only way into that
// field — drops out of the tab chain.  The intersection with the nearest clip
// view is the slice a click can reach.
static NSRect LiteLLMTabStopProbeRect(NSView *view)
{
  NSView *clip = view.superview;
  while (clip != nil && ![clip isKindOfClass:NSClipView.class]) {
    clip = clip.superview;
  }
  if (clip == nil) {
    return view.bounds;
  }
  return NSIntersectionRect(view.bounds, [clip convertRect:clip.bounds toView:view]);
}

// A stop the window would not hand a click to is not reachable: a relay dialog
// draws as an absolute overlay inside the route, and every control under its
// scrim is still mounted with the tab identifier attached.  The chain used to
// walk those too, so Tab inside 新建密钥 moved focus onto the dimmed table and
// buttons behind the question.  Asking the window's own hit test is what makes
// the overlay a real modal surface: a covered control is skipped, and the loop
// below already tries every offset before giving up, so a dialog whose content
// is itself the topmost view still cycles normally.
//
// Only the control itself, one of its subviews (the field editor is one), or
// a hit that stops on the transparent dismiss layer counts.  An ancestor is
// not a hit on the control: accepting one made a control scrolled out of its
// clip view pass, because the hit test landed on the scroll view that clips it.
static BOOL LiteLLMTabStopIsReachable(NSView *view)
{
  NSWindow *window = view.window;
  NSView *content = window.contentView;
  if (content == nil || !view.acceptsFirstResponder) {
    return NO;
  }
  const NSRect probe = LiteLLMTabStopProbeRect(view);
  if (NSIsEmptyRect(probe)) {
    return NO;
  }
  const NSPoint center = NSMakePoint(NSMidX(probe), NSMidY(probe));
  NSView *hit = [content hitTest:[view convertPoint:center toView:content]];
  if (hit == nil) {
    return NO;
  }
  if (hit == view || [hit isDescendantOf:view]) {
    return YES;
  }
  for (NSView *candidate = hit; candidate != nil && candidate != content; candidate = candidate.superview) {
    if ([candidate isKindOfClass:RCTViewComponentView.class] &&
        [((RCTViewComponentView *)candidate).nativeId isEqualToString:LiteLLMTabTransparentHitId]) {
      return YES;
    }
  }
  return NO;
}

static void CollectLiteLLMTabStops(NSView *view, NSMutableArray<NSView *> *result)
{
  if ([view.identifier isEqualToString:LiteLLMTabStopIdentifier] &&
      LiteLLMTabStopIsEligible(view) &&
      LiteLLMTabStopIsReachable(view)) {
    [result addObject:view];
  }
  for (NSView *subview in view.subviews) {
    CollectLiteLLMTabStops(subview, result);
  }
}

// Whether the window has any stop a user could reach at all, covered or not.
// Asked only when the reachable list came back empty: it separates a window
// with nothing to focus (where Tab is not ours to swallow) from a modal whose
// own controls are momentarily all disabled (where it is).
static BOOL WindowHasAnyEligibleTabStop(NSView *view)
{
  if ([view.identifier isEqualToString:LiteLLMTabStopIdentifier] && LiteLLMTabStopIsEligible(view)) {
    return YES;
  }
  for (NSView *subview in view.subviews) {
    if (WindowHasAnyEligibleTabStop(subview)) {
      return YES;
    }
  }
  return NO;
}

static BOOL FocusAdjacentLiteLLMTabStop(NSView *source, BOOL backwards)
{
  NSWindow *window = source.window;
  if (window == nil || window.contentView == nil) {
    return NO;
  }
  NSMutableArray<NSView *> *stops = [NSMutableArray array];
  CollectLiteLLMTabStops(window.contentView, stops);
  [stops sortUsingComparator:^NSComparisonResult(NSView *left, NSView *right) {
    NSRect leftRect = [left convertRect:left.bounds toView:nil];
    NSRect rightRect = [right convertRect:right.bounds toView:nil];
    const CGFloat vertical = NSMaxY(leftRect) - NSMaxY(rightRect);
    if (fabs(vertical) > 1.0) {
      return vertical > 0 ? NSOrderedAscending : NSOrderedDescending;
    }
    const CGFloat horizontal = NSMinX(leftRect) - NSMinX(rightRect);
    if (fabs(horizontal) > 1.0) {
      return horizontal < 0 ? NSOrderedAscending : NSOrderedDescending;
    }
    return NSOrderedSame;
  }];
  if (stops.count == 0) {
    // A dialog whose every control is disabled for the moment it is committing
    // has no reachable stop, and the controls behind its scrim are filtered out
    // as covered.  Answering NO here would hand Tab to AppKit's own key-view
    // loop, which knows nothing about the scrim and would walk focus into the
    // pane the dialog is covering.  There is nowhere for the key to go, so it
    // is consumed and focus stays where it is.  A window with no eligible stop
    // at all is a different case: nothing is being covered, and the key is not
    // ours to swallow.
    return WindowHasAnyEligibleTabStop(window.contentView);
  }
  NSInteger current = [stops indexOfObjectIdenticalTo:source];
  if (current == NSNotFound) {
    current = backwards ? 0 : stops.count - 1;
  }
  for (NSInteger offset = 1; offset <= stops.count; offset += 1) {
    NSInteger next = backwards
        ? (current - offset + stops.count) % stops.count
        : (current + offset) % stops.count;
    if ([window makeFirstResponder:stops[static_cast<NSUInteger>(next)]]) {
      return YES;
    }
  }
  return NO;
}

static BOOL HandleLiteLLMTabKey(NSView *source, NSEvent *event)
{
  if (event.type != NSEventTypeKeyDown || event.keyCode != 48) {
    return NO;
  }
  return FocusAdjacentLiteLLMTabStop(source, (event.modifierFlags & NSEventModifierFlagShift) != 0);
}

static BOOL HandleLiteLLMTabCommand(NSView *source, SEL commandSelector)
{
  if (commandSelector == @selector(insertTab:)) {
    return FocusAdjacentLiteLLMTabStop(source, NO);
  }
  if (commandSelector == @selector(insertBacktab:)) {
    return FocusAdjacentLiteLLMTabStop(source, YES);
  }
  return NO;
}

@interface LiteLLMTabButton : NSButton
@end

@implementation LiteLLMTabButton

- (BOOL)acceptsFirstResponder
{
  return self.enabled && !self.hidden;
}

- (void)keyDown:(NSEvent *)event
{
  if (HandleLiteLLMTabKey(self, event)) return;
  [super keyDown:event];
}

@end

@interface LiteLLMTabPopUpButton : NSPopUpButton
@end

@implementation LiteLLMTabPopUpButton

- (BOOL)acceptsFirstResponder
{
  return self.enabled && !self.hidden;
}

- (void)keyDown:(NSEvent *)event
{
  if (HandleLiteLLMTabKey(self, event)) return;
  [super keyDown:event];
}

@end

@interface LiteLLMTabSegmentedControl : NSSegmentedControl
@end

@implementation LiteLLMTabSegmentedControl

- (BOOL)acceptsFirstResponder
{
  return self.enabled && !self.hidden;
}

- (void)keyDown:(NSEvent *)event
{
  if (HandleLiteLLMTabKey(self, event)) return;
  [super keyDown:event];
}

@end


@interface LiteLLMInstantFocusBorderView : NSView
@property(nonatomic) BOOL borderVisible;
@end

@implementation LiteLLMInstantFocusBorderView

- (instancetype)initWithFrame:(NSRect)frame
{
  if (self = [super initWithFrame:frame]) {
    ConfigureImmediateView(self);
    self.accessibilityElement = NO;
    [CATransaction begin];
    [CATransaction setDisableActions:YES];
    self.layer.cornerRadius = 4.0;
    self.layer.borderColor = NSColor.keyboardFocusIndicatorColor.CGColor;
    self.layer.borderWidth = 0.0;
    [CATransaction commit];
  }
  return self;
}

- (NSView *)hitTest:(__unused NSPoint)point
{
  return nil;
}

- (void)setBorderVisible:(BOOL)borderVisible
{
  if (_borderVisible == borderVisible) return;
  _borderVisible = borderVisible;
  [CATransaction begin];
  [CATransaction setDisableActions:YES];
  self.layer.borderWidth = borderVisible ? 2.0 : 0.0;
  [CATransaction commit];
}

@end

static LiteLLMInstantFocusBorderView *InstallInstantFocusBorder(NSView *field)
{
  LiteLLMInstantFocusBorderView *border =
      [[LiteLLMInstantFocusBorderView alloc] initWithFrame:field.bounds];
  border.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
  [field addSubview:border positioned:NSWindowAbove relativeTo:nil];
  return border;
}

@interface LiteLLMTabTextField : NSTextField
@property(nonatomic) BOOL liteLLMShowsFocusBorder;
@property(nonatomic, strong) LiteLLMInstantFocusBorderView *liteLLMFocusBorderView;
@end

@implementation LiteLLMTabTextField

- (instancetype)initWithFrame:(NSRect)frame
{
  if (self = [super initWithFrame:frame]) {
    _liteLLMFocusBorderView = InstallInstantFocusBorder(self);
  }
  return self;
}

- (BOOL)acceptsFirstResponder
{
  return self.enabled && self.editable;
}

- (BOOL)becomeFirstResponder
{
  const BOOL accepted = [super becomeFirstResponder];
  if (accepted) {
    __weak LiteLLMTabTextField *weakSelf = self;
    dispatch_async(dispatch_get_main_queue(), ^{
      LiteLLMTabTextField *strongSelf = weakSelf;
      if (strongSelf != nil && strongSelf.window.firstResponder == strongSelf.currentEditor) {
        strongSelf.liteLLMShowsFocusBorder = YES;
      }
    });
  }
  return accepted;
}

- (void)setLiteLLMShowsFocusBorder:(BOOL)showsFocusBorder
{
  if (_liteLLMShowsFocusBorder == showsFocusBorder) return;
  _liteLLMShowsFocusBorder = showsFocusBorder;
  _liteLLMFocusBorderView.borderVisible = showsFocusBorder;
}

- (void)resetCursorRects
{
  [super resetCursorRects];
  if (self.enabled && self.editable) {
    [self addCursorRect:self.bounds cursor:[NSCursor IBeamCursor]];
  }
}

@end

@interface LiteLLMTabSearchField : NSSearchField
@end

@implementation LiteLLMTabSearchField

- (BOOL)acceptsFirstResponder
{
  return self.enabled && self.editable;
}

- (void)resetCursorRects
{
  [super resetCursorRects];
  if (self.enabled && self.editable) {
    [self addCursorRect:self.bounds cursor:[NSCursor IBeamCursor]];
  }
}

@end

@interface LiteLLMTabSecureTextField : NSSecureTextField
@property(nonatomic) BOOL liteLLMShowsFocusBorder;
@property(nonatomic, strong) LiteLLMInstantFocusBorderView *liteLLMFocusBorderView;
@end

@implementation LiteLLMTabSecureTextField

- (instancetype)initWithFrame:(NSRect)frame
{
  if (self = [super initWithFrame:frame]) {
    _liteLLMFocusBorderView = InstallInstantFocusBorder(self);
  }
  return self;
}

- (BOOL)acceptsFirstResponder
{
  return self.enabled && self.editable;
}

- (BOOL)becomeFirstResponder
{
  const BOOL accepted = [super becomeFirstResponder];
  if (accepted) {
    __weak LiteLLMTabSecureTextField *weakSelf = self;
    dispatch_async(dispatch_get_main_queue(), ^{
      LiteLLMTabSecureTextField *strongSelf = weakSelf;
      if (strongSelf != nil && strongSelf.window.firstResponder == strongSelf.currentEditor) {
        strongSelf.liteLLMShowsFocusBorder = YES;
      }
    });
  }
  return accepted;
}

- (void)setLiteLLMShowsFocusBorder:(BOOL)showsFocusBorder
{
  if (_liteLLMShowsFocusBorder == showsFocusBorder) return;
  _liteLLMShowsFocusBorder = showsFocusBorder;
  _liteLLMFocusBorderView.borderVisible = showsFocusBorder;
}

- (void)resetCursorRects
{
  [super resetCursorRects];
  if (self.enabled && self.editable) {
    [self addCursorRect:self.bounds cursor:[NSCursor IBeamCursor]];
  }
}

@end

@interface LiteLLMTabTextView : NSTextView
@end

@implementation LiteLLMTabTextView

- (BOOL)acceptsFirstResponder
{
  return self.editable;
}

- (void)keyDown:(NSEvent *)event
{
  if (HandleLiteLLMTabKey(self, event)) return;
  [super keyDown:event];
}

@end

static void LayoutAppKitControlInBounds(NSView *control, NSRect bounds, BOOL fillsHeight)
{
  if (control == nil) {
    return;
  }

  if (fillsHeight) {
    control.frame = bounds;
    return;
  }

  CGFloat preferredHeight = control.intrinsicContentSize.height;
  if (!(preferredHeight > 0)) {
    preferredHeight = control.fittingSize.height;
  }
  if (!(preferredHeight > 0)) {
    preferredHeight = NSHeight(bounds);
  }
  const CGFloat height = MIN(NSHeight(bounds), preferredHeight);
  // A component clipped by an app-owned native frame may receive its top-left
  // origin rather than a centered frame; keeping the bezel high means tall
  // frames with a scrollable child must not move the control out of sight.
  const CGFloat y = bounds.origin.y > 0
      ? NSMaxY(bounds) - height
      : NSMidY(bounds) - height / 2.0;
  control.frame = NSMakeRect(
      NSMinX(bounds),
      y,
      NSWidth(bounds),
      MAX(0, height));
}

@interface LiteLLMAppKitControlHostView : NSView
@property(nonatomic, strong, nullable) NSView *control;
@property(nonatomic) BOOL fillsHeight;
@end

@implementation LiteLLMAppKitControlHostView

- (instancetype)initWithFrame:(NSRect)frame
{
  if (self = [super initWithFrame:frame]) {
    ConfigureImmediateView(self);
  }
  return self;
}

- (void)setControl:(NSView *)control
{
  if (_control == control) {
    return;
  }
  [_control removeFromSuperview];
  _control = control;
  if (_control != nil) {
    ConfigureImmediateView(_control);
    _control.autoresizingMask = NSViewWidthSizable;
    [self addSubview:_control];
  }
  [self setNeedsLayout:YES];
}

- (void)setFillsHeight:(BOOL)fillsHeight
{
  if (_fillsHeight == fillsHeight) {
    return;
  }
  _fillsHeight = fillsHeight;
  [self setNeedsLayout:YES];
}

- (void)layout
{
  [super layout];
  LayoutAppKitControlInBounds(_control, self.bounds, _fillsHeight);
}

@end

// NSTableView's data viewport begins below its header, while NSClipView uses a
// negative Y origin to keep that header visible. Treat that AppKit origin as
// the locked resting position when all rows fit.  A table is nested inside the
// settings ScrollView, so a wheel event must continue to that ancestor when
// the table has no overflow or is already at the relevant edge.
NSScrollView *ParentScrollView(NSView *view);
BOOL TableScrollViewCanScrollVertically(NSScrollView *scrollView, NSEvent *event);
BOOL TableScrollViewCanScrollHorizontally(NSScrollView *scrollView, NSEvent *event);
BOOL TableScrollViewCanConsume(NSScrollView *scrollView, NSEvent *event, BOOL acceptsVerticalScroll, BOOL acceptsHorizontalScroll);
BOOL ForwardWheelToParent(NSView *view, NSEvent *event);
void FloatPersistentScrollerOverContent(NSScrollView *scrollView);
void DiscardStaleScrollerSubviews(NSScrollView *scrollView);
void ReassertPersistentScrollerPlacement(NSScrollView *scrollView);
void WidenTableHeaderOverVisibleWidth(NSScrollView *scrollView);
void SyncTableHeaderScrollOffset(NSScrollView *scrollView);


@interface LiteLLMTableScrollView : NSScrollView
@property(nonatomic) BOOL acceptsVerticalScroll;
@property(nonatomic) BOOL acceptsHorizontalScroll;
@end

@implementation LiteLLMTableScrollView

// AppKit re-tiles on scroller flag/style changes and always reserves the legacy
// gutter for the custom capsule scroller; re-assert both the capsule and its
// floating placement.  AppKit also rebuilds a scroller whenever a flag flips
// back on, which replaces the capsule with its own legacy bar, so this
// re-installs it as well.
- (void)tile
{
  [super tile];
  BOOL reinstalled = NO;
  if (self.hasVerticalScroller && ![self.verticalScroller isKindOfClass:LiteLLMPersistentScroller.class]) {
    self.verticalScroller = [[LiteLLMPersistentScroller alloc] initWithFrame:NSZeroRect];
    reinstalled = YES;
  }
  if (self.hasHorizontalScroller && ![self.horizontalScroller isKindOfClass:LiteLLMPersistentScroller.class]) {
    self.horizontalScroller = [[LiteLLMPersistentScroller alloc] initWithFrame:NSZeroRect];
    reinstalled = YES;
  }
  if (reinstalled) {
    [super tile];
  }
  // AppKit's own tiling can size the capsule back to the zero width its class
  // measures and drop it out of the view tree: every pass re-attaches it.  The
  // re-assert already ends with the stale-sweep and the float, so running them
  // here as well did both twice on every tiling pass.
  ReassertPersistentScrollerPlacement(self);
  // Floating the scroller leaves the header to AppKit's own tiling, which still
  // measures the pre-float width: re-assert the header's width here, the one
  // place every tiling pass reaches, not only from the React layout path.
  WidenTableHeaderOverVisibleWidth(self);
  SyncTableHeaderScrollOffset(self);
}

// Every horizontal scroll of the body ends here, and only a scroll reaches it:
// the header keeps the columns it labels by moving with them, without waiting
// for the next tiling pass (this table's width does not always change with an
// offset — a wide window can scroll a table that already fits its frame).
- (void)reflectScrolledClipView:(NSClipView *)clipView
{
  [super reflectScrolledClipView:clipView];
  if (clipView == self.contentView) SyncTableHeaderScrollOffset(self);
}

- (void)scrollWheel:(NSEvent *)event
{
  if (TableScrollViewCanConsume(self, event, _acceptsVerticalScroll, _acceptsHorizontalScroll)) {
    [super scrollWheel:event];
    return;
  }
  if (ForwardWheelToParent(self, event)) return;
  if (_acceptsVerticalScroll || _acceptsHorizontalScroll) [super scrollWheel:event];
}

@end

// Wheel events in the unused part of an NSScrollView's viewport are delivered
// to its clip view rather than to the document view.  Swallowing the event in
// just the table therefore still permits the empty lower area to rubber-band.
// Keep the same overflow contract on that intermediate responder as well.
@interface LiteLLMTableClipView : NSClipView
@property(nonatomic) BOOL acceptsVerticalScroll;
@property(nonatomic) BOOL acceptsHorizontalScroll;
@end

@implementation LiteLLMTableClipView

// The table header floats above this clip view, so AppKit's document top
// (origin zero) would park the first row behind that header.  Keep the resting
// position one header height higher, the same place AppKit uses before the
// first scroll, so the first row stays readable whenever the list returns to
// the top.
- (NSRect)constrainBoundsRect:(NSRect)proposedBounds
{
  NSRect constrained = [super constrainBoundsRect:proposedBounds];
  NSTableView *tableView = (NSTableView *)self.documentView;
  if (![tableView isKindOfClass:NSTableView.class] || tableView.headerView == nil) {
    return constrained;
  }
  // The parked position (first row just below the floating header) is this
  // clip view's real top.  Only clamp movement *above* that position: clamping
  // every proposed origin inside the header strip also swallowed the table's
  // first wheel notch and every scroller drag that ended inside the strip.
  const CGFloat restingOrigin = -NSHeight(tableView.headerView.frame);
  if (NSMinY(proposedBounds) <= restingOrigin + 0.5) {
    constrained.origin.y = restingOrigin;
  }
  return constrained;
}

- (void)scrollWheel:(NSEvent *)event
{
  NSScrollView *owner = ParentScrollView(self);
  if (owner != nil && [owner isKindOfClass:LiteLLMTableScrollView.class] &&
      TableScrollViewCanConsume(owner, event, ((LiteLLMTableScrollView *)owner).acceptsVerticalScroll, ((LiteLLMTableScrollView *)owner).acceptsHorizontalScroll)) {
    [super scrollWheel:event];
    return;
  }
  if (ForwardWheelToParent(self, event)) return;
  if (_acceptsVerticalScroll || _acceptsHorizontalScroll) [super scrollWheel:event];
}

@end

@interface LiteLLMTableView : NSTableView
@property(nonatomic) BOOL acceptsVerticalScroll;
@property(nonatomic) BOOL acceptsHorizontalScroll;
@property(nonatomic) BOOL applyingKeyboardSelection;
@property(nonatomic, copy) void (^keyboardSelectionDidChange)(NSInteger row);
@end

@implementation LiteLLMTableView

- (void)keyDown:(NSEvent *)event
{
  const NSEventModifierFlags flags = event.modifierFlags & NSEventModifierFlagDeviceIndependentFlagsMask;
  NSString *characters = event.charactersIgnoringModifiers.lowercaseString;
  const BOOL selectAll = [characters isEqualToString:@"a"] &&
      (flags & (NSEventModifierFlagCommand | NSEventModifierFlagControl)) != 0 &&
      (flags & (NSEventModifierFlagOption | NSEventModifierFlagShift)) == 0;
  if (selectAll) {
    [self selectAll:nil];
    return;
  }
  if (event.keyCode == 115 || event.keyCode == 119) { // Home / End
    const NSInteger direction = event.keyCode == 115 ? 1 : -1;
    const NSInteger start = event.keyCode == 115 ? 0 : self.numberOfRows - 1;
    const BOOL extending = (flags & NSEventModifierFlagShift) != 0;
    NSInteger target = start;
    while (target >= 0 && target < self.numberOfRows &&
           ![self.delegate tableView:self shouldSelectRow:target]) {
      target += direction;
    }
    if (target >= 0 && target < self.numberOfRows) {
      NSMutableIndexSet *selection = [NSMutableIndexSet indexSet];
      if (extending && self.selectedRowIndexes.count > 0) {
        const NSInteger anchor = event.keyCode == 115
            ? static_cast<NSInteger>(self.selectedRowIndexes.lastIndex)
            : static_cast<NSInteger>(self.selectedRowIndexes.firstIndex);
        const NSInteger lower = MIN(anchor, target);
        const NSInteger upper = MAX(anchor, target);
        for (NSInteger row = lower; row <= upper; row += 1) {
          if ([self.delegate tableView:self shouldSelectRow:row]) {
            [selection addIndex:static_cast<NSUInteger>(row)];
          }
        }
      } else {
        [selection addIndex:static_cast<NSUInteger>(target)];
      }
      self.applyingKeyboardSelection = YES;
      [self selectRowIndexes:selection byExtendingSelection:NO];
      self.applyingKeyboardSelection = NO;
      [self scrollRowToVisible:target];
      if (self.keyboardSelectionDidChange != nil) self.keyboardSelectionDidChange(target);
    }
    return;
  }
  NSIndexSet *previous = [self.selectedRowIndexes copy];
  self.applyingKeyboardSelection = YES;
  [super keyDown:event];
  self.applyingKeyboardSelection = NO;
  if (![previous isEqualToIndexSet:self.selectedRowIndexes] && self.keyboardSelectionDidChange != nil) {
    NSInteger active = self.selectedRow;
    if ((flags & NSEventModifierFlagShift) != 0 && self.selectedRowIndexes.count > 0) {
      if (event.keyCode == 126) active = static_cast<NSInteger>(self.selectedRowIndexes.firstIndex);
      else if (event.keyCode == 125) active = static_cast<NSInteger>(self.selectedRowIndexes.lastIndex);
    }
    self.keyboardSelectionDidChange(active);
  }
}

- (void)selectAll:(__unused id)sender
{
  NSIndexSet *previous = [self.selectedRowIndexes copy];
  const NSInteger previousActive = self.selectedRow;
  const BOOL wasApplyingKeyboardSelection = self.applyingKeyboardSelection;
  self.applyingKeyboardSelection = YES;
  NSMutableIndexSet *selectableRows = [NSMutableIndexSet indexSet];
  for (NSInteger row = 0; row < self.numberOfRows; row += 1) {
    if ([self.delegate tableView:self shouldSelectRow:row]) {
      [selectableRows addIndex:static_cast<NSUInteger>(row)];
    }
  }
  [self selectRowIndexes:selectableRows byExtendingSelection:NO];
  self.applyingKeyboardSelection = wasApplyingKeyboardSelection;
  if (!wasApplyingKeyboardSelection && ![previous isEqualToIndexSet:self.selectedRowIndexes] && self.keyboardSelectionDidChange != nil) {
    self.keyboardSelectionDidChange(previousActive >= 0 ? previousActive : self.selectedRow);
  }
}

// AppKit resizes a table's document view behind the component's back.
//
// A clip view that grows or shrinks posts `NSViewFrameDidChangeNotification`,
// and `NSTableView` answers it with an autoresize-to-fit that leaves the table a
// reserved scroller-width wider than the view it is drawn through: the settings
// rail's clip view grew 198 -> 200 pt, the table followed to 200, and AppKit's
// own pass took it to 230.  The component's next layout pass computes the
// document width itself and would put that right, but a pass that never comes
// leaves the oversized frame in place -- which is what made the same rail draw a
// rounded capsule when entered from one pane and one cut square against the
// divider when entered from another.
//
// A table with no horizontal scroller has no width past its viewport to be: the
// overflow is not scrollable, so it is only drawn, and the clip view cuts it
// square at its trailing edge -- every row, and with it a source list's
// selection capsule.  The width a table does want is the component's decision
// (`MAX(viewport, laid-out columns)`), so it is re-asserted here, the one path
// every AppKit-initiated resize goes through.
- (void)setFrameSize:(NSSize)newSize
{
  NSScrollView *scrollView = self.enclosingScrollView;
  if (scrollView != nil && !scrollView.hasHorizontalScroller) {
    const CGFloat viewportWidth = NSWidth(scrollView.bounds);
    if (viewportWidth > 0.5 && newSize.width > viewportWidth + 0.5) {
      newSize.width = viewportWidth;
    }
  }
  [super setFrameSize:newSize];
}

- (void)scrollWheel:(NSEvent *)event
{
  NSScrollView *owner = ParentScrollView(self);
  if (owner != nil && [owner isKindOfClass:LiteLLMTableScrollView.class] &&
      TableScrollViewCanConsume(owner, event, ((LiteLLMTableScrollView *)owner).acceptsVerticalScroll, ((LiteLLMTableScrollView *)owner).acceptsHorizontalScroll)) {
    [super scrollWheel:event];
    return;
  }
  if (ForwardWheelToParent(self, event)) return;
  if (_acceptsVerticalScroll || _acceptsHorizontalScroll) [super scrollWheel:event];
}

@end

// AppKit applies its compact/bold group-row typography to the textField of an
// NSTableCellView whenever a row is marked as a group.  The route table still
// needs the group-row marker so the title spans all columns, but the title
// itself should use the same compact regular font as every ordinary cell.  A
// plain NSView keeps the label out of AppKit's automatic group-cell styling
// while preserving the native spanning-row layout.
//
// A group row is also never selectable in AppKit, so the standard row
// highlight never draws for one.  A spanning row the shared view marks as
// clickable (the routes table's public-model rows) therefore paints its own
// selection in `LiteLLMSelectableGroupRowView`; this cell only follows that
// state with its label ink.
@interface LiteLLMTableGroupCellView : NSView
@property(nonatomic, strong) NSTextField *label;
/** YES when this clickable section header owns the pane's current selection. */
@property(nonatomic) BOOL selectedForModel;
/** YES while the owning table draws the selection in its focused appearance. */
@property(nonatomic) BOOL emphasized;
- (void)applyLabelInk;
@end

@implementation LiteLLMTableGroupCellView

- (instancetype)initWithFrame:(NSRect)frame
{
  if (self = [super initWithFrame:frame]) {
    _label = [LiteLLMTruncatingLabel truncatingLabel];
    _label.translatesAutoresizingMaskIntoConstraints = NO;
    _label.font = TableCellFont();
    _label.lineBreakMode = NSLineBreakByTruncatingTail;
    _label.maximumNumberOfLines = 1;
    [self addSubview:_label];
    [NSLayoutConstraint activateConstraints:@[
      [_label.leadingAnchor constraintEqualToAnchor:self.leadingAnchor constant:8],
      [_label.trailingAnchor constraintEqualToAnchor:self.trailingAnchor constant:-8],
      [_label.centerYAnchor constraintEqualToAnchor:self.centerYAnchor],
    ]];
  }
  return self;
}

- (void)viewDidMoveToSuperview
{
  [super viewDidMoveToSuperview];
  // A recycled cell takes the emphasis of whatever row view hosts it now, so
  // its ink never survives from the row it last served.
  if ([self.superview isKindOfClass:[NSTableRowView class]]) {
    self.emphasized = ((NSTableRowView *)self.superview).isEmphasized;
  }
}

- (void)setSelectedForModel:(BOOL)selectedForModel
{
  if (_selectedForModel == selectedForModel) {
    return;
  }
  _selectedForModel = selectedForModel;
  [self applyLabelInk];
  [self setNeedsDisplay:YES];
}

- (void)setEmphasized:(BOOL)emphasized
{
  if (_emphasized == emphasized) {
    return;
  }
  _emphasized = emphasized;
  [self applyLabelInk];
}

- (void)applyLabelInk
{
  // An unfocused table keeps its labels readable on the light gray fill, the
  // same way an ordinary selected row does.
  NSColor *ink = self.selectedForModel && self.emphasized
      ? NSColor.alternateSelectedControlTextColor
      : NSColor.labelColor;
  self.label.attributedStringValue = TableCellTitle(self.label.stringValue, ink);
}

@end

// The selection bar for a clickable section header.  A group row never gets
// AppKit's own selection drawing, and its spanning cell does not cover the
// scroller gutter, so the row view paints the standard fill across the whole
// row — exactly the geometry an ordinary selected row has, in the appearance
// (accent when the table is focused, light gray when it is not) AppKit would
// have used for that row.
@interface LiteLLMSelectableGroupRowView : NSTableRowView
@property(nonatomic) BOOL forceSelected;
@end

@implementation LiteLLMSelectableGroupRowView

- (void)setForceSelected:(BOOL)forceSelected
{
  if (_forceSelected == forceSelected) {
    return;
  }
  _forceSelected = forceSelected;
  [self setNeedsDisplay:YES];
  [self syncCellEmphasis];
}

- (void)setEmphasized:(BOOL)emphasized
{
  if (self.isEmphasized == emphasized) {
    return;
  }
  [super setEmphasized:emphasized];
  [self setNeedsDisplay:YES];
  [self syncCellEmphasis];
}

- (void)syncCellEmphasis
{
  for (NSView *view in self.subviews) {
    if ([view isKindOfClass:[LiteLLMTableGroupCellView class]]) {
      ((LiteLLMTableGroupCellView *)view).emphasized = self.isEmphasized;
    }
  }
}

- (void)drawSelectionInRect:(NSRect)dirtyRect
{
  if (self.forceSelected) {
    // The forced bar is painted in the background pass so it covers the whole
    // row; never let AppKit draw its own copy over a partial rect.
    return;
  }
  [super drawSelectionInRect:dirtyRect];
}

// AppKit only asks for the selection drawing on a row it selected itself, and
// it never selects a group row; the background pass is the one it always runs,
// so the forced bar is painted there — over the row's full bounds, because a
// partial dirty rect (the scroller's strip) would leave a notch beside the
// scroller.
- (void)drawBackgroundInRect:(NSRect)dirtyRect
{
  [super drawBackgroundInRect:dirtyRect];
  if (self.forceSelected && !self.isSelected) {
    NSColor *fill = self.isEmphasized
        ? NSColor.selectedContentBackgroundColor
        : NSColor.unemphasizedSelectedContentBackgroundColor;
    [fill setFill];
    NSRectFill(self.bounds);
  }
}

@end

// A hairline used as the empty source-list group row above the About entry.
@interface LiteLLMTableSeparatorView : NSView
@end

@implementation LiteLLMTableSeparatorView

- (void)drawRect:(NSRect)dirtyRect
{
  [super drawRect:dirtyRect];
  const NSRect line = NSMakeRect(12, NSMidY(self.bounds), MAX(0, NSWidth(self.bounds) - 24), 1);
  [[NSColor separatorColor] setFill];
  NSRectFill(line);
}

@end

// A source-list row with the macOS settings badge: a rounded color square
// holding a white SF Symbol followed by the pane title. ``NSTableCellView``
// gives the row the native emphasized (white text on accent) selection style.
@interface LiteLLMSourceListCellView : NSTableCellView
@property(nonatomic, strong) NSView *badge;
@property(nonatomic, strong) NSImageView *icon;
@property(nonatomic, strong) NSTextField *label;
/** YES when the icon sits on a colored/tile badge, so the tint stays white. */
@property(nonatomic) BOOL badgeTinted;
@end

@implementation LiteLLMSourceListCellView

- (instancetype)initWithFrame:(NSRect)frame
{
  if (self = [super initWithFrame:frame]) {
    _badge = [[NSView alloc] initWithFrame:NSZeroRect];
    _badge.translatesAutoresizingMaskIntoConstraints = NO;
    _badge.wantsLayer = YES;
    _badge.layer.cornerRadius = 4.5;
    _badge.layer.masksToBounds = YES;
    [self addSubview:_badge];

    _icon = [[NSImageView alloc] initWithFrame:NSZeroRect];
    _icon.translatesAutoresizingMaskIntoConstraints = NO;
    _icon.imageScaling = NSImageScaleProportionallyDown;
    _icon.contentTintColor = NSColor.whiteColor;
    [_badge addSubview:_icon];

    _label = [LiteLLMTruncatingLabel truncatingLabel];
    _label.translatesAutoresizingMaskIntoConstraints = NO;
    _label.font = SourceListFont();
    _label.lineBreakMode = NSLineBreakByTruncatingTail;
    _label.maximumNumberOfLines = 1;
    [self addSubview:_label];
    self.textField = _label;

    [NSLayoutConstraint activateConstraints:@[
      [_badge.leadingAnchor constraintEqualToAnchor:self.leadingAnchor constant:8],
      [_badge.centerYAnchor constraintEqualToAnchor:self.centerYAnchor],
      [_badge.widthAnchor constraintEqualToConstant:20],
      [_badge.heightAnchor constraintEqualToConstant:20],
      [_icon.centerXAnchor constraintEqualToAnchor:_badge.centerXAnchor],
      [_icon.centerYAnchor constraintEqualToAnchor:_badge.centerYAnchor],
      [_icon.widthAnchor constraintEqualToConstant:20],
      [_icon.heightAnchor constraintEqualToConstant:20],
      [_label.leadingAnchor constraintEqualToAnchor:_badge.trailingAnchor constant:8],
      [_label.trailingAnchor constraintEqualToAnchor:self.trailingAnchor constant:-8],
      [_label.centerYAnchor constraintEqualToAnchor:self.centerYAnchor],
    ]];
  }
  return self;
}

- (void)setBackgroundStyle:(NSBackgroundStyle)backgroundStyle
{
  [super setBackgroundStyle:backgroundStyle];
  // The badge keeps its color; only the title follows the row selection so a
  // selected source-list row reads white on the accent fill. An unselected
  // pane title carries the sidebar's vibrancy ink, the same tone the shell's
  // app title uses, instead of the opaque black this table paints for a plain
  // catalog label color. A monochrome badge-less icon keeps the secondary tint
  // that matches the Windows glyph brush.
  const BOOL emphasized = backgroundStyle == NSBackgroundStyleEmphasized;
  self.label.textColor = emphasized ? NSColor.alternateSelectedControlTextColor : SourceListTitleColor(self.effectiveAppearance);
  if (!self.badgeTinted) {
    self.icon.contentTintColor = emphasized
        ? NSColor.alternateSelectedControlTextColor
        : NSColor.secondaryLabelColor;
  }
}

@end

// A source-list row without an icon tile: the settings window's subordinate
// rails are text lists one level below the sidebar's pane list, so they keep
// the same source-list type step and the same sidebar ink. That ink resolves
// against the vibrant appearance to a fixed color, so the emphasized state is
// swapped here by hand, exactly like the tile cell above.
@interface LiteLLMSourceListTextCellView : NSTableCellView
@end

@implementation LiteLLMSourceListTextCellView

- (void)setBackgroundStyle:(NSBackgroundStyle)backgroundStyle
{
  [super setBackgroundStyle:backgroundStyle];
  const BOOL emphasized = backgroundStyle == NSBackgroundStyleEmphasized;
  self.textField.textColor = emphasized
      ? NSColor.alternateSelectedControlTextColor
      : SourceListTitleColor(self.effectiveAppearance);
}

@end

// The same rail row, when it carries a second line: the entry's name on the
// first line and its own small print under it, which is how the system's own
// source lists date their entries.  Both lines swap ink together on selection.
@interface LiteLLMSourceListDetailCellView : LiteLLMSourceListTextCellView
@property(nonatomic, strong) NSTextField *detailField;
@end

@implementation LiteLLMSourceListDetailCellView

- (void)setBackgroundStyle:(NSBackgroundStyle)backgroundStyle
{
  [super setBackgroundStyle:backgroundStyle];
  const BOOL emphasized = backgroundStyle == NSBackgroundStyleEmphasized;
  self.detailField.textColor = emphasized
      ? NSColor.alternateSelectedControlTextColor
      : NSColor.secondaryLabelColor;
}

@end

// Keep the table border outside the scroll view.  NSScrollView's bezel is
// tiled together with its clip view and scrollbars, so its trailing edge can
// disappear behind a vertical scroller or become thicker at the header/body
// seam.  A fixed frame layer leaves the scrolling chrome entirely inside one
// continuous border.
@interface LiteLLMTableFrameView : NSView
@property(nonatomic, strong, nullable) NSView *framedContentView;
@property(nonatomic, assign, getter=isFramed) BOOL framed;
@end

@implementation LiteLLMTableFrameView

- (instancetype)initWithFrame:(NSRect)frame
{
  if (self = [super initWithFrame:frame]) {
    self.wantsLayer = YES;
    self.layer.masksToBounds = YES;
    _framed = YES;
    self.layer.borderWidth = 1.0;
  }
  return self;
}

- (BOOL)wantsUpdateLayer
{
  return YES;
}

- (void)updateLayer
{
  self.layer.backgroundColor = NSColor.clearColor.CGColor;
  self.layer.borderColor = NSColor.separatorColor.CGColor;
}

- (void)setFramed:(BOOL)framed
{
  if (_framed == framed) {
    return;
  }
  _framed = framed;
  self.layer.borderWidth = framed ? 1.0 : 0.0;
  [self setNeedsLayout:YES];
}

- (void)setFramedContentView:(NSView *)framedContentView
{
  if (_framedContentView == framedContentView) {
    return;
  }
  [_framedContentView removeFromSuperview];
  _framedContentView = framedContentView;
  if (_framedContentView != nil) {
    _framedContentView.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
    [self addSubview:_framedContentView];
  }
  [self setNeedsLayout:YES];
}

- (void)layout
{
  [super layout];
  const CGFloat inset = self.framed ? 1.0 : 0.0;
  _framedContentView.frame = NSInsetRect(self.bounds, inset, inset);
}

@end

// A scroller the app keeps on screen has to stay visible while its content
// overflows: AppKit's own overlay scroller fades out again as soon as scrolling
// stops, so the app draws its own translucent capsule (`LiteLLMPersistentScroller`
// in AppKitNativeLeaf.swift, visible here through the generated Swift header)
// with the legacy style.  Legacy tiling reserves a gutter for that scroller,
// which took 15 pt off the list, so FloatPersistentScrollerOverContent below
// lets the clip view span the full width and floats the scroller over the
// content's trailing edge instead.  AppKit rebuilds a scroller whenever a
// scroller flag flips back on and leaves a scroller it hid while idle hidden
// until the next scroll event, so every site that keeps a scroller visible
// re-runs this from its layout path.
void FloatPersistentScrollerOverContent(NSScrollView *scrollView)
{
  if (scrollView == nil || scrollView.scrollerStyle != NSScrollerStyleLegacy) return;
  NSClipView *clipView = scrollView.contentView;
  if (clipView == nil) return;
  const NSRect bounds = scrollView.bounds;
  // The capsule's own `scrollerWidth` is zero, so the legacy style AppKit tiles
  // reserves no gutter for it; AppKit may still size its frame to that zero
  // width.  Give it the strip it draws in, at the content's trailing edge — over
  // the rows, exactly where AppKit would have put a gutter bar.
  if (scrollView.hasVerticalScroller && scrollView.verticalScroller != nil) {
    NSRect frame = scrollView.verticalScroller.frame;
    const CGFloat strip = MAX(11, NSWidth(frame));
    frame.origin.x = NSMaxX(bounds) - strip;
    frame.size.width = strip;
    // The knob's travel is the viewport's, not the one AppKit measured when it
    // last tiled: a resize (the provider wizard grows a row, a pane swaps its
    // content) left the capsule at the old viewport height, so its knob sat
    // where the previous layout had put it and the track ended short of the
    // bottom edge.  Re-derive the track from the edges this pass measured and
    // let AppKit recompute the knob inside it — measured from where AppKit
    // started the track, never from the bounds' top.  Outside a table the two
    // agree, but AppKit tiles a table's vertical scroller *below* the header it
    // floats over the rows (the scroll view's `contentInsets`), so one full
    // bounds height from that origin ran the track one header past the bottom
    // edge.  The knob's travel ends at the track's end, so at the end of the
    // content its bottom was drawn outside the frame and clipped by it: the bar
    // looked cut off exactly where the user had scrolled to.
    const CGFloat trackHeight = MAX(0, NSMaxY(bounds) - NSMinY(frame));
    if (trackHeight > 0 && fabs(NSHeight(frame) - trackHeight) > 0.5) {
      frame.size.height = trackHeight;
    }
    scrollView.verticalScroller.frame = frame;
  }
  if (scrollView.hasHorizontalScroller && scrollView.horizontalScroller != nil) {
    NSRect frame = scrollView.horizontalScroller.frame;
    const CGFloat strip = MAX(11, NSHeight(frame));
    frame.origin.y = scrollView.isFlipped ? NSMaxY(bounds) - strip : NSMinY(bounds);
    frame.size.height = strip;
    const CGFloat trackWidth = NSWidth(bounds);
    if (fabs(NSWidth(frame) - trackWidth) > 0.5) {
      frame.size.width = trackWidth;
    }
    scrollView.horizontalScroller.frame = frame;
  }
  const NSRect clipFrame = NSMakeRect(NSMinX(bounds), NSMinY(bounds), NSWidth(bounds), NSHeight(bounds));
  if (!NSEqualRects(clipView.frame, clipFrame)) {
    clipView.frame = clipFrame;
  }
  // The track grew or shrank with the viewport, so the knob's share of it is
  // stale until AppKit re-reads the document: ask it to redraw.  Calling back
  // into `scrollView` here would re-enter this function through `tile`, so the
  // refresh is only a redraw of the scroller itself.
  if (scrollView.hasVerticalScroller && scrollView.verticalScroller != nil) {
    [scrollView.verticalScroller setNeedsDisplay:YES];
  }
  if (scrollView.hasHorizontalScroller && scrollView.horizontalScroller != nil) {
    [scrollView.horizontalScroller setNeedsDisplay:YES];
  }
}

void DiscardStaleScrollerSubviews(NSScrollView *scrollView)
{
  if (scrollView == nil) return;
  // AppKit rebuilds a scroller whenever the scroller flags or the effective
  // style change, and the view it supersedes can stay in the view tree: the
  // leftover draws its own full-length knob beside the live one, which is what
  // put a second bar on the trailing edge of a table.  Only the scrollers this
  // scroll view currently uses belong in its view tree.
  for (NSView *subview in [scrollView.subviews copy]) {
    if (![subview isKindOfClass:NSScroller.class]) continue;
    if (subview == scrollView.verticalScroller || subview == scrollView.horizontalScroller) continue;
    [subview removeFromSuperview];
  }
}

// The capsule has to survive AppKit's own tiling pass.  AppKit sizes a legacy
// scroller from the width its class measures - which is zero for the app's
// capsule, so the gutter the style would reserve for it is zero too - and a
// tiling pass it runs on its own (a scroll, a flag flip) can size the frame
// back to that zero and drop the view out of the tree.  Every tiling pass has
// to put the capsule back on its strip, at the content's trailing edge.
void ReassertPersistentScrollerPlacement(NSScrollView *scrollView)
{
  if (scrollView == nil) return;
  if (scrollView.hasHorizontalScroller &&
      [scrollView.horizontalScroller isKindOfClass:LiteLLMPersistentScroller.class]) {
    if (scrollView.horizontalScroller.superview != scrollView) {
      [scrollView addSubview:scrollView.horizontalScroller];
    }
    scrollView.horizontalScroller.hidden = NO;
    scrollView.horizontalScroller.alphaValue = 1;
  }
  if (scrollView.hasVerticalScroller &&
      [scrollView.verticalScroller isKindOfClass:LiteLLMPersistentScroller.class]) {
    if (scrollView.verticalScroller.superview != scrollView) {
      [scrollView addSubview:scrollView.verticalScroller];
    }
    scrollView.verticalScroller.hidden = NO;
    scrollView.verticalScroller.alphaValue = 1;
  }
  DiscardStaleScrollerSubviews(scrollView);
  FloatPersistentScrollerOverContent(scrollView);
}

// AppKit tiles a table's header to the width it computes for the scroll view,
// and that measurement still counts the legacy gutter the app's persistent
// scroller would need.  The scroller is floated over the content instead (see
// `FloatPersistentScrollerOverContent`), so the strip it no longer takes is
// left uncovered by the header: the strip showed the scroll view's background
// beside the header's trailing edge and, because the header's own chrome ends
// there, a notch in the first row's top under the knob.  AppKit re-tiles on its
// own (a scroller flag, a focus change, a column resize), so the width belongs
// to every tiling pass.
//
// Two widths, and they are not the same number: the clip view AppKit draws the
// header through takes the viewport's width (it is what covers that strip), and
// the header inside it stays as wide as the columns it labels.  A header no
// wider than the viewport has nothing left to draw once its clip is scrolled to
// the right end of a horizontally scrolled table: the bottom tab was the log
// pane, where the trailing columns' names were cut mid-word (`耗时(`) and the
// whole rest of the band was bare while the rows under it kept their cells.
// Sizing the header to the content costs nothing when the table fits, because
// the clip still stops at the viewport.
void WidenTableHeaderOverVisibleWidth(NSScrollView *scrollView)
{
  if (scrollView == nil || ![scrollView.documentView isKindOfClass:NSTableView.class]) return;
  NSTableView *tableView = (NSTableView *)scrollView.documentView;
  NSView *header = tableView.headerView;
  if (header == nil) return;
  const CGFloat viewportWidth = NSWidth(scrollView.bounds);
  // The header's own clip view is the one that stops the header's drawing at
  // the gutter: widen it with the view it clips, or the widened header is drawn
  // clipped again and the strip stays bare.
  NSView *headerClip = header.superview;
  if (headerClip != nil && ![headerClip isKindOfClass:NSScrollView.class] &&
      fabs(NSWidth(headerClip.frame) - viewportWidth) > 0.5) {
    NSRect clipFrame = headerClip.frame;
    clipFrame.size.width = viewportWidth;
    headerClip.frame = clipFrame;
  }
  const CGFloat headerWidth = MAX(viewportWidth, NSWidth(tableView.frame));
  NSRect headerFrame = header.frame;
  if (fabs(NSWidth(headerFrame) - headerWidth) <= 0.5) return;
  headerFrame.size.width = headerWidth;
  header.frame = headerFrame;
}

// A header wider than its clip has to travel with the body.  AppKit moves the
// header's clip on a horizontal scroll of the document view, but it sizes both
// from a tiling pass, and a scroll does not tile: without this the header of a
// table scrolled to its right end kept its columns at the left of the band,
// under cells that had already moved away.
void SyncTableHeaderScrollOffset(NSScrollView *scrollView)
{
  if (scrollView == nil || ![scrollView.documentView isKindOfClass:NSTableView.class]) return;
  NSView *header = ((NSTableView *)scrollView.documentView).headerView;
  NSView *headerClip = header.superview;
  if (headerClip == nil || [headerClip isKindOfClass:NSScrollView.class]) return;
  NSClipView *bodyClip = scrollView.contentView;
  if (bodyClip == nil) return;
  // Only a header with more width than the clip has anywhere to travel: a
  // header that still fills just the viewport is shifted nowhere, and moving
  // its clip would only slide the labels off their columns.
  const CGFloat travel = MAX(0, NSWidth(header.frame) - NSWidth(headerClip.frame));
  const CGFloat target = MIN(MAX(0, NSMinX(bodyClip.bounds)), travel);
  const NSRect clipBounds = headerClip.bounds;
  if (fabs(target - NSMinX(clipBounds)) <= 0.5) return;
  NSRect moved = clipBounds;
  moved.origin.x = target;
  headerClip.bounds = moved;
}

static void InstallPersistentScrollers(NSScrollView *scrollView, BOOL horizontal, BOOL vertical)
{
  BOOL installed = NO;
  if (horizontal && scrollView.hasHorizontalScroller &&
      ![scrollView.horizontalScroller isKindOfClass:LiteLLMPersistentScroller.class]) {
    scrollView.horizontalScroller = [[LiteLLMPersistentScroller alloc] initWithFrame:NSZeroRect];
    installed = YES;
  }
  if (vertical && scrollView.hasVerticalScroller &&
      ![scrollView.verticalScroller isKindOfClass:LiteLLMPersistentScroller.class]) {
    scrollView.verticalScroller = [[LiteLLMPersistentScroller alloc] initWithFrame:NSZeroRect];
    installed = YES;
  }
  if (installed) {
    [scrollView tile];
  }
  // AppKit rebuilds the scroller views it manages and may size the app's capsule
  // back to the zero width its class measures (that zero width is what keeps the
  // legacy gutter from existing), and it may drop the capsule out of the view
  // tree.  Every tiling pass re-attaches it and gives it its strip back.
  ReassertPersistentScrollerPlacement(scrollView);
}

@interface LiteLLMNavigationLinkButton : LiteLLMTabButton
@property(nonatomic) BOOL linkMode;
@property(nonatomic) BOOL plainLinkMode;
@property(nonatomic) BOOL defaultAction;
@end

@implementation LiteLLMNavigationLinkButton {
  NSTrackingArea *_hoverTrackingArea;
  BOOL _hovering;
}

- (void)setLinkMode:(BOOL)linkMode
{
  _linkMode = linkMode;
  if (!linkMode) {
    _hovering = NO;
  }
  [self updateLinkAppearance];
  [self.window invalidateCursorRectsForView:self];
}

- (void)setPlainLinkMode:(BOOL)plainLinkMode
{
  _plainLinkMode = plainLinkMode;
  [self updateLinkAppearance];
}

- (void)setEnabled:(BOOL)enabled
{
  [super setEnabled:enabled];
  if (!enabled) {
    _hovering = NO;
  }
  [self updateLinkAppearance];
}

- (void)setTitle:(NSString *)title
{
  [super setTitle:title];
  [self updateLinkAppearance];
}

- (void)applyDefaultAction
{
  self.keyEquivalent = self.defaultAction ? @"\r" : @"";
  if (!self.defaultAction && self.window.defaultButtonCell == self.cell) {
    [self.window setDefaultButtonCell:nil];
  }
}

- (void)setDefaultAction:(BOOL)defaultAction
{
  _defaultAction = defaultAction;
  [self applyDefaultAction];
}

- (void)viewDidMoveToWindow
{
  [super viewDidMoveToWindow];
  [self applyDefaultAction];
  __weak LiteLLMNavigationLinkButton *weakSelf = self;
  dispatch_async(dispatch_get_main_queue(), ^{
    [weakSelf applyDefaultAction];
  });
}

- (void)updateTrackingAreas
{
  [super updateTrackingAreas];
  if (_hoverTrackingArea != nil) {
    [self removeTrackingArea:_hoverTrackingArea];
  }
  _hoverTrackingArea = [[NSTrackingArea alloc] initWithRect:NSZeroRect
                                                    options:NSTrackingActiveInKeyWindow |
                                                            NSTrackingInVisibleRect |
                                                            NSTrackingMouseEnteredAndExited
                                                      owner:self
                                                   userInfo:nil];
  [self addTrackingArea:_hoverTrackingArea];
}

- (void)resetCursorRects
{
  [super resetCursorRects];
  if (self.linkMode && self.enabled) {
    [self addCursorRect:self.bounds cursor:NSCursor.pointingHandCursor];
  }
}

- (void)mouseEntered:(NSEvent *)event
{
  if (self.linkMode && self.enabled) {
    _hovering = YES;
    [self updateLinkAppearance];
  }
}

- (void)mouseExited:(NSEvent *)event
{
  _hovering = NO;
  [self updateLinkAppearance];
}

- (void)updateLinkAppearance
{
  if (!self.linkMode) {
    return;
  }
  // A plain link is the quieter value under its own name — a file path that
  // owns the row — so it reads in the secondary ink at the row's weight
  // instead of the semibold accent-blue navigation link. Its ink never reacts
  // to hover: the pointer cursor and the underline it always carries are the
  // link's whole feedback. A disabled control drops to the tertiary ink.
  NSColor *color = NSColor.secondaryLabelColor;
  if (self.plainLinkMode) {
    color = self.enabled ? NSColor.secondaryLabelColor : NSColor.tertiaryLabelColor;
  } else if (self.enabled) {
    color = _hovering ? NSColor.controlAccentColor : NSColor.linkColor;
  }
  // A plain link carries the row's own weight; a navigation link is semibold.
  NSFontWeight linkWeight = self.plainLinkMode ? NSFontWeightRegular : NSFontWeightSemibold;
  NSFont *linkFont = self.font ?: [NSFont systemFontOfSize:LiteLLMUIFontSize weight:linkWeight];
  // A link stays underlined whether or not the pointer is over it: the
  // underline is the affordance, not the hover feedback. A navigation link
  // keeps its underline for hover only — its inline bezel already marks it as
  // an action — while the quiet variant carries it at rest.
  const BOOL underlined = self.enabled &&
      self.title.length > 0 &&
      (self.plainLinkMode || _hovering);
  self.attributedTitle = [[NSAttributedString alloc] initWithString:self.title ?: @"" attributes:@{
    NSFontAttributeName: linkFont,
    NSForegroundColorAttributeName: color,
    NSUnderlineStyleAttributeName: underlined ? @(NSUnderlineStyleSingle) : @0,
  }];
  self.contentTintColor = color;
}

@end

// The busy wheel is one drawing for the whole app: `AppKitBusySpinner` in
// AppKitNativeLeaf.swift owns the frames (visible here through the generated
// Swift header, the way `LiteLLMPersistentScroller` is), and the 分组管理 sheet
// turns the same wheel beside 密钥.  A busy button draws it as its own leading
// image, so AppKit centers the icon together with the title exactly like a
// symbol-with-title button - one centered group, no view laid over the bezel.

@interface LiteLLMAppKitButtonComponentView () <RCTLiteLLMAppKitButtonViewProtocol>
@end
@implementation LiteLLMAppKitButtonComponentView {
  NSButton *_button;
  LiteLLMAppKitControlHostView *_host;
  NSTimer *_busyTimer;
  NSInteger _busyStep;
  // The content the button draws from, kept here because the busy state has to
  // re-apply it (an icon-only button swaps its glyph for the spinner).
  std::string _title;
  std::string _symbol;
  BOOL _symbolWithTitle;
  BOOL _symbolTrailing;
  BOOL _busy;
}

+ (ComponentDescriptorProvider)componentDescriptorProvider
{
  return concreteComponentDescriptorProvider<LiteLLMAppKitButtonComponentDescriptor>();
}

+ (void)load
{
  [super load];
}

- (instancetype)initWithFrame:(CGRect)frame
{
  if (self = [super initWithFrame:frame]) {
    static const auto defaultProps = std::make_shared<const LiteLLMAppKitButtonProps>();
    _props = defaultProps;

    _button = [LiteLLMNavigationLinkButton buttonWithTitle:@"" target:self action:@selector(pressed:)];
    _button.identifier = LiteLLMTabStopIdentifier;
    // A caller may hand a link a narrower frame than its title needs (an inline
    // probe finding next to its button); the native control then shows an
    // ellipsis and the player's tooltip carries the whole sentence.
    _button.lineBreakMode = NSLineBreakByTruncatingTail;
    _button.bezelStyle = NSBezelStyleRounded;
    _button.controlSize = NSControlSizeRegular;
    _button.buttonType = NSButtonTypeMomentaryPushIn;
    _host = [[LiteLLMAppKitControlHostView alloc] initWithFrame:NSZeroRect];
    _host.control = _button;
    self.contentView = _host;
  }
  return self;
}

// Draws the button from the cached content. A busy button carries the spinner
// as its leading image, so the icon and the title stay one centered group. An
// icon-only button has no room for a second glyph: there the spinner takes the
// icon's place, centered, and the control keeps its icon size.
- (void)applyButtonContent
{
  NSString *title = StringFromStdString(_title);
  NSImage *symbolImage = ButtonSymbolImage(_symbol);
  if (symbolImage != nil && _symbolTrailing) {
    // A menu indicator is drawn a step smaller than the label it follows,
    // exactly the way AppKit draws a pull-down button's own indicator.
    NSImageSymbolConfiguration *configuration =
        [NSImageSymbolConfiguration configurationWithPointSize:LiteLLMUIFontSize - 3.5 weight:NSFontWeightMedium];
    symbolImage = [symbolImage imageWithSymbolConfiguration:configuration];
    // The button's font is only assigned when its style changes, so a first
    // layout can reach here without one; the line box is the same size either
    // way, and guessing it is better than skipping the correction.
    symbolImage = ButtonTrailingSymbolImage(
        symbolImage, _button.font ?: [NSFont systemFontOfSize:LiteLLMUIFontSize]);
  }
  const BOOL showsTitle = symbolImage == nil || _symbolWithTitle;
  NSImage *image = _busy ? AppKitBusySpinner.frames[(NSUInteger)_busyStep] : symbolImage;
  _button.image = image;
  // A busy button draws the spinner as its leading content; an idle menu
  // button draws its symbol after the title so it reads like a pop-up.
  const BOOL trailingSymbol = _symbolTrailing && !_busy;
  _button.imagePosition = image == nil
      ? NSNoImage
      : (showsTitle ? (trailingSymbol ? NSImageTrailing : NSImageLeading) : NSImageOnly);
  _button.title = showsTitle ? title : @"";
}

// The wheel turns only while its action runs; the frames are drawn once and
// swapped, so the button never re-lays out while it reports progress.
- (void)updateBusyAnimation
{
  [_busyTimer invalidate];
  _busyTimer = nil;
  if (!_busy || self.window == nil) {
    return;
  }
  _busyStep = 0;
  __weak LiteLLMAppKitButtonComponentView *weakSelf = self;
  _busyTimer = [NSTimer timerWithTimeInterval:AppKitBusySpinner.stepInterval repeats:YES block:^(NSTimer *timer) {
    LiteLLMAppKitButtonComponentView *strongSelf = weakSelf;
    if (strongSelf == nil) {
      [timer invalidate];
      return;
    }
    [strongSelf advanceBusySpinner];
  }];
  // Common modes keep the wheel turning while a menu or a scroll is tracking.
  [NSRunLoop.mainRunLoop addTimer:_busyTimer forMode:NSRunLoopCommonModes];
}

- (void)advanceBusySpinner
{
  _busyStep = (_busyStep + 1) % AppKitBusySpinner.stepCount;
  _button.image = AppKitBusySpinner.frames[(NSUInteger)_busyStep];
}

- (void)viewDidMoveToWindow
{
  [super viewDidMoveToWindow];
  [self updateBusyAnimation];
}

- (void)updateProps:(const Props::Shared &)props oldProps:(const Props::Shared &)oldProps
{
  const auto &oldViewProps = *std::static_pointer_cast<const LiteLLMAppKitButtonProps>(_props);
  const auto &newViewProps = *std::static_pointer_cast<const LiteLLMAppKitButtonProps>(props);
  const BOOL titleChanged = oldViewProps.title != newViewProps.title;
  const BOOL symbolChanged = oldViewProps.symbol != newViewProps.symbol;
  const BOOL symbolWithTitleChanged = oldViewProps.symbolWithTitle != newViewProps.symbolWithTitle;
  const BOOL symbolTrailingChanged = oldViewProps.symbolTrailing != newViewProps.symbolTrailing;
  const BOOL linkChanged = oldViewProps.link != newViewProps.link;
  const BOOL plainLinkChanged = oldViewProps.plainLink != newViewProps.plainLink;
  const BOOL compactChanged = oldViewProps.compact != newViewProps.compact;
  const BOOL disabledChanged = oldViewProps.disabled != newViewProps.disabled;
  const BOOL busyChanged = oldViewProps.busy != newViewProps.busy;
  BOOL link = newViewProps.link;
  // A plain link still behaves like a link, but owns no inline bezel and
  // left-aligns its title: that is what a long value such as a file path
  // needs when the caller gives it the whole column width.
  BOOL plainLink = link && newViewProps.plainLink;
  BOOL useCompactControl = newViewProps.compact && !link;
  BOOL defaultAction = !link && newViewProps.primary && !newViewProps.disabled;

  if (titleChanged || symbolChanged || symbolWithTitleChanged || symbolTrailingChanged || busyChanged) {
    NSString *title = StringFromStdString(newViewProps.title);
    _title = newViewProps.title;
    _symbol = newViewProps.symbol;
    _symbolWithTitle = newViewProps.symbolWithTitle;
    _symbolTrailing = newViewProps.symbolTrailing;
    _busy = newViewProps.busy;
    [self applyButtonContent];
    if (newViewProps.accessibilityLabel.empty()) {
      _button.accessibilityLabel = title;
    }
  }
  if (busyChanged) {
    // A busy button keeps its title, width, and enabled appearance; the
    // leading spinner is the whole feedback.
    [self updateBusyAnimation];
  }
  // No button states a hover tip.  What a control has to say it says itself:
  // its own title, or - for a glyph with no words - its accessible name.
  if (oldViewProps.accessibilityLabel != newViewProps.accessibilityLabel) {
    _button.accessibilityLabel = newViewProps.accessibilityLabel.empty() ? StringFromStdString(newViewProps.title) : StringFromStdString(newViewProps.accessibilityLabel);
  }
  if (disabledChanged) {
    _button.enabled = !newViewProps.disabled;
  }
  if (linkChanged ||
      plainLinkChanged ||
      oldViewProps.primary != newViewProps.primary ||
      oldViewProps.destructive != newViewProps.destructive ||
      compactChanged ||
      disabledChanged) {
    _button.bezelStyle = link ? NSBezelStyleInline : NSBezelStyleRounded;
    _button.bezelColor = nil;
    ((LiteLLMNavigationLinkButton *)_button).defaultAction = defaultAction;
    _button.hasDestructiveAction = !link && newViewProps.destructive;
    _button.controlSize = useCompactControl ? NSControlSizeSmall : NSControlSizeRegular;
    // A plain link carries the same weight as the row it belongs to; only a
    // navigation link is drawn semibold.
    NSFontWeight linkWeight = plainLink ? NSFontWeightRegular : NSFontWeightSemibold;
    _button.font = link
        ? [NSFont systemFontOfSize:LiteLLMUIFontSize weight:linkWeight]
        : [NSFont systemFontOfSize:LiteLLMUIFontSize];
    ((LiteLLMNavigationLinkButton *)_button).linkMode = link;
    ((LiteLLMNavigationLinkButton *)_button).plainLinkMode = plainLink;
    _button.bordered = !plainLink;
    _button.alignment = plainLink ? NSTextAlignmentLeft : NSTextAlignmentCenter;
  }
  if (!link && !newViewProps.primary) {
    _button.bezelColor = nil;
    ((LiteLLMNavigationLinkButton *)_button).defaultAction = NO;
    _button.contentTintColor = nil;
  }
  if (!link && linkChanged) {
    _button.contentTintColor = nil;
    [self applyButtonContent];
  }

  if (titleChanged || symbolChanged || symbolWithTitleChanged || symbolTrailingChanged || linkChanged || plainLinkChanged || compactChanged || busyChanged) {
    [_host setNeedsLayout:YES];
  }
  [super updateProps:props oldProps:oldProps];
}

- (void)prepareForRecycle
{
  if (_button.window.defaultButtonCell == _button.cell) {
    [_button.window setDefaultButtonCell:nil];
  }
  [super prepareForRecycle];
  static const auto defaultProps = std::make_shared<const LiteLLMAppKitButtonProps>();
  _props = defaultProps;
  ((LiteLLMNavigationLinkButton *)_button).linkMode = NO;
  ((LiteLLMNavigationLinkButton *)_button).plainLinkMode = NO;
  _button.image = nil;
  _button.imagePosition = NSNoImage;
  _button.title = @"";
  _button.toolTip = nil;
  _button.accessibilityLabel = nil;
  _button.enabled = YES;
  _button.bezelStyle = NSBezelStyleRounded;
  _button.bezelColor = nil;
  // A plain link is borderless and left-aligned, and those two are written only
  // when a style prop changes.  The props reset above already reads "not a
  // link", so an ordinary button handed this view would trip no change and keep
  // the link's frame.
  _button.bordered = YES;
  _button.alignment = NSTextAlignmentCenter;
  _button.buttonType = NSButtonTypeMomentaryPushIn;
  ((LiteLLMNavigationLinkButton *)_button).defaultAction = NO;
  _button.hasDestructiveAction = NO;
  _button.controlSize = NSControlSizeRegular;
  _button.font = [NSFont systemFontOfSize:LiteLLMUIFontSize];
  _button.contentTintColor = nil;
  _title.clear();
  _symbol.clear();
  _symbolWithTitle = NO;
  _symbolTrailing = NO;
  _busy = NO;
  [_busyTimer invalidate];
  _busyTimer = nil;
  _busyStep = 0;
  [_host setNeedsLayout:YES];
}

- (void)dealloc
{
  [_busyTimer invalidate];
}

- (void)pressed:(__unused id)sender
{
  if (_eventEmitter) {
    std::static_pointer_cast<const LiteLLMAppKitButtonEventEmitter>(_eventEmitter)->onPress({});
  }
}

- (NSView *)accessibilityElement
{
  return _button;
}

@end

Class<RCTComponentViewProtocol> LiteLLMAppKitButtonCls(void)
{
  return LiteLLMAppKitButtonComponentView.class;
}

@interface LiteLLMAppKitCheckboxComponentView () <RCTLiteLLMAppKitCheckboxViewProtocol>
@end

@implementation LiteLLMAppKitCheckboxComponentView {
  NSButton *_checkbox;
  LiteLLMAppKitControlHostView *_host;
  BOOL _synchronizing;
  // Whether the drawn control already carries props.  A mount has to paint the
  // props it is given even when they equal the component's defaults: comparing
  // only old and new props leaves a box that is configured on drawn off.
  BOOL _propsApplied;
}

+ (ComponentDescriptorProvider)componentDescriptorProvider
{
  return concreteComponentDescriptorProvider<LiteLLMAppKitCheckboxComponentDescriptor>();
}

+ (void)load
{
  [super load];
}

- (instancetype)initWithFrame:(CGRect)frame
{
  if (self = [super initWithFrame:frame]) {
    static const auto defaultProps = std::make_shared<const LiteLLMAppKitCheckboxProps>();
    _props = defaultProps;
    _checkbox = [[LiteLLMTabButton alloc] initWithFrame:NSZeroRect];
    _checkbox.buttonType = NSButtonTypeSwitch;
    _checkbox.title = @"";
    _checkbox.target = self;
    _checkbox.action = @selector(changed:);
    _checkbox.identifier = LiteLLMTabStopIdentifier;
    _checkbox.controlSize = NSControlSizeRegular;
    _checkbox.font = [NSFont systemFontOfSize:LiteLLMUIFontSize];
    _host = [[LiteLLMAppKitControlHostView alloc] initWithFrame:NSZeroRect];
    _host.control = _checkbox;
    self.contentView = _host;
  }
  return self;
}

- (void)updateProps:(const Props::Shared &)props oldProps:(const Props::Shared &)oldProps
{
  const auto &oldViewProps = *std::static_pointer_cast<const LiteLLMAppKitCheckboxProps>(_props);
  const auto &newViewProps = *std::static_pointer_cast<const LiteLLMAppKitCheckboxProps>(props);
  const BOOL firstPass = !_propsApplied;
  _propsApplied = YES;
  const BOOL labelChanged = firstPass || oldViewProps.label != newViewProps.label;
  const BOOL labelVisibilityChanged = firstPass || oldViewProps.labelVisible != newViewProps.labelVisible;
  const BOOL compactChanged = firstPass || oldViewProps.compact != newViewProps.compact;
  if (labelChanged || labelVisibilityChanged) {
    NSString *label = StringFromStdString(newViewProps.label);
    _checkbox.title = newViewProps.labelVisible ? label : @"";
    _checkbox.accessibilityLabel = label;
  }
  _synchronizing = YES;
  if (firstPass || oldViewProps.value != newViewProps.value) {
    _checkbox.state = newViewProps.value ? NSControlStateValueOn : NSControlStateValueOff;
  }
  if (firstPass || oldViewProps.disabled != newViewProps.disabled) {
    _checkbox.enabled = !newViewProps.disabled;
  }
  if (compactChanged) {
    _checkbox.controlSize = newViewProps.compact ? NSControlSizeSmall : NSControlSizeRegular;
    _checkbox.font = [NSFont systemFontOfSize:LiteLLMUIFontSize];
  }
  _synchronizing = NO;
  // A checked value or enabled state does not alter intrinsic geometry.  Do
  // not request a host layout while AppKit is handling a user click: that
  // needless pass is visible as a control flash on dense provider screens.
  if (labelChanged || labelVisibilityChanged || compactChanged) {
    [_host setNeedsLayout:YES];
  }
  [super updateProps:props oldProps:oldProps];
}

- (void)prepareForRecycle
{
  [super prepareForRecycle];
  static const auto defaultProps = std::make_shared<const LiteLLMAppKitCheckboxProps>();
  _props = defaultProps;
  // The drawn box is part of what a reused view carries, so it is reset with
  // the props: otherwise Fabric hands a recycled view to a switch whose props
  // are the defaults (unchecked), the value guard above sees no change, and
  // the stale check stays painted over a configuration that says otherwise.
  _propsApplied = NO;
  _synchronizing = YES;
  _checkbox.state = NSControlStateValueOff;
  _checkbox.enabled = YES;
  _checkbox.title = @"";
  _checkbox.accessibilityLabel = nil;
  _synchronizing = NO;
}

- (void)changed:(__unused id)sender
{
  if (!_synchronizing && _eventEmitter) {
    const BOOL value = _checkbox.state == NSControlStateValueOn;
    LiteLLMAppKitCheckboxEventEmitter::OnValueChange event{static_cast<bool>(value)};
    std::static_pointer_cast<const LiteLLMAppKitCheckboxEventEmitter>(_eventEmitter)->onValueChange(event);
  }
}

- (NSView *)accessibilityElement
{
  return _checkbox;
}

@end

Class<RCTComponentViewProtocol> LiteLLMAppKitCheckboxCls(void)
{
  return LiteLLMAppKitCheckboxComponentView.class;
}

@interface LiteLLMAppKitPickerComponentView () <RCTLiteLLMAppKitPickerViewProtocol>
@end

@implementation LiteLLMAppKitPickerComponentView {
  NSPopUpButton *_picker;
  LiteLLMAppKitControlHostView *_host;
}

+ (ComponentDescriptorProvider)componentDescriptorProvider
{
  return concreteComponentDescriptorProvider<LiteLLMAppKitPickerComponentDescriptor>();
}

+ (void)load
{
  [super load];
}

- (instancetype)initWithFrame:(CGRect)frame
{
  if (self = [super initWithFrame:frame]) {
    static const auto defaultProps = std::make_shared<const LiteLLMAppKitPickerProps>();
    _props = defaultProps;
    _picker = [[LiteLLMTabPopUpButton alloc] initWithFrame:NSZeroRect pullsDown:NO];
    _picker.identifier = LiteLLMTabStopIdentifier;
    _picker.controlSize = NSControlSizeRegular;
    _picker.font = [NSFont systemFontOfSize:LiteLLMUIFontSize];
    _picker.target = self;
    _picker.action = @selector(changed:);
    _host = [[LiteLLMAppKitControlHostView alloc] initWithFrame:NSZeroRect];
    _host.control = _picker;
    self.contentView = _host;
  }
  return self;
}

- (void)updateProps:(const Props::Shared &)props oldProps:(const Props::Shared &)oldProps
{
  const auto &oldViewProps = *std::static_pointer_cast<const LiteLLMAppKitPickerProps>(_props);
  const auto &newViewProps = *std::static_pointer_cast<const LiteLLMAppKitPickerProps>(props);
  const BOOL labelsChanged = oldViewProps.labels != newViewProps.labels;
  const BOOL selectedChanged = oldViewProps.selectedValue != newViewProps.selectedValue;
  const BOOL compactChanged = oldViewProps.compact != newViewProps.compact;
  const BOOL disabledChanged = oldViewProps.disabledIndices != newViewProps.disabledIndices;
  if (labelsChanged || disabledChanged) {
    // A row the caller marked unavailable stays in the list, greyed: it names a
    // relay whose login has lapsed, and hiding it left the user nothing to
    // click on the way back to signing in.
    [_picker removeAllItems];
    std::set<int> unavailable;
    for (const auto &index : newViewProps.disabledIndices) unavailable.insert(index);
    for (size_t position = 0; position < newViewProps.labels.size(); ++position) {
      [_picker addItemWithTitle:StringFromStdString(newViewProps.labels[position])];
      if (unavailable.count(static_cast<int>(position)) > 0) {
        [[_picker itemAtIndex:static_cast<NSInteger>(position)] setEnabled:NO];
      }
    }
  }
  if (labelsChanged || selectedChanged) {
    // Props are controlled by React; selecting the value must never call the
    // same action handler as a user click.
    _picker.target = nil;
    const NSInteger selectedIndex = SegmentIndex(newViewProps.labels, newViewProps.selectedValue);
    if (selectedIndex >= 0) {
      [_picker selectItemAtIndex:selectedIndex];
    } else {
      [_picker selectItem:nil];
    }
    _picker.target = self;
  }
  if (oldViewProps.disabled != newViewProps.disabled) {
    _picker.enabled = !newViewProps.disabled;
  }
  // A picker is named by the row it belongs to, not by the value it happens to
  // hold: VoiceOver read the selected option alone, so a pane with several
  // pickers announced a column of values with nothing saying which is which.
  if (oldViewProps.accessibilityLabel != newViewProps.accessibilityLabel) {
    const std::string label = newViewProps.accessibilityLabel;
    _picker.accessibilityLabel = label.empty() ? nil : StringFromStdString(label);
  }
  if (oldViewProps.overlayLayer != newViewProps.overlayLayer) {
    self.layer.zPosition = newViewProps.overlayLayer ? 1000 : 0;
  }
  if (compactChanged) {
    _picker.controlSize = newViewProps.compact ? NSControlSizeSmall : NSControlSizeRegular;
    _picker.font = [NSFont systemFontOfSize:LiteLLMUIFontSize];
  }
  if (labelsChanged || compactChanged) {
    [_host setNeedsLayout:YES];
  }
  [super updateProps:props oldProps:oldProps];
}

- (void)changed:(__unused id)sender
{
  const auto &viewProps = *std::static_pointer_cast<const LiteLLMAppKitPickerProps>(_props);
  const NSInteger index = _picker.indexOfSelectedItem;
  if (!_eventEmitter || index < 0 || static_cast<size_t>(index) >= viewProps.labels.size()) {
    return;
  }
  LiteLLMAppKitPickerEventEmitter::OnChange event{static_cast<int>(index), viewProps.labels[static_cast<size_t>(index)]};
  std::static_pointer_cast<const LiteLLMAppKitPickerEventEmitter>(_eventEmitter)->onChange(event);
}

@end

Class<RCTComponentViewProtocol> LiteLLMAppKitPickerCls(void)
{
  return LiteLLMAppKitPickerComponentView.class;
}

@interface LiteLLMAppKitSegmentedControlComponentView () <RCTLiteLLMAppKitSegmentedControlViewProtocol>
@end

@implementation LiteLLMAppKitSegmentedControlComponentView {
  NSSegmentedControl *_control;
  LiteLLMAppKitControlHostView *_host;
}

+ (ComponentDescriptorProvider)componentDescriptorProvider
{
  return concreteComponentDescriptorProvider<LiteLLMAppKitSegmentedControlComponentDescriptor>();
}

+ (void)load
{
  [super load];
}

- (instancetype)initWithFrame:(CGRect)frame
{
  if (self = [super initWithFrame:frame]) {
    static const auto defaultProps = std::make_shared<const LiteLLMAppKitSegmentedControlProps>();
    _props = defaultProps;

    _control = [[LiteLLMTabSegmentedControl alloc] initWithFrame:NSZeroRect];
    _control.identifier = LiteLLMTabStopIdentifier;
    _control.segmentStyle = NSSegmentStyleRounded;
    _control.trackingMode = NSSegmentSwitchTrackingSelectOne;
    _control.controlSize = NSControlSizeRegular;
    _control.font = [NSFont systemFontOfSize:LiteLLMUIFontSize];
    _control.target = self;
    _control.action = @selector(changed:);
    _host = [[LiteLLMAppKitControlHostView alloc] initWithFrame:NSZeroRect];
    _host.control = _control;
    self.contentView = _host;
  }
  return self;
}

- (void)updateProps:(const Props::Shared &)props oldProps:(const Props::Shared &)oldProps
{
  const auto &oldViewProps = *std::static_pointer_cast<const LiteLLMAppKitSegmentedControlProps>(_props);
  const auto &newViewProps = *std::static_pointer_cast<const LiteLLMAppKitSegmentedControlProps>(props);
  const BOOL labelsChanged = oldViewProps.labels != newViewProps.labels;
  const BOOL selectedChanged = oldViewProps.selectedValue != newViewProps.selectedValue;
  const BOOL compactChanged = oldViewProps.compact != newViewProps.compact;
  if (oldViewProps.overlayLayer != newViewProps.overlayLayer) {
    self.layer.zPosition = newViewProps.overlayLayer ? 1000 : 0;
  }
  if (labelsChanged && newViewProps.labels.size() == oldViewProps.labels.size()) {
    // Only a label edit keeps its segments. A new control gets its natural
    // widths from AppKit, which preserves every title and leaves the extra
    // width in the native row instead of spreading it across the window.
    BOOL edited = NO;
    for (size_t index = 0; index < newViewProps.labels.size(); index++) {
      if (oldViewProps.labels[index] != newViewProps.labels[index]) {
        [_control setWidth:0 forSegment:index];
        edited = YES;
      }
    }
    if (edited) [_host setNeedsLayout:YES];
  }

  if (labelsChanged) {
    _control.segmentCount = newViewProps.labels.size();
    for (NSUInteger index = 0; index < newViewProps.labels.size(); index++) {
      [_control setLabel:StringFromStdString(newViewProps.labels[index]) forSegment:index];
    }
  }
  if (labelsChanged || selectedChanged) {
    _control.selectedSegment = SegmentIndex(newViewProps.labels, newViewProps.selectedValue);
  }
  if (oldViewProps.disabled != newViewProps.disabled) {
    _control.enabled = !newViewProps.disabled;
  }
  if (compactChanged) {
    _control.controlSize = newViewProps.compact ? NSControlSizeSmall : NSControlSizeRegular;
    _control.font = [NSFont systemFontOfSize:LiteLLMUIFontSize];
  }

  if (labelsChanged || compactChanged) {
    [_host setNeedsLayout:YES];
  }
  [super updateProps:props oldProps:oldProps];
}

- (void)changed:(__unused id)sender
{
  const auto &viewProps = *std::static_pointer_cast<const LiteLLMAppKitSegmentedControlProps>(_props);
  const NSInteger index = _control.selectedSegment;
  if (!_eventEmitter || index < 0 || static_cast<size_t>(index) >= viewProps.labels.size()) {
    return;
  }
  LiteLLMAppKitSegmentedControlEventEmitter::OnChange event{
    static_cast<int>(index), viewProps.labels[static_cast<size_t>(index)]};
  std::static_pointer_cast<const LiteLLMAppKitSegmentedControlEventEmitter>(_eventEmitter)->onChange(event);
}

@end

Class<RCTComponentViewProtocol> LiteLLMAppKitSegmentedControlCls(void)
{
  return LiteLLMAppKitSegmentedControlComponentView.class;
}

/**
 * Ends a field's editing session when the click that arrives next lands outside
 * it.
 *
 * AppKit keeps the field editor in charge of a text field's text until the
 * responder changes, and a press on the window's own surface changes nothing: a
 * pane's background, a section heading or a card is an `NSView` that refuses
 * first responder, so the click left the caret in the field and the pane never
 * heard a blur.  A typed value therefore stayed local forever, and a closed
 * window or a quit could take it away -- the reported symptom was a number
 * sitting in the field while the pane said nothing had changed.
 *
 * The monitor is installed only while this view is being edited and removed the
 * moment editing ends, so a click inside the field (placing the caret,
 * selecting) is untouched: the hit view there is the field editor, a
 * descendant of `owner`.  The event is always returned unchanged; ending the
 * session is all this does.
 */
static id LiteLLMInstallOutsideClickMonitor(NSView *owner)
{
  __weak NSView *weakOwner = owner;
  return [NSEvent addLocalMonitorForEventsMatchingMask:NSEventMaskLeftMouseDown
                                              handler:^NSEvent *(NSEvent *event) {
    NSView *strongOwner = weakOwner;
    NSWindow *window = strongOwner.window;
    if (strongOwner == nil || window == nil || event.window != window) {
      return event;
    }
    // Only while this view still hosts the editing session: a monitor left over
    // from a recycled or already-ended field must not take the responder from
    // whatever the person is actually using.
    NSResponder *responder = window.firstResponder;
    BOOL editingHere = responder == strongOwner;
    if (!editingHere && [responder isKindOfClass:[NSTextView class]]) {
      NSTextView *editor = (NSTextView *)responder;
      NSView *host = [editor isFieldEditor] ? (NSView *)editor.delegate : editor;
      editingHere = host != nil && (host == strongOwner || [host isDescendantOf:strongOwner]);
    }
    if (!editingHere) {
      return event;
    }
    NSView *content = window.contentView;
    if (content == nil) {
      return event;
    }
    NSView *hit = [content hitTest:[content convertPoint:event.locationInWindow fromView:nil]];
    if (hit != nil && (hit == strongOwner || [hit isDescendantOf:strongOwner])) {
      return event;
    }
    [window makeFirstResponder:nil];
    return event;
  }];
}

@interface LiteLLMAppKitTextFieldHostView : NSView
@property(nonatomic, strong, nullable) NSView *activeControl;
@end

@implementation LiteLLMAppKitTextFieldHostView

- (void)setActiveControl:(NSView *)activeControl
{
  if (_activeControl == activeControl) {
    return;
  }
  [_activeControl removeFromSuperview];
  _activeControl = activeControl;
  if (_activeControl) {
    _activeControl.autoresizingMask = NSViewWidthSizable;
    [self addSubview:_activeControl];
  }
  [self setNeedsLayout:YES];
}

- (void)layout
{
  [super layout];
  // Multiline editors own the full allocated rectangle. AppKit single-line
  // fields keep their intrinsic bezel height and are centered in the shared
  // 30pt row so the text baseline and focus ring stay visually centered.
  LayoutAppKitControlInBounds(
      _activeControl,
      self.bounds,
      [_activeControl isKindOfClass:NSScrollView.class]);
}

@end

// Structured settings place multiline fields inside the outer settings
// ScrollView.  Forward wheel events to that ancestor when the small field
// viewport is already at its top/bottom (or has no overflow), so scrolling
// over a textarea continues moving the settings page instead of stopping.
@interface LiteLLMTextFieldScrollView : NSScrollView
@end

NSScrollView *ParentScrollView(NSView *view)
{
  NSView *candidate = view.superview;
  while (candidate != nil) {
    if ([candidate isKindOfClass:NSScrollView.class]) {
      return (NSScrollView *)candidate;
    }
    candidate = candidate.superview;
  }
  return nil;
}

// Trackpad (precise) scroll gestures are claimed by the window's responsive
// scrolling machinery, which routes one whole gesture to the outermost
// compatible scroll view: the RN pane.  The pane's NSScrollView subclass opts
// into responsive scrolling, so a two-finger gesture over a nested native table
// scrolled the pane and the table's own wheel handling never ran.  A mouse
// wheel takes the classic responder path, which is why only trackpads looked
// dead.  Keep the panes on that classic path so the scroll view under the
// pointer consults its own overflow first, exactly like a wheel event does.
static IMP gLiteLLMOriginalScrollViewTile = NULL;

// AppKit re-tiles a scroll view whenever its scroller flags or its effective
// style change, and that tiling always puts a legacy scroller back into its own
// gutter.  The RN panes (and the Swift leaf scroll views) are not the app's own
// NSScrollView subclass, so their capsule scroller would drift back into a
// gutter after such a pass and the pane content would lose 15 pt.  Re-assert the
// floating placement for any scroll view that carries the app's capsule.
static void LiteLLMScrollViewTile(NSScrollView *scrollView, SEL _cmd)
{
  ((void (*)(id, SEL))gLiteLLMOriginalScrollViewTile)(scrollView, _cmd);
  const BOOL carriesCapsule =
      (scrollView.hasVerticalScroller && [scrollView.verticalScroller isKindOfClass:LiteLLMPersistentScroller.class]) ||
      (scrollView.hasHorizontalScroller && [scrollView.horizontalScroller isKindOfClass:LiteLLMPersistentScroller.class]);
  if (carriesCapsule) {
    ReassertPersistentScrollerPlacement(scrollView);
  }
}

void FloatPersistentScrollersFromEveryTilingPass(void)
{
  static dispatch_once_t onceToken;
  dispatch_once(&onceToken, ^{
    Method method = class_getInstanceMethod(NSScrollView.class, @selector(tile));
    if (method == NULL) return;
    gLiteLLMOriginalScrollViewTile = method_getImplementation(method);
    method_setImplementation(method, (IMP)LiteLLMScrollViewTile);
  });
}

void UseClassicScrollingForPaneScrollViews(void)
{
  static dispatch_once_t onceToken;
  dispatch_once(&onceToken, ^{
    Class paneScrollViewClass = NSClassFromString(@"RCTCustomScrollView");
    if (paneScrollViewClass == Nil) return;
    SEL selector = @selector(isCompatibleWithResponsiveScrolling);
    Method method = class_getClassMethod(paneScrollViewClass, selector);
    if (method == NULL) return;
    method_setImplementation(method, imp_implementationWithBlock(^BOOL(__unused id receiver) {
      return NO;
    }));
  });
}

// A table's document is taller (or wider) than its viewport exactly when it has
// somewhere to go, and the parked position of its clip view sits one header
// height above the document top, so that offset is its real top edge for
// chaining to an ancestor.
BOOL TableScrollViewCanScrollVertically(NSScrollView *scrollView, NSEvent *event)
{
  const NSRect visible = [scrollView.documentView convertRect:scrollView.contentView.bounds fromView:scrollView.contentView];
  const NSRect document = scrollView.documentView.bounds;
  const CGFloat deltaY = event.scrollingDeltaY;
  CGFloat minimumY = NSMinY(document);
  if ([scrollView.documentView isKindOfClass:NSTableView.class]) {
    NSTableView *tableView = (NSTableView *)scrollView.documentView;
    if (tableView.headerView != nil) minimumY = -NSHeight(tableView.headerView.frame);
  }
  const CGFloat maximumY = NSMaxY(document) - NSHeight(visible);
  if (maximumY <= minimumY + 0.5) return NO;
  const CGFloat offsetY = NSMinY(visible);
  const BOOL atTop = offsetY <= minimumY + 0.5;
  const BOOL atBottom = offsetY >= maximumY - 0.5;
  const BOOL movingUp = deltaY > 0;
  return !(movingUp ? atTop : atBottom);
}

BOOL TableScrollViewCanScrollHorizontally(NSScrollView *scrollView, NSEvent *event)
{
  const NSRect visible = [scrollView.documentView convertRect:scrollView.contentView.bounds fromView:scrollView.contentView];
  const NSRect document = scrollView.documentView.bounds;
  const CGFloat deltaX = event.scrollingDeltaX;
  const CGFloat minimumX = NSMinX(document);
  const CGFloat maximumX = NSMaxX(document) - NSWidth(visible);
  if (maximumX <= minimumX + 0.5) return NO;
  const CGFloat offsetX = NSMinX(visible);
  const BOOL atLeft = offsetX <= minimumX + 0.5;
  const BOOL atRight = offsetX >= maximumX - 0.5;
  const BOOL movingLeft = deltaX > 0;
  return !(movingLeft ? atLeft : atRight);
}

// One wheel event belongs to the table only while its dominant axis still has
// somewhere to go.  A two-finger gesture always carries a little sideways drift
// with its vertical motion, and giving such an event to the ancestor pane hands
// the pane the whole gesture (AppKit keeps one scroll view per gesture), so the
// table went dead for the rest of the swipe: the list could not be scrolled
// with a trackpad even though a mouse wheel worked.
BOOL TableScrollViewCanConsume(NSScrollView *scrollView, NSEvent *event, BOOL acceptsVerticalScroll, BOOL acceptsHorizontalScroll)
{
  if (scrollView == nil || scrollView.documentView == nil || scrollView.contentView == nil) {
    return NO;
  }

  const CGFloat deltaY = event.scrollingDeltaY;
  const CGFloat deltaX = event.scrollingDeltaX;
  const BOOL wantsVertical = fabs(deltaY) >= 0.01;
  const BOOL wantsHorizontal = fabs(deltaX) >= 0.01;
  if (!wantsVertical && !wantsHorizontal) return YES;
  const BOOL canScrollVertically =
      wantsVertical && acceptsVerticalScroll && TableScrollViewCanScrollVertically(scrollView, event);
  const BOOL canScrollHorizontally =
      wantsHorizontal && acceptsHorizontalScroll && TableScrollViewCanScrollHorizontally(scrollView, event);
  if (!wantsHorizontal) return canScrollVertically;
  if (!wantsVertical) return canScrollHorizontally;
  return fabs(deltaY) >= fabs(deltaX) ? canScrollVertically : canScrollHorizontally;
}

BOOL ForwardWheelToParent(NSView *view, NSEvent *event)
{
  NSScrollView *parent = ParentScrollView(view);
  if (parent != nil && parent != view) {
    [parent scrollWheel:event];
    return YES;
  }
  return NO;
}

BOOL TextFieldScrollViewCanConsume(NSScrollView *scrollView, NSEvent *event)
{
  const CGFloat deltaY = event.scrollingDeltaY;
  if (fabs(deltaY) < 0.01) {
    return YES;
  }
  NSClipView *clipView = scrollView.contentView;
  NSView *documentView = scrollView.documentView;
  if (clipView == nil || documentView == nil) {
    return NO;
  }
  const CGFloat maxOffset = MAX(0.0, NSHeight(documentView.bounds) - NSHeight(clipView.bounds));
  if (maxOffset <= 0.5) {
    return NO;
  }
  const CGFloat offset = clipView.bounds.origin.y;
  const BOOL atTop = offset <= 0.5;
  const BOOL atBottom = offset >= maxOffset - 0.5;
  const BOOL movingUp = deltaY > 0;
  return !(movingUp ? atTop : atBottom);
}

@implementation LiteLLMTextFieldScrollView

- (void)scrollWheel:(NSEvent *)event
{
  if (TextFieldScrollViewCanConsume(self, event)) {
    [super scrollWheel:event];
    return;
  }
  NSScrollView *parent = ParentScrollView(self);
  if (parent != nil && parent != self) {
    [parent scrollWheel:event];
    return;
  }
  [super scrollWheel:event];
}

@end

@interface LiteLLMAppKitTextFieldComponentView () <NSTextFieldDelegate, NSSearchFieldDelegate, NSTextViewDelegate, RCTLiteLLMAppKitTextFieldViewProtocol>
- (BOOL)activeControlIsEditing;
@end

@implementation LiteLLMAppKitTextFieldComponentView {
  LiteLLMAppKitTextFieldHostView *_host;
  LiteLLMTabTextField *_field;
  LiteLLMTabSearchField *_searchField;
  LiteLLMTabSecureTextField *_secureField;
  NSScrollView *_scrollView;
  NSTextView *_multilineField;
  BOOL _synchronizing;
  // The click that ends editing at a blank spot or a heading, held only while
  // this view holds the field editor; see LiteLLMInstallOutsideClickMonitor.
  id _outsideClickMonitor;
}

+ (ComponentDescriptorProvider)componentDescriptorProvider
{
  return concreteComponentDescriptorProvider<LiteLLMAppKitTextFieldComponentDescriptor>();
}

+ (void)load
{
  [super load];
}

- (instancetype)initWithFrame:(CGRect)frame
{
  if (self = [super initWithFrame:frame]) {
    static const auto defaultProps = std::make_shared<const LiteLLMAppKitTextFieldProps>();
    _props = defaultProps;

    _host = [[LiteLLMAppKitTextFieldHostView alloc] initWithFrame:NSZeroRect];
    _field = [[LiteLLMTabTextField alloc] initWithFrame:NSZeroRect];
    _field.identifier = LiteLLMTabStopIdentifier;
    _field.delegate = self;
    _field.target = self;
    _field.action = @selector(submitted:);
    _field.bezelStyle = NSTextFieldRoundedBezel;
    _field.font = [NSFont systemFontOfSize:LiteLLMUIFontSize];
    ConfigureSingleLineTextField(_field);

    _secureField = [[LiteLLMTabSecureTextField alloc] initWithFrame:NSZeroRect];
    _secureField.identifier = LiteLLMTabStopIdentifier;
    _secureField.delegate = self;
    _secureField.target = self;
    _secureField.action = @selector(submitted:);
    _secureField.bezelStyle = NSTextFieldRoundedBezel;
    _secureField.font = [NSFont systemFontOfSize:LiteLLMUIFontSize];
    ConfigureSingleLineTextField(_secureField);

    _searchField = [[LiteLLMTabSearchField alloc] initWithFrame:NSZeroRect];
    _searchField.identifier = LiteLLMTabStopIdentifier;
    _searchField.delegate = self;
    _searchField.target = self;
    _searchField.action = @selector(submitted:);
    _searchField.font = [NSFont systemFontOfSize:LiteLLMUIFontSize];
    _searchField.sendsSearchStringImmediately = YES;
    _searchField.sendsWholeSearchString = NO;

    _multilineField = [[LiteLLMTabTextView alloc] initWithFrame:NSZeroRect];
    _multilineField.identifier = LiteLLMTabStopIdentifier;
    _multilineField.delegate = self;
    _multilineField.font = [NSFont systemFontOfSize:LiteLLMUIFontSize];
    _multilineField.usesFindPanel = YES;
    _multilineField.richText = NO;
    _multilineField.allowsUndo = YES;
    _multilineField.verticallyResizable = YES;
    _multilineField.horizontallyResizable = YES;
    _multilineField.textContainer.containerSize = NSMakeSize(CGFLOAT_MAX, CGFLOAT_MAX);
    _multilineField.textContainer.widthTracksTextView = YES;
    _multilineField.textContainerInset = NSMakeSize(5, 4);
    _scrollView = [[LiteLLMTextFieldScrollView alloc] initWithFrame:NSZeroRect];
    _scrollView.borderType = NSBezelBorder;
    _scrollView.hasVerticalScroller = YES;
    _scrollView.autohidesScrollers = YES;
    _scrollView.documentView = _multilineField;

    _host.activeControl = _field;
    self.contentView = _host;
  }
  return self;
}

- (void)updateProps:(const Props::Shared &)props oldProps:(const Props::Shared &)oldProps
{
  const auto &oldViewProps = *std::static_pointer_cast<const LiteLLMAppKitTextFieldProps>(_props);
  const auto &newViewProps = *std::static_pointer_cast<const LiteLLMAppKitTextFieldProps>(props);

  const BOOL isMultiline = newViewProps.multiline;
  const BOOL isSearch = !isMultiline && newViewProps.search;
  NSView *activeControl = isMultiline ? _scrollView : (newViewProps.secureTextEntry ? _secureField : (isSearch ? _searchField : _field));
  const BOOL activeControlChanged = _host.activeControl != activeControl;
  if (activeControlChanged) {
    _field.liteLLMShowsFocusBorder = NO;
    _secureField.liteLLMShowsFocusBorder = NO;
    _host.activeControl = activeControl;
  }

  // Fabric also calls updateProps for event-emitter and layout changes.  Do
  // not write an older controlled value back into an active AppKit editor on
  // those updates: doing so redraws the field and disturbs its insertion
  // point while the user is typing.
  const BOOL shouldSynchronizeText = activeControlChanged || oldViewProps.value != newViewProps.value;
  const BOOL shouldUpdatePlaceholder = activeControlChanged || oldViewProps.placeholder != newViewProps.placeholder;
  const BOOL shouldUpdateDisabled = activeControlChanged || oldViewProps.disabled != newViewProps.disabled;
  NSString *value = StringFromStdString(newViewProps.value);
  NSString *placeholder = StringFromStdString(newViewProps.placeholder);
  NSTextField *activeField = isMultiline ? nil : (newViewProps.secureTextEntry ? _secureField : (isSearch ? _searchField : _field));
  NSString *activeValue = isMultiline ? _multilineField.string : activeField.stringValue;
  // Fabric may recycle this component after clearing its AppKit backing
  // control while the controlled React value is unchanged. Restore a blank
  // native control only when it is not currently being edited; an active
  // first responder must keep the user's local text until the next change
  // commit arrives.
  const BOOL recoverEmptyControl = value.length > 0 && activeValue.length == 0 && ![self activeControlIsEditing];
  _synchronizing = YES;
  if (isMultiline) {
    if ((shouldSynchronizeText || recoverEmptyControl) && ![_multilineField.string isEqualToString:value]) {
      _multilineField.string = value;
    }
    if (shouldUpdateDisabled) {
      _multilineField.editable = !newViewProps.disabled;
      _multilineField.selectable = !newViewProps.disabled;
    }
  } else {
    if (activeControlChanged || oldViewProps.borderless != newViewProps.borderless) {
      // The same prop drives any of the three single-line controls here, so the
      // bezel has to follow it on each of them; otherwise a password or search
      // field keeps its native frame inside the borderless wrapper.
      const BOOL borderless = newViewProps.borderless;
      _field.bezeled = !borderless;
      _field.drawsBackground = !borderless;
      _field.liteLLMFocusBorderView.borderVisible = !borderless && _field.liteLLMShowsFocusBorder;
      _secureField.bezeled = !borderless;
      _secureField.drawsBackground = !borderless;
      _secureField.liteLLMFocusBorderView.borderVisible = !borderless && _secureField.liteLLMShowsFocusBorder;
      _searchField.bezeled = !borderless;
      _searchField.drawsBackground = !borderless;
    }
    if ((shouldSynchronizeText || recoverEmptyControl) && ![activeField.stringValue isEqualToString:value]) {
      activeField.stringValue = value;
    }
    if (shouldUpdatePlaceholder) {
      activeField.placeholderString = placeholder;
    }
    if (shouldUpdateDisabled) {
      activeField.enabled = !newViewProps.disabled;
    }
  }
  _synchronizing = NO;

  if (activeControlChanged || shouldUpdatePlaceholder || shouldUpdateDisabled) {
    [_host setNeedsLayout:YES];
  }
  [super updateProps:props oldProps:oldProps];
}

- (void)prepareForRecycle
{
  [super prepareForRecycle];
  [self endOutsideClickMonitor];
  static const auto defaultProps = std::make_shared<const LiteLLMAppKitTextFieldProps>();
  _props = defaultProps;
  _synchronizing = YES;
  _field.stringValue = @"";
  _secureField.stringValue = @"";
  _searchField.stringValue = @"";
  _multilineField.string = @"";
  _synchronizing = NO;
  _field.placeholderString = nil;
  _secureField.placeholderString = nil;
  _searchField.placeholderString = nil;
  _field.enabled = YES;
  _secureField.enabled = YES;
  _searchField.enabled = YES;
  // The props reset above already reads "not borderless", so the next update
  // would not trip the pass that restores the bezel of a recycled borderless
  // field.
  _field.bezeled = YES;
  _field.drawsBackground = YES;
  _secureField.bezeled = YES;
  _secureField.drawsBackground = YES;
  _searchField.bezeled = YES;
  _searchField.drawsBackground = YES;
  _field.liteLLMShowsFocusBorder = NO;
  _secureField.liteLLMShowsFocusBorder = NO;
  _multilineField.editable = YES;
  _multilineField.selectable = YES;
  _host.activeControl = _field;
}

- (BOOL)activeControlIsEditing
{
  NSResponder *firstResponder = self.window.firstResponder;
  if (firstResponder == nil) return NO;
  NSView *activeControl = _host.activeControl == _scrollView ? _multilineField : _host.activeControl;
  if (activeControl == nil) return NO;
  if (firstResponder == activeControl) return YES;
  if ([activeControl isKindOfClass:NSTextField.class] &&
      firstResponder == [(NSTextField *)activeControl currentEditor]) {
    return YES;
  }
  return [firstResponder isKindOfClass:NSView.class] &&
      [(NSView *)firstResponder isDescendantOf:activeControl];
}

- (void)invalidate
{
  [self endOutsideClickMonitor];
  _field.liteLLMShowsFocusBorder = NO;
  _secureField.liteLLMShowsFocusBorder = NO;
  _field.delegate = nil;
  _secureField.delegate = nil;
  _searchField.delegate = nil;
  _multilineField.delegate = nil;
  [super invalidate];
}

- (void)controlTextDidChange:(NSNotification *)notification
{
  if (_synchronizing || (notification.object != _field && notification.object != _secureField && notification.object != _searchField)) {
    return;
  }
  [self emitTextChanged:((NSTextField *)notification.object).stringValue];
}

- (void)beginOutsideClickMonitor
{
  [self endOutsideClickMonitor];
  _outsideClickMonitor = LiteLLMInstallOutsideClickMonitor(self);
}

- (void)endOutsideClickMonitor
{
  if (_outsideClickMonitor == nil) {
    return;
  }
  [NSEvent removeMonitor:_outsideClickMonitor];
  _outsideClickMonitor = nil;
}

- (void)controlTextDidBeginEditing:(__unused NSNotification *)notification
{
  [self beginOutsideClickMonitor];
}

- (void)textDidBeginEditing:(NSNotification *)notification
{
  if (notification.object == _multilineField) {
    [self beginOutsideClickMonitor];
  }
}

- (void)controlTextDidEndEditing:(NSNotification *)notification
{
  [self endOutsideClickMonitor];
  if (notification.object == _field) {
    _field.liteLLMShowsFocusBorder = NO;
    [self emitBlur];
  } else if (notification.object == _secureField) {
    _secureField.liteLLMShowsFocusBorder = NO;
    [self emitBlur];
  } else if (notification.object == _searchField) {
    [self emitBlur];
  }
}

- (void)textDidChange:(NSNotification *)notification
{
  if (!_synchronizing && notification.object == _multilineField) {
    [self emitTextChanged:_multilineField.string];
  }
}

- (void)textDidEndEditing:(NSNotification *)notification
{
  if (notification.object == _multilineField) {
    [self endOutsideClickMonitor];
    [self emitBlur];
  }
}

- (BOOL)control:(__unused NSControl *)control
       textView:(__unused NSTextView *)textView
doCommandBySelector:(SEL)commandSelector
{
  return HandleLiteLLMTabCommand(_host.activeControl, commandSelector);
}

- (BOOL)textView:(NSTextView *)textView doCommandBySelector:(SEL)commandSelector
{
  return HandleLiteLLMTabCommand(textView, commandSelector);
}

- (void)submitted:(__unused id)sender
{
  if (!_eventEmitter) {
    return;
  }
  NSString *text = _host.activeControl == _scrollView ? _multilineField.string :
      (_host.activeControl == _secureField ? _secureField.stringValue :
      (_host.activeControl == _searchField ? _searchField.stringValue : _field.stringValue));
  LiteLLMAppKitTextFieldEventEmitter::OnSubmitEditing event{StdStringFromString(text)};
  std::static_pointer_cast<const LiteLLMAppKitTextFieldEventEmitter>(_eventEmitter)->onSubmitEditing(event);
}

- (void)emitTextChanged:(NSString *)text
{
  if (_eventEmitter) {
    LiteLLMAppKitTextFieldEventEmitter::OnChangeText event{StdStringFromString(text)};
    std::static_pointer_cast<const LiteLLMAppKitTextFieldEventEmitter>(_eventEmitter)->onChangeText(event);
  }
}

- (void)emitBlur
{
  if (_eventEmitter) {
    std::static_pointer_cast<const LiteLLMAppKitTextFieldEventEmitter>(_eventEmitter)->onBlur({});
  }
}

- (NSView *)accessibilityElement
{
  // Every arm this view can show, the search field included: without it a
  // search field answered accessibility with the plain field that is not on
  // screen.
  return _host.activeControl == _scrollView ? _multilineField :
      (_host.activeControl == _secureField ? _secureField :
      (_host.activeControl == _searchField ? _searchField : _field));
}

@end

Class<RCTComponentViewProtocol> LiteLLMAppKitTextFieldCls(void)
{
  return LiteLLMAppKitTextFieldComponentView.class;
}

@interface LiteLLMAppKitSwitchComponentView () <RCTLiteLLMAppKitSwitchViewProtocol>
@end

@implementation LiteLLMAppKitSwitchComponentView {
  NSSwitch *_switch;
  LiteLLMAppKitControlHostView *_host;
  BOOL _synchronizing;
  // Same contract as the checkbox: the first props pass after a mount or a
  // recycle paints the configured value even when it equals the default, so a
  // switch that is configured on never mounts drawn off.
  BOOL _propsApplied;
}

+ (ComponentDescriptorProvider)componentDescriptorProvider
{
  return concreteComponentDescriptorProvider<LiteLLMAppKitSwitchComponentDescriptor>();
}

+ (void)load
{
  [super load];
}

- (instancetype)initWithFrame:(CGRect)frame
{
  if (self = [super initWithFrame:frame]) {
    static const auto defaultProps = std::make_shared<const LiteLLMAppKitSwitchProps>();
    _props = defaultProps;
    // A real NSSwitch, not a checkbox: boolean runtime settings read as the
    // same on/off control the system Settings panes use.
    _switch = [[NSSwitch alloc] initWithFrame:NSZeroRect];
    _switch.identifier = LiteLLMTabStopIdentifier;
    // Every switch in this app labels a 13 pt value in a 26 pt settings row.
    // The system's regular switch now measures 54 x 24 pt, which swallows that
    // row and overflows the 44 pt slot the row reserves for it, so the compact
    // size (44 x 20 pt) is the one that matches the surrounding text.
    _switch.controlSize = NSControlSizeSmall;
    _switch.target = self;
    _switch.action = @selector(changed:);
    _host = [[LiteLLMAppKitControlHostView alloc] initWithFrame:NSZeroRect];
    _host.control = _switch;
    self.contentView = _host;
  }
  return self;
}

- (void)updateProps:(const Props::Shared &)props oldProps:(const Props::Shared &)oldProps
{
  const auto &oldViewProps = *std::static_pointer_cast<const LiteLLMAppKitSwitchProps>(_props);
  const auto &newViewProps = *std::static_pointer_cast<const LiteLLMAppKitSwitchProps>(props);
  const BOOL firstPass = !_propsApplied;
  _propsApplied = YES;
  _synchronizing = YES;
  if (firstPass || oldViewProps.value != newViewProps.value) {
    _switch.state = newViewProps.value ? NSControlStateValueOn : NSControlStateValueOff;
  }
  if (firstPass || oldViewProps.disabled != newViewProps.disabled) {
    _switch.enabled = !newViewProps.disabled;
  }
  _synchronizing = NO;
  [super updateProps:props oldProps:oldProps];
}

- (void)prepareForRecycle
{
  [super prepareForRecycle];
  static const auto defaultProps = std::make_shared<const LiteLLMAppKitSwitchProps>();
  _props = defaultProps;
  // Same recycling contract as the checkbox: a reused switch must not keep
  // another row's on state while React mounts it with the default value.
  _propsApplied = NO;
  _synchronizing = YES;
  _switch.state = NSControlStateValueOff;
  _switch.enabled = YES;
  _synchronizing = NO;
}

- (void)changed:(__unused id)sender
{
  if (!_synchronizing && _eventEmitter) {
    const BOOL value = _switch.state == NSControlStateValueOn;
    LiteLLMAppKitSwitchEventEmitter::OnValueChange event{static_cast<bool>(value)};
    std::static_pointer_cast<const LiteLLMAppKitSwitchEventEmitter>(_eventEmitter)->onValueChange(event);
  }
}

- (NSView *)accessibilityElement
{
  return _switch;
}

@end

Class<RCTComponentViewProtocol> LiteLLMAppKitSwitchCls(void)
{
  return LiteLLMAppKitSwitchComponentView.class;
}

@interface LiteLLMAppKitSelectableRowComponentView () <RCTLiteLLMAppKitSelectableRowViewProtocol>
@end

@implementation LiteLLMAppKitSelectableRowComponentView {
  NSButton *_button;
}

+ (ComponentDescriptorProvider)componentDescriptorProvider
{
  return concreteComponentDescriptorProvider<LiteLLMAppKitSelectableRowComponentDescriptor>();
}

+ (void)load
{
  [super load];
}

- (instancetype)initWithFrame:(CGRect)frame
{
  if (self = [super initWithFrame:frame]) {
    static const auto defaultProps = std::make_shared<const LiteLLMAppKitSelectableRowProps>();
    _props = defaultProps;
    _button = [NSButton buttonWithTitle:@"" target:self action:@selector(pressed:)];
    _button.bezelStyle = NSBezelStyleTexturedRounded;
    _button.buttonType = NSButtonTypePushOnPushOff;
    _button.alignment = NSTextAlignmentLeft;
    _button.lineBreakMode = NSLineBreakByTruncatingTail;
    _button.imagePosition = NSNoImage;
    // A row is a button, and a button states no hover tip: the title it draws
    // is the whole answer, and a truncated one is read by widening the pane.
    _button.toolTip = nil;
    self.contentView = _button;
  }
  return self;
}

- (void)updateProps:(const Props::Shared &)props oldProps:(const Props::Shared &)oldProps
{
  const auto &oldViewProps = *std::static_pointer_cast<const LiteLLMAppKitSelectableRowProps>(_props);
  const auto &newViewProps = *std::static_pointer_cast<const LiteLLMAppKitSelectableRowProps>(props);
  if (oldViewProps.title != newViewProps.title || oldViewProps.detail != newViewProps.detail) {
    NSString *title = StringFromStdString(newViewProps.title);
    _button.attributedTitle = SelectableRowTitle(title, StringFromStdString(newViewProps.detail));
    _button.accessibilityLabel = title;
  }
  if (oldViewProps.selected != newViewProps.selected) {
    _button.state = newViewProps.selected ? NSControlStateValueOn : NSControlStateValueOff;
  }
  if (oldViewProps.disabled != newViewProps.disabled) {
    _button.enabled = !newViewProps.disabled;
  }
  [super updateProps:props oldProps:oldProps];
}

- (void)pressed:(__unused id)sender
{
  if (_eventEmitter) {
    std::static_pointer_cast<const LiteLLMAppKitSelectableRowEventEmitter>(_eventEmitter)->onPress({});
    const auto &viewProps = *std::static_pointer_cast<const LiteLLMAppKitSelectableRowProps>(_props);
    _button.state = viewProps.selected ? NSControlStateValueOn : NSControlStateValueOff;
  }
}

@end

Class<RCTComponentViewProtocol> LiteLLMAppKitSelectableRowCls(void)
{
  return LiteLLMAppKitSelectableRowComponentView.class;
}

@interface LiteLLMAppKitTableComponentView () <NSTableViewDataSource, NSTableViewDelegate, RCTLiteLLMAppKitTableViewProtocol>
- (void)applySourceListChrome:(BOOL)sourceList;
- (void)updateColumnMinimumWidths;
- (BOOL)applyPersistentTableScrollerChrome;
- (void)installPersistentTableScrollers;
- (void)updateScrollerVisibility;
- (void)tableColumnDidResize:(NSNotification *)notification;
- (BOOL)isSpanningRow:(NSInteger)row;
- (BOOL)isSelectableSpanningRow:(NSInteger)row;
- (void)synchronizeSelectionFromProps;
- (void)emitSelectionChangeForActiveRow:(NSInteger)row;
- (void)refreshSelectableSpanningSelection;
@end

@implementation LiteLLMAppKitTableComponentView {
  LiteLLMTableFrameView *_frameView;
  LiteLLMTableScrollView *_scrollView;
  LiteLLMTableClipView *_clipView;
  LiteLLMTableView *_tableView;
  BOOL _synchronizingSelection;
  BOOL _settingColumnWidths;
  std::vector<CGFloat> _automaticColumnAdjustments;
  std::vector<CGFloat> _measuredColumnWidths;
  std::vector<CGFloat> _requestedColumnWidths;
  std::vector<bool> _userResizedColumns;
  BOOL _hasLoadedData;
  BOOL _appliedSourceListChrome;
}

+ (ComponentDescriptorProvider)componentDescriptorProvider
{
  return concreteComponentDescriptorProvider<LiteLLMAppKitTableComponentDescriptor>();
}

- (instancetype)initWithFrame:(CGRect)frame
{
  if (self = [super initWithFrame:frame]) {
    static const auto defaultProps = std::make_shared<const LiteLLMAppKitTableProps>();
    _props = defaultProps;
    UseClassicScrollingForPaneScrollViews();
    FloatPersistentScrollersFromEveryTilingPass();

    _tableView = [[LiteLLMTableView alloc] initWithFrame:NSZeroRect];
    _tableView.delegate = self;
    _tableView.dataSource = self;
    _tableView.target = self;
    _tableView.action = @selector(handleRowClick:);
    _tableView.doubleAction = @selector(handleDoubleClick:);
    _tableView.allowsMultipleSelection = YES;
    _tableView.allowsEmptySelection = YES;
    _tableView.allowsColumnReordering = NO;
    _tableView.columnAutoresizingStyle = NSTableViewNoColumnAutoresizing;
    _tableView.focusRingType = NSFocusRingTypeExterior;
    _tableView.style = NSTableViewStylePlain;
    _tableView.intercellSpacing = NSZeroSize;
    _tableView.rowHeight = 28;
    _tableView.selectionHighlightStyle = NSTableViewSelectionHighlightStyleRegular;
    __weak LiteLLMAppKitTableComponentView *weakSelf = self;
    _tableView.keyboardSelectionDidChange = ^(NSInteger row) {
      [weakSelf emitSelectionChangeForActiveRow:row];
    };
    _tableView.usesAlternatingRowBackgroundColors = NO;
    _tableView.floatsGroupRows = NO;
    // Keep the body as an AppKit list, rather than a boxed spreadsheet.  The
    // optional outer bezel is disabled when a surrounding split view already
    // owns the structural divider.
    _tableView.gridStyleMask = NSTableViewGridNone;
    _hasLoadedData = NO;

    _scrollView = [[LiteLLMTableScrollView alloc] initWithFrame:NSZeroRect];
    _scrollView.scrollerStyle = NSScrollerStyleLegacy;
    _scrollView.autohidesScrollers = YES;
    _scrollView.borderType = NSNoBorder;
    _scrollView.hasHorizontalScroller = NO;
    _scrollView.hasVerticalScroller = NO;
    _scrollView.horizontalScrollElasticity = NSScrollElasticityNone;
    _scrollView.verticalScrollElasticity = NSScrollElasticityNone;
    _scrollView.acceptsVerticalScroll = NO;
    _scrollView.acceptsHorizontalScroll = NO;
    _tableView.acceptsVerticalScroll = NO;
    _tableView.acceptsHorizontalScroll = NO;
    _clipView = [[LiteLLMTableClipView alloc] initWithFrame:NSZeroRect];
    _clipView.acceptsVerticalScroll = NO;
    _clipView.acceptsHorizontalScroll = NO;
    _scrollView.contentView = _clipView;
    _scrollView.documentView = _tableView;
    _frameView = [[LiteLLMTableFrameView alloc] initWithFrame:NSZeroRect];
    _frameView.framedContentView = _scrollView;
    self.contentView = _frameView;
    [[NSNotificationCenter defaultCenter] addObserver:self
                                             selector:@selector(tableColumnDidResize:)
                                                 name:NSTableViewColumnDidResizeNotification
                                               object:_tableView];
  }
  return self;
}

- (void)dealloc
{
  [[NSNotificationCenter defaultCenter] removeObserver:self
                                                  name:NSTableViewColumnDidResizeNotification
                                                object:_tableView];
}

- (void)updateProps:(const Props::Shared &)props oldProps:(const Props::Shared &)oldProps
{
  const auto &oldViewProps = *std::static_pointer_cast<const LiteLLMAppKitTableProps>(_props);
  const auto &newViewProps = *std::static_pointer_cast<const LiteLLMAppKitTableProps>(props);
  const bool columnsChanged = oldViewProps.columnLabels != newViewProps.columnLabels ||
      oldViewProps.columnWidths != newViewProps.columnWidths;
  const bool compactChanged = oldViewProps.compact != newViewProps.compact;
  const bool paddingChanged = oldViewProps.cellHorizontalPadding != newViewProps.cellHorizontalPadding;
  const bool firstColumnPaddingChanged = oldViewProps.firstColumnHorizontalPadding != newViewProps.firstColumnHorizontalPadding;
  const bool overflowBehaviorChanged = oldViewProps.preserveColumnWidths != newViewProps.preserveColumnWidths ||
      oldViewProps.scrollTrailingColumnOverflow != newViewProps.scrollTrailingColumnOverflow;
  const bool sourceListChanged = oldViewProps.sourceList != newViewProps.sourceList;
  // Whether a row has a second line is a fact about the table's height, so a
  // change there has to re-tile the rows exactly like a density change does.
  const bool rowDetailsChanged = oldViewProps.rowDetails.empty() != newViewProps.rowDetails.empty();
  const bool rowsChanged = oldViewProps.rowKeys != newViewProps.rowKeys ||
      oldViewProps.cells != newViewProps.cells ||
      oldViewProps.rowSymbols != newViewProps.rowSymbols ||
      oldViewProps.rowSymbolColors != newViewProps.rowSymbolColors ||
      oldViewProps.rowImageNames != newViewProps.rowImageNames ||
      oldViewProps.disabledRowKeys != newViewProps.disabledRowKeys ||
      oldViewProps.secondaryRowKeys != newViewProps.secondaryRowKeys ||
      oldViewProps.secondaryCellKeys != newViewProps.secondaryCellKeys ||
      oldViewProps.alertRowKeys != newViewProps.alertRowKeys ||
      oldViewProps.spanningRowKeys != newViewProps.spanningRowKeys ||
      oldViewProps.selectableSpanningRowKeys != newViewProps.selectableSpanningRowKeys ||
      oldViewProps.rowDetails != newViewProps.rowDetails ||
      oldViewProps.cellTooltips != newViewProps.cellTooltips;
  const bool selectionChanged = oldViewProps.selectedKey != newViewProps.selectedKey ||
      oldViewProps.selectedKeys != newViewProps.selectedKeys;
  const bool dataChanged = columnsChanged || compactChanged || paddingChanged || firstColumnPaddingChanged ||
      overflowBehaviorChanged || sourceListChanged || rowsChanged;
  const BOOL initialDataLoad = !_hasLoadedData;
  const BOOL wasFollowingBottom = newViewProps.followBottom && dataChanged
      ? (initialDataLoad || TableIsFollowingBottom(_scrollView, _tableView))
      : NO;

  _tableView.usesAlternatingRowBackgroundColors = newViewProps.alternatingRows;
  _frameView.framed = !newViewProps.borderless;
  if (sourceListChanged || !_appliedSourceListChrome) {
    // A view Fabric creates for this table never sees a source-list change, so
    // the chrome has to be applied once even when the flag does not move: the
    // strip AppKit still reserves for the persistent scroller stays unpainted
    // only because this pass turns the scroll view's own background off, and
    // without it that paint lands on the row under the knob as a white block
    // beside the table's trailing edge.
    [self applySourceListChrome:newViewProps.sourceList];
  }
  if (compactChanged || sourceListChanged || rowDetailsChanged) {
    // Sidebar rows use the native source-list rhythm; a compact source list is
    // the pane's own rail one level down, so it takes one density step below the
    // sidebar's 30 pt without losing the badge tile's optical centering.
    // A source list whose rows carry their own second line needs the height of
    // two text lines; every other list keeps its rhythm exactly as before.
    const bool twoLine = newViewProps.sourceList && !newViewProps.rowDetails.empty();
    _tableView.rowHeight = newViewProps.sourceList
        ? (twoLine ? 40 : (newViewProps.compact ? 26 : 30))
        : (newViewProps.compact ? 22 : 28);
    _tableView.intercellSpacing = newViewProps.sourceList ? NSMakeSize(0, 2) : NSZeroSize;
    if (_tableView.headerView != nil) {
      NSRect headerFrame = _tableView.headerView.frame;
      headerFrame.size.height = newViewProps.compact ? 24 : 28;
      _tableView.headerView.frame = headerFrame;
      [_scrollView tile];
    }
  }

  [super updateProps:props oldProps:oldProps];
  _synchronizingSelection = YES;

  if (columnsChanged) {
    _settingColumnWidths = YES;
    while (_tableView.tableColumns.count > 0) {
      [_tableView removeTableColumn:_tableView.tableColumns.lastObject];
    }
    _automaticColumnAdjustments.clear();
    _measuredColumnWidths.clear();
    _requestedColumnWidths.clear();
    _userResizedColumns.clear();
    for (NSUInteger index = 0; index < newViewProps.columnLabels.size(); index++) {
      NSString *identifierValue = [NSString stringWithFormat:@"column-%lu", (unsigned long)index];
      NSTableColumn *column = [[NSTableColumn alloc] initWithIdentifier:identifierValue];
      NSString *columnTitle = StringFromStdString(newViewProps.columnLabels[index]);
      column.title = columnTitle;
      column.headerCell.attributedStringValue = TableHeaderTitle(columnTitle);
      column.headerCell.bordered = NO;
      column.headerCell.bezeled = NO;
      const CGFloat width = index < newViewProps.columnWidths.size() && newViewProps.columnWidths[index] > 0
          ? static_cast<CGFloat>(newViewProps.columnWidths[index])
          : 160;
      column.minWidth = 1;
      column.maxWidth = CGFLOAT_MAX;
      column.width = width;
      [_tableView addTableColumn:column];
      _automaticColumnAdjustments.push_back(0);
      _requestedColumnWidths.push_back(width);
      _userResizedColumns.push_back(false);
    }
    _settingColumnWidths = NO;
  }

  if (dataChanged) {
    [_tableView reloadData];
    _hasLoadedData = YES;
    if (newViewProps.preserveColumnWidths) {
      _measuredColumnWidths.clear();
      _settingColumnWidths = YES;
      for (NSTableColumn *column in _tableView.tableColumns) column.minWidth = 1;
      _settingColumnWidths = NO;
      // Preserving a requested width is about the columns that have one; the
      // trailing column still asks to be widened to the content the table now
      // holds.  Skipping the measurement here left every table that sets both
      // flags with a trailing column that never grew.
      if (newViewProps.scrollTrailingColumnOverflow) {
        [self updateColumnMinimumWidths];
      }
    } else if (newViewProps.scrollTrailingColumnOverflow) {
      [self updateColumnMinimumWidths];
    } else {
      _measuredColumnWidths.clear();
      _settingColumnWidths = YES;
      for (NSTableColumn *column in _tableView.tableColumns) column.minWidth = 1;
      _settingColumnWidths = NO;
    }
  }

  [self updateScrollerVisibility];
  if (newViewProps.scrollToRow >= 0) {
    const NSInteger target = MIN(
        static_cast<NSInteger>(newViewProps.scrollToRow),
        _tableView.numberOfRows - 1);
    if (target >= 0) {
      dispatch_async(dispatch_get_main_queue(), ^{
        if (self->_tableView.numberOfRows > 0) {
          const NSInteger first = MIN(target, self->_tableView.numberOfRows - 1);
          [self->_tableView scrollRowToVisible:first];
          [self->_tableView scrollPoint:NSMakePoint(0, [self->_tableView rectOfRow:first].origin.y)];
        }
      });
    }
  }
  if (newViewProps.followBottom && dataChanged && wasFollowingBottom) {
    dispatch_async(dispatch_get_main_queue(), ^{
      if (self->_tableView.numberOfRows > 0) {
        [self->_tableView scrollRowToVisible:self->_tableView.numberOfRows - 1];
      }
    });
  }

  [self synchronizeSelectionFromProps];
  const NSInteger selectedIndex = SegmentIndex(newViewProps.rowKeys, newViewProps.selectedKey);
  if (selectionChanged && selectedIndex >= 0 && _scrollView.hasVerticalScroller) {
    // Only reveal the active row when it is out of sight. Scrolling a row
    // already visible parks it under the floating header and hides rows above.
    const NSRect visibleRect = _scrollView.documentVisibleRect;
    const NSRect selectedRect = [_tableView rectOfRow:selectedIndex];
    if (!NSIsEmptyRect(visibleRect) && !NSContainsRect(visibleRect, selectedRect)) {
      [_tableView scrollRowToVisible:selectedIndex];
    }
  }
  if (selectionChanged || dataChanged) {
    [self refreshSelectableSpanningSelection];
  }
  _synchronizingSelection = NO;
}

- (void)synchronizeSelectionFromProps
{
  const auto &viewProps = *std::static_pointer_cast<const LiteLLMAppKitTableProps>(_props);
  NSMutableIndexSet *indexes = [NSMutableIndexSet indexSet];
  for (const std::string &key : viewProps.selectedKeys) {
    const NSInteger row = SegmentIndex(viewProps.rowKeys, key);
    if (row >= 0 && ![self isDisabledRow:row] && ![self isSpanningRow:row]) {
      [indexes addIndex:static_cast<NSUInteger>(row)];
    }
  }
  if (indexes.count == 0) {
    if (_tableView.selectedRowIndexes.count > 0) [_tableView deselectAll:nil];
  } else if (![_tableView.selectedRowIndexes isEqualToIndexSet:indexes]) {
    [_tableView selectRowIndexes:indexes byExtendingSelection:NO];
  }
}

- (void)emitSelectionChangeForActiveRow:(NSInteger)row
{
  if (!_eventEmitter) return;
  const auto &viewProps = *std::static_pointer_cast<const LiteLLMAppKitTableProps>(_props);
  std::vector<std::string> keys;
  const NSIndexSet *selectedRows = _tableView.selectedRowIndexes;
  for (NSUInteger index = selectedRows.firstIndex; index != NSNotFound; index = [selectedRows indexGreaterThanIndex:index]) {
    if (index >= viewProps.rowKeys.size()) continue;
    const NSInteger selected = static_cast<NSInteger>(index);
    if (![self isDisabledRow:selected] && ![self isSpanningRow:selected]) {
      keys.push_back(viewProps.rowKeys[index]);
    }
  }
  if ((row < 0 || static_cast<size_t>(row) >= viewProps.rowKeys.size() ||
       ![selectedRows containsIndex:static_cast<NSUInteger>(row)] ||
       [self isDisabledRow:row] || [self isSpanningRow:row]) && selectedRows.count > 0) {
    row = static_cast<NSInteger>(selectedRows.lastIndex);
  }
  const bool hasActiveRow = row >= 0 && static_cast<size_t>(row) < viewProps.rowKeys.size() &&
      [selectedRows containsIndex:static_cast<NSUInteger>(row)] &&
      ![self isDisabledRow:row] && ![self isSpanningRow:row];
  const std::string activeKey = hasActiveRow ? viewProps.rowKeys[static_cast<size_t>(row)] : std::string{};
  const int activeIndex = hasActiveRow ? static_cast<int>(row) : -1;
  LiteLLMAppKitTableEventEmitter::OnSelectedKeysChange multiEvent{keys, activeKey, activeIndex};
  std::static_pointer_cast<const LiteLLMAppKitTableEventEmitter>(_eventEmitter)->onSelectedKeysChange(multiEvent);
}

- (void)refreshSelectableSpanningSelection
{
  const auto &viewProps = *std::static_pointer_cast<const LiteLLMAppKitTableProps>(_props);
  [_tableView enumerateAvailableRowViewsUsingBlock:^(NSTableRowView *rowView, NSInteger row) {
    if (![self isSelectableSpanningRow:row]) {
      return;
    }
    const BOOL selected = !viewProps.selectedKey.empty() &&
        viewProps.rowKeys[static_cast<size_t>(row)] == viewProps.selectedKey;
    if ([rowView isKindOfClass:[LiteLLMSelectableGroupRowView class]]) {
      ((LiteLLMSelectableGroupRowView *)rowView).forceSelected = selected;
    }
    NSView *cell = [self->_tableView viewAtColumn:0 row:row makeIfNecessary:NO];
    if ([cell isKindOfClass:[LiteLLMTableGroupCellView class]]) {
      ((LiteLLMTableGroupCellView *)cell).selectedForModel = selected;
    }
  }];
}

- (NSTableRowView *)tableView:(NSTableView *)tableView rowViewForRow:(NSInteger)row
{
  if (![self isSelectableSpanningRow:row]) {
    return nil;
  }
  NSUserInterfaceItemIdentifier identifier = @"LiteLLMSelectableGroupRow";
  LiteLLMSelectableGroupRowView *rowView = (LiteLLMSelectableGroupRowView *)[tableView makeViewWithIdentifier:identifier owner:self];
  if (rowView == nil) {
    rowView = [[LiteLLMSelectableGroupRowView alloc] initWithFrame:NSZeroRect];
    rowView.identifier = identifier;
  }
  const auto &viewProps = *std::static_pointer_cast<const LiteLLMAppKitTableProps>(_props);
  rowView.forceSelected = !viewProps.selectedKey.empty() &&
      row < static_cast<NSInteger>(viewProps.rowKeys.size()) &&
      viewProps.rowKeys[static_cast<size_t>(row)] == viewProps.selectedKey;
  return rowView;
}

- (void)layout
{
  [super layout];
  [self updateScrollerVisibility];
}

- (void)prepareForRecycle
{
  [super prepareForRecycle];
  static const auto defaultProps = std::make_shared<const LiteLLMAppKitTableProps>();
  _synchronizingSelection = YES;
  _props = defaultProps;
  [_tableView deselectAll:nil];
  while (_tableView.tableColumns.count > 0) {
    [_tableView removeTableColumn:_tableView.tableColumns.lastObject];
  }
  [_tableView reloadData];
  _tableView.usesAlternatingRowBackgroundColors = NO;
  _synchronizingSelection = NO;
  _settingColumnWidths = NO;
  _automaticColumnAdjustments.clear();
  _measuredColumnWidths.clear();
  _requestedColumnWidths.clear();
  _userResizedColumns.clear();
  _hasLoadedData = NO;
  // Fabric recycles native views by component type, so a sidebar source list
  // can be handed to an ordinary data table. Reset the chrome that the props
  // reset above no longer describes, otherwise the next table inherits the
  // previous table's style.
  [self applySourceListChrome:NO];
  _tableView.intercellSpacing = NSZeroSize;
  // The density pass in ``updateProps`` only runs when a density prop changes,
  // and the reset props are already the default density: without this a
  // recycled compact or source-list table keeps its row and header height in
  // the plain table that gets it next.
  _tableView.rowHeight = 28;
  if (_tableView.headerView != nil) {
    NSRect headerFrame = _tableView.headerView.frame;
    headerFrame.size.height = 28;
    _tableView.headerView.frame = headerFrame;
  }
  _scrollView.hasHorizontalScroller = NO;
  _scrollView.hasVerticalScroller = NO;
  _scrollView.acceptsHorizontalScroll = NO;
  _scrollView.acceptsVerticalScroll = NO;
  _clipView.acceptsHorizontalScroll = NO;
  _clipView.acceptsVerticalScroll = NO;
  _tableView.acceptsHorizontalScroll = NO;
  _tableView.acceptsVerticalScroll = NO;
}

- (void)applySourceListChrome:(BOOL)sourceList
{
  _appliedSourceListChrome = YES;
  _tableView.style = sourceList ? NSTableViewStyleSourceList : NSTableViewStylePlain;
  _tableView.selectionHighlightStyle = sourceList
      ? NSTableViewSelectionHighlightStyleSourceList
      : NSTableViewSelectionHighlightStyleRegular;
  _tableView.floatsGroupRows = sourceList;
  // The settings sidebar splits the source list into a pane table and a
  // separate About table; the coordinated selection lives in the JS
  // selectedKey props, so an empty per-table selection must be representable.
  _tableView.allowsEmptySelection = YES;
  _tableView.backgroundColor = sourceList ? NSColor.clearColor : NSColor.controlBackgroundColor;
  // The scroller floats over the clip view, so the scroll view must not paint
  // its own background in the strip it still reserves for it: that paint landed
  // on top of the content and covered the row under the knob with a white block
  // (most visible over a selected row).  The table draws the row background
  // itself; the source list stays transparent for the window material.
  _scrollView.drawsBackground = NO;
  // Source-list rows stay transparent: the settings window itself carries one
  // sidebar material behind every pane, so a per-table backdrop would double
  // the vibrancy and leave the surrounding sidebar a different shade.
  if (sourceList) {
    if (_tableView.headerView != nil) {
      _tableView.headerView = nil;
      [_scrollView tile];
    }
  } else if (_tableView.headerView == nil) {
    _tableView.headerView = [[NSTableHeaderView alloc] initWithFrame:NSZeroRect];
    [_scrollView tile];
  }
}

- (void)updateColumnMinimumWidths
{
  const auto &viewProps = *std::static_pointer_cast<const LiteLLMAppKitTableProps>(_props);
  const NSUInteger columnCount = _tableView.tableColumns.count;
  if (!viewProps.scrollTrailingColumnOverflow || columnCount == 0 || viewProps.columnLabels.size() != columnCount ||
      _requestedColumnWidths.size() != columnCount) return;

  const CGFloat horizontalPadding = MAX(
      LiteLLMTableMinimumHorizontalPadding,
      static_cast<CGFloat>(viewProps.cellHorizontalPadding));
  const CGFloat firstColumnHorizontalPadding = MAX(
      LiteLLMTableMinimumHorizontalPadding,
      static_cast<CGFloat>(viewProps.firstColumnHorizontalPadding));
  std::vector<CGFloat> minimumWidths(columnCount, 1);
  for (NSUInteger index = 0; index < columnCount; index++) {
    minimumWidths[index] = ceil(_tableView.tableColumns[index].headerCell.cellSize.width);
  }

  CGFloat spanningWidth = 0;
  const size_t rowCount = viewProps.rowKeys.size();
  const size_t firstMeasuredRow = rowCount > LiteLLMTableMeasuredRowLimit
      ? rowCount - LiteLLMTableMeasuredRowLimit
      : 0;
  for (size_t row = firstMeasuredRow; row < rowCount; row++) {
    const BOOL spanning = [self isSpanningRow:static_cast<NSInteger>(row)];
    for (NSUInteger column = 0; column < columnCount; column++) {
      if (spanning && column > 0) break;
      const size_t cellIndex = row * columnCount + column;
      NSString *value = cellIndex < viewProps.cells.size() ? StringFromStdString(viewProps.cells[cellIndex]) : @"";
      const CGFloat columnPadding = column == 0 ? firstColumnHorizontalPadding : horizontalPadding;
      const CGFloat textWidth = ceil([value sizeWithAttributes:@{NSFontAttributeName: TableCellFont()}].width) +
          columnPadding * 2;
      if (spanning) spanningWidth = MAX(spanningWidth, textWidth);
      else minimumWidths[column] = MAX(minimumWidths[column], textWidth);
    }
  }

  CGFloat minimumContentWidth = 0;
  for (CGFloat width : minimumWidths) minimumContentWidth += width;
  if (spanningWidth > minimumContentWidth) {
    minimumWidths.back() += spanningWidth - minimumContentWidth;
  }
  _measuredColumnWidths = minimumWidths;

  _settingColumnWidths = YES;
  for (NSUInteger index = 0; index < columnCount; index++) {
    _tableView.tableColumns[index].minWidth = MAX(
        1,
        MIN(_requestedColumnWidths[index], minimumWidths[index]));
  }
  _settingColumnWidths = NO;
}

// A scroller the table actually needs has to stay on screen.  AppKit's overlay
// scrollers fade out again as soon as scrolling stops, so a table that clips a
// trailing column or holds rows past its viewport would hide the only
// affordance for them until the user scrolls.  Keep that scroller on screen
// with auto-hide off, but keep the overlay style: it floats translucent over
// the list and reserves no gutter, so the columns keep the pane's full width
// (the legacy bar took 16 pt and squeezed the trailing column into an
// ellipsis).  A table that fits keeps the platform chrome.  Returns YES when
// the chrome changed: the chrome decides how much viewport the table keeps, so
// the overflow decision must be measured again.
- (BOOL)applyPersistentTableScrollerChrome
{
  const BOOL usesScrollers = _scrollView.hasHorizontalScroller || _scrollView.hasVerticalScroller;
  // The app's own capsule scroller draws the platform overlay look with the
  // legacy style (a custom NSScroller subclass cannot be tiled as an overlay
  // scroller), and its own `scrollerWidth` is zero, so the legacy style reserves
  // no gutter for it: FloatPersistentScrollerOverContent places the capsule over
  // the content's trailing edge.
  const NSScrollerStyle scrollerStyle = usesScrollers ? NSScrollerStyleLegacy : NSScrollerStyleOverlay;
  const BOOL autohidesScrollers = !usesScrollers;
  const BOOL chromeChanged =
      _scrollView.scrollerStyle != scrollerStyle || _scrollView.autohidesScrollers != autohidesScrollers;
  if (chromeChanged) {
    _scrollView.scrollerStyle = scrollerStyle;
    _scrollView.autohidesScrollers = autohidesScrollers;
    [_scrollView tile];
  }
  return chromeChanged;
}

// Keep the scroller the table needs on screen: an overlay scroller floats over
// the rows, and AppKit leaves a scroller it hid while idle hidden until the next
// scroll event.  AppKit rebuilds a scroller whenever the matching flag flips
// back on, so this runs from the layout path on every pass.
- (void)installPersistentTableScrollers
{
  InstallPersistentScrollers(
      _scrollView,
      _scrollView.hasHorizontalScroller,
      _scrollView.hasVerticalScroller);
}

- (void)updateScrollerVisibility
{
  const auto &viewProps = *std::static_pointer_cast<const LiteLLMAppKitTableProps>(_props);
  const CGFloat trailingContentInset = viewProps.scrollTrailingColumnOverflow ? 10 : 0;
  const NSInteger rowCount = _tableView.numberOfRows;
  const CGFloat rowsHeight = rowCount > 0
      ? NSMaxY([_tableView rectOfRow:rowCount - 1])
      : 0;
  const CGFloat headerHeight = _tableView.headerView == nil ? 0 : NSHeight(_tableView.headerView.frame);
  const NSUInteger columnCount = _tableView.tableColumns.count;
  if (columnCount == 0 || _requestedColumnWidths.size() != columnCount ||
      !(NSHeight(_scrollView.contentView.bounds) > 0)) {
    return;
  }

  const auto minimumContentWidth = [&]() {
    CGFloat width = 0;
    for (NSTableColumn *column in _tableView.tableColumns) width += column.minWidth;
    return width;
  };
  const auto requestedContentWidth = [&]() {
    CGFloat width = 0;
    for (CGFloat columnWidth : _requestedColumnWidths) width += columnWidth;
    return width;
  };
  // A table keeps the requested widths (short columns stay readable and long
  // values ellipsize) and only the trailing column grows to the width its
  // measured content needs, so a long detail cell stays readable through the
  // horizontal scroller.  Columns the user resized keep their width.
  const auto trailingOverflowWidth = [&]() {
    if (!viewProps.scrollTrailingColumnOverflow || _measuredColumnWidths.size() != columnCount ||
        _userResizedColumns.size() != columnCount || _userResizedColumns.back()) {
      return static_cast<CGFloat>(0);
    }
    return MAX(0, _measuredColumnWidths.back() + trailingContentInset - _requestedColumnWidths.back());
  };
  const auto hasUserColumnResize = [&]() {
    return std::any_of(_userResizedColumns.begin(), _userResizedColumns.end(), [](bool resized) {
      return resized;
    });
  };

  for (NSUInteger index = 0; index < 6; index++) {
    // AppKit's legacy tiling reserves a gutter for the scroller it just
    // installed and narrows the clip view with it, so the table and its header
    // stop one scroller-width short and the strip beside them is bare.  The
    // scroller floats over the content, so the gutter is removed in the pass
    // that measures the viewport, and the viewport is measured from the scroll
    // view (the width the content actually shows through) rather than from the
    // clip view AppKit may just have narrowed.
    FloatPersistentScrollerOverContent(_scrollView);
    const CGFloat availableColumnWidth = NSWidth(_scrollView.bounds);
    const CGFloat preferredContentWidth = requestedContentWidth() + trailingOverflowWidth();
    const BOOL needsHorizontalScroller = minimumContentWidth() > availableColumnWidth + 0.5 ||
        ((viewProps.preserveColumnWidths || viewProps.scrollTrailingColumnOverflow || hasUserColumnResize()) &&
         preferredContentWidth > availableColumnWidth + 0.5);
    if (_scrollView.hasHorizontalScroller != needsHorizontalScroller) {
      _scrollView.hasHorizontalScroller = needsHorizontalScroller;
      [_scrollView tile];
      continue;
    }
    const CGFloat dataViewportHeight = MAX(0, NSHeight(_scrollView.contentView.bounds) - headerHeight);
    const BOOL needsVerticalScroller = rowsHeight > dataViewportHeight;
    if (_scrollView.hasVerticalScroller != needsVerticalScroller) {
      _scrollView.hasVerticalScroller = needsVerticalScroller;
      [_scrollView tile];
      continue;
    }
    if ([self applyPersistentTableScrollerChrome]) continue;
    break;
  }
  [self installPersistentTableScrollers];
  FloatPersistentScrollerOverContent(_scrollView);

  const NSRect visibleBounds = _scrollView.contentView.bounds;
  std::vector<CGFloat> laidOutColumnWidths = _requestedColumnWidths;
  if (viewProps.scrollTrailingColumnOverflow && _measuredColumnWidths.size() == columnCount &&
      _userResizedColumns.size() == columnCount && !_userResizedColumns.back()) {
    laidOutColumnWidths.back() = MAX(
        laidOutColumnWidths.back(),
        _measuredColumnWidths.back() + trailingContentInset);
  }
  CGFloat contentWidth = 0;
  for (NSUInteger index = 0; index < columnCount; index++) {
    laidOutColumnWidths[index] = MAX(laidOutColumnWidths[index], _tableView.tableColumns[index].minWidth);
    contentWidth += laidOutColumnWidths[index];
  }
  if (!_scrollView.hasHorizontalScroller && !laidOutColumnWidths.empty()) {
    const CGFloat viewportWidth = NSWidth(_scrollView.bounds);
    if (contentWidth < viewportWidth) {
      laidOutColumnWidths.back() += viewportWidth - contentWidth;
    } else if (contentWidth > viewportWidth) {
      // The deficit is shared across the columns in proportion to the room each
      // one can give, the way AppKit's own uniform autoresizing shares a
      // resize.  Taking it from the trailing column alone read a column's
      // position as its priority: the routes table keeps 顺序 last because
      // that is where it is read, and it was the column that vanished first —
      // a table whose header says 顺序 while no row can state an order.  Giving
      // it all to the widest column instead just moves the loss onto whichever
      // name happens to be longest.  Every column keeps a share of its own
      // slack, so none collapses while another stays whole.
      const CGFloat deficit = contentWidth - viewportWidth;
      std::vector<CGFloat> slack(columnCount, 0);
      CGFloat totalSlack = 0;
      for (NSUInteger index = 0; index < columnCount; index++) {
        slack[index] = MAX(0, laidOutColumnWidths[index] - _tableView.tableColumns[index].minWidth);
        totalSlack += slack[index];
      }
      if (totalSlack > 0) {
        const CGFloat share = MIN(static_cast<CGFloat>(1), deficit / totalSlack);
        for (NSUInteger index = 0; index < columnCount; index++) {
          laidOutColumnWidths[index] -= slack[index] * share;
        }
      }
    }
  }
  _settingColumnWidths = YES;
  _automaticColumnAdjustments.resize(columnCount);
  CGFloat laidOutContentWidth = 0;
  for (NSUInteger index = 0; index < columnCount; index++) {
    const CGFloat width = laidOutColumnWidths[index];
    _automaticColumnAdjustments[index] = width - _requestedColumnWidths[index];
    laidOutContentWidth += width;
    NSTableColumn *column = _tableView.tableColumns[index];
    if (fabs(column.width - width) > 0.5) column.width = width;
  }
  _settingColumnWidths = NO;
  const CGFloat dataViewportHeight = MAX(0, NSHeight(visibleBounds) - headerHeight);
  const BOOL needsVerticalScroller = _scrollView.hasVerticalScroller;
  const BOOL needsHorizontalScroller = _scrollView.hasHorizontalScroller;
  _scrollView.verticalScrollElasticity = NSScrollElasticityNone;
  _scrollView.horizontalScrollElasticity = NSScrollElasticityNone;
  _scrollView.acceptsVerticalScroll = needsVerticalScroller;
  _scrollView.acceptsHorizontalScroll = needsHorizontalScroller;
  _clipView.acceptsVerticalScroll = needsVerticalScroller;
  _clipView.acceptsHorizontalScroll = needsHorizontalScroller;
  _tableView.acceptsVerticalScroll = needsVerticalScroller;
  _tableView.acceptsHorizontalScroll = needsHorizontalScroller;

  const NSSize documentSize = NSMakeSize(
      MAX(NSWidth(_scrollView.bounds), laidOutContentWidth),
      MAX(dataViewportHeight, rowsHeight));
  if (!NSEqualSizes(_tableView.frame.size, documentSize)) {
    _tableView.frame = NSMakeRect(0, 0, documentSize.width, documentSize.height);
  }
  // A fresh table starts at origin zero, which parks its first row behind the
  // floating header.  Normalise that untouched resting position to one header
  // height higher, the same place AppKit uses for tables that never scrolled,
  // so the first row is readable without a nudge.  A scrolled clip view may
  // legitimately sit inside the header strip, and re-parking it here undid the
  // first wheel notch over a table whose overflow is only a few points.
  if (_tableView.headerView != nil) {
    // The scroller floats over the clip view, so AppKit leaves the header's
    // width at the pre-float measurement and the strip beside it uncovered.
    // The tiling pass keeps the header as wide as the content it labels.
    WidenTableHeaderOverVisibleWidth(_scrollView);
    const CGFloat restingOrigin = -NSHeight(_tableView.headerView.frame);
    const CGFloat originY = NSMinY(_clipView.bounds);
    if (fabs(originY) < 0.5) {
      NSRect clipBounds = _clipView.bounds;
      clipBounds.origin.y = restingOrigin;
      _clipView.bounds = clipBounds;
      [_scrollView reflectScrolledClipView:_clipView];
    }
  }
}

- (void)tableColumnDidResize:(NSNotification *)notification
{
  if (_settingColumnWidths || notification.object != _tableView ||
      _requestedColumnWidths.size() != _tableView.tableColumns.count) {
    return;
  }
  const NSUInteger columnCount = _tableView.tableColumns.count;
  NSUInteger resizedColumn = NSNotFound;
  for (NSUInteger index = 0; index < columnCount; index++) {
    const CGFloat automaticAdjustment = index < _automaticColumnAdjustments.size()
        ? _automaticColumnAdjustments[index]
        : 0;
    const CGFloat expectedWidth = _requestedColumnWidths[index] + automaticAdjustment;
    if (std::fabs(_tableView.tableColumns[index].width - expectedWidth) > 0.5) {
      resizedColumn = index;
      break;
    }
  }
  if (resizedColumn == NSNotFound) {
    return;
  }
  const CGFloat width = _tableView.tableColumns[resizedColumn].width;
  _requestedColumnWidths[resizedColumn] = MAX(_tableView.tableColumns[resizedColumn].minWidth, width);
  if (_userResizedColumns.size() == columnCount) {
    _userResizedColumns[resizedColumn] = true;
  }
  [self updateScrollerVisibility];
}

- (NSInteger)numberOfRowsInTableView:(__unused NSTableView *)tableView
{
  const auto &viewProps = *std::static_pointer_cast<const LiteLLMAppKitTableProps>(_props);
  return static_cast<NSInteger>(viewProps.rowKeys.size());
}

- (BOOL)isSpanningRow:(NSInteger)row
{
  const auto &viewProps = *std::static_pointer_cast<const LiteLLMAppKitTableProps>(_props);
  if (row < 0 || static_cast<size_t>(row) >= viewProps.rowKeys.size()) {
    return NO;
  }
  const std::string &rowKey = viewProps.rowKeys[static_cast<size_t>(row)];
  return std::find(viewProps.spanningRowKeys.begin(), viewProps.spanningRowKeys.end(), rowKey) !=
      viewProps.spanningRowKeys.end();
}

// A spanning row stays a section header unless the shared view marks it as an
// entry of its own (the routes table's public-model rows).  A selectable one
// keeps the spanning layout but is an ordinary row to AppKit, so it highlights
// and answers clicks like every other row.
- (BOOL)isSelectableSpanningRow:(NSInteger)row
{
  if (![self isSpanningRow:row]) {
    return NO;
  }
  const auto &viewProps = *std::static_pointer_cast<const LiteLLMAppKitTableProps>(_props);
  if (row < 0 || static_cast<size_t>(row) >= viewProps.rowKeys.size()) {
    return NO;
  }
  const std::string &rowKey = viewProps.rowKeys[static_cast<size_t>(row)];
  return std::find(
      viewProps.selectableSpanningRowKeys.begin(),
      viewProps.selectableSpanningRowKeys.end(),
      rowKey) != viewProps.selectableSpanningRowKeys.end();
}

- (BOOL)tableView:(__unused NSTableView *)tableView isGroupRow:(NSInteger)row
{
  // Every spanning row keeps the group-row look (the name spans the columns
  // and does not repeat per column).  A selectable one is still an entry of
  // its own: the marker only lifts the mouse-action guard in handleRowClick,
  // because AppKit refuses to select group rows at all.
  return [self isSpanningRow:row];
}

- (BOOL)isDisabledRow:(NSInteger)row
{
  const auto &viewProps = *std::static_pointer_cast<const LiteLLMAppKitTableProps>(_props);
  if (row < 0 || static_cast<size_t>(row) >= viewProps.rowKeys.size()) {
    return NO;
  }
  const std::string &rowKey = viewProps.rowKeys[static_cast<size_t>(row)];
  return std::find(viewProps.disabledRowKeys.begin(), viewProps.disabledRowKeys.end(), rowKey) !=
      viewProps.disabledRowKeys.end();
}

- (BOOL)tableView:(__unused NSTableView *)tableView shouldSelectRow:(NSInteger)row
{
  // A disabled row means "there is nothing here to act on", so it must not
  // become the selection either.  Windows already refuses it; macOS only
  // grayed the text and kept the row selectable, which left the pane acting on
  // a row the user could not use.  An entry that is merely switched off is not
  // that: it dims through secondaryRowKeys and stays selectable, because the
  // click that selects a parked provider, model or route is the only way back
  // to its own 启用 switch.
  if ([self isDisabledRow:row]) {
    return NO;
  }
  return ![self isSpanningRow:row];
}

- (CGFloat)tableView:(NSTableView *)tableView heightOfRow:(NSInteger)row
{
  if ([self isSpanningRow:row]) {
    // An empty source-list group row is the hairline separator above the
    // About entry, not a section header.
    const auto &viewProps = *std::static_pointer_cast<const LiteLLMAppKitTableProps>(_props);
    const size_t columnCount = viewProps.columnLabels.size();
    const size_t cellIndex = static_cast<size_t>(row) * columnCount;
    if (viewProps.sourceList && columnCount > 0 &&
        (cellIndex >= viewProps.cells.size() || viewProps.cells[cellIndex].empty())) {
      return 14;
    }
    // A clickable public-model row sits in the list like any ordinary row
    // (its selection bar is the standard one); only an inert section header
    // keeps the taller group-row rhythm.
    if ([self isSelectableSpanningRow:row]) {
      return tableView.rowHeight;
    }
    return tableView.rowHeight + 6;
  }
  return tableView.rowHeight;
}

- (NSView *)tableView:(NSTableView *)tableView
   viewForTableColumn:(NSTableColumn *)tableColumn
                  row:(NSInteger)row
{
  const auto &viewProps = *std::static_pointer_cast<const LiteLLMAppKitTableProps>(_props);
  const size_t columnCount = viewProps.columnLabels.size();
  if (row < 0 || static_cast<size_t>(row) >= viewProps.rowKeys.size()) {
    return nil;
  }
  if ([self isSpanningRow:row]) {
    const size_t cellIndex = static_cast<size_t>(row) * columnCount;
    NSString *value = cellIndex < viewProps.cells.size() ? StringFromStdString(viewProps.cells[cellIndex]) : @"";
    if ([self isSelectableSpanningRow:row]) {
      // A selectable spanning row keeps its section-header look (AppKit spans
      // it across the columns and refuses to select it), yet it is an entry
      // the user can click: the mouse action reports it below.
    } else if (viewProps.sourceList && value.length == 0) {
      NSUserInterfaceItemIdentifier identifier = @"LiteLLMAppKitTableSeparatorCell";
      LiteLLMTableSeparatorView *cell = (LiteLLMTableSeparatorView *)[tableView makeViewWithIdentifier:identifier owner:self];
      if (cell == nil) {
        cell = [[LiteLLMTableSeparatorView alloc] initWithFrame:NSZeroRect];
        cell.identifier = identifier;
      }
      return cell;
    }
    NSUserInterfaceItemIdentifier identifier = @"LiteLLMAppKitTableGroupCell";
    LiteLLMTableGroupCellView *cell = (LiteLLMTableGroupCellView *)[tableView makeViewWithIdentifier:identifier owner:self];
    if (cell == nil) {
      cell = [[LiteLLMTableGroupCellView alloc] initWithFrame:NSZeroRect];
      cell.identifier = identifier;
    }
    const CGFloat firstColumnHorizontalPadding = MAX(
        LiteLLMTableMinimumHorizontalPadding,
        static_cast<CGFloat>(viewProps.firstColumnHorizontalPadding));
    for (NSLayoutConstraint *constraint in cell.constraints) {
      if (constraint.firstItem != cell.label || constraint.secondItem != cell) continue;
      if (constraint.firstAttribute == NSLayoutAttributeLeading) constraint.constant = firstColumnHorizontalPadding;
      else if (constraint.firstAttribute == NSLayoutAttributeTrailing) constraint.constant = -firstColumnHorizontalPadding;
    }
    const std::string &groupRowKey = viewProps.rowKeys[static_cast<size_t>(row)];
    cell.selectedForModel = [self isSelectableSpanningRow:row] &&
        !viewProps.selectedKey.empty() &&
        groupRowKey == viewProps.selectedKey;
    cell.label.stringValue = value;
    cell.label.font = TableCellFont();
    [cell applyLabelInk];
    cell.label.accessibilityLabel = value;
    cell.accessibilityLabel = value;
    return cell;
  }
  if (viewProps.sourceList && static_cast<size_t>(row) < viewProps.rowSymbols.size() &&
      !viewProps.rowSymbols[static_cast<size_t>(row)].empty()) {
    const size_t cellIndex = static_cast<size_t>(row) * columnCount;
    NSString *value = cellIndex < viewProps.cells.size() ? StringFromStdString(viewProps.cells[cellIndex]) : @"";
    NSUserInterfaceItemIdentifier identifier = @"LiteLLMAppKitSourceListCell";
    LiteLLMSourceListCellView *cell = (LiteLLMSourceListCellView *)[tableView makeViewWithIdentifier:identifier owner:self];
    if (cell == nil) {
      cell = [[LiteLLMSourceListCellView alloc] initWithFrame:NSZeroRect];
      cell.identifier = identifier;
    }
    NSString *symbol = StringFromStdString(viewProps.rowSymbols[static_cast<size_t>(row)]);
    NSString *colorHex = static_cast<size_t>(row) < viewProps.rowSymbolColors.size()
        ? StringFromStdString(viewProps.rowSymbolColors[static_cast<size_t>(row)])
        : @"";
    NSString *imageName = static_cast<size_t>(row) < viewProps.rowImageNames.size()
        ? StringFromStdString(viewProps.rowImageNames[static_cast<size_t>(row)])
        : @"";
    // A bundled icon tile already carries its own badge color and glyph, so
    // the SF Symbol is only the fallback when the asset is unavailable. An
    // empty color renders a plain monochrome symbol with no badge, which is
    // how the About row appears in the system settings sidebar.
    NSImage *tileImage = imageName.length > 0 ? [NSImage imageNamed:imageName] : nil;
    if (tileImage != nil) {
      cell.badgeTinted = YES;
      cell.badge.layer.backgroundColor = NSColor.clearColor.CGColor;
      cell.icon.contentTintColor = nil;
      cell.icon.image = tileImage;
    } else if (colorHex.length > 0) {
      cell.badgeTinted = YES;
      cell.badge.layer.backgroundColor = SourceListBadgeColor(colorHex).CGColor;
      cell.icon.contentTintColor = NSColor.whiteColor;
      NSImage *iconImage = [NSImage imageWithSystemSymbolName:symbol accessibilityDescription:nil];
      iconImage = [iconImage imageWithSymbolConfiguration:
          [NSImageSymbolConfiguration configurationWithPointSize:14 weight:NSFontWeightSemibold]];
      cell.icon.image = iconImage;
    } else {
      cell.badgeTinted = NO;
      cell.badge.layer.backgroundColor = NSColor.clearColor.CGColor;
      cell.icon.contentTintColor = NSColor.secondaryLabelColor;
      NSImage *iconImage = [NSImage imageWithSystemSymbolName:symbol accessibilityDescription:nil];
      iconImage = [iconImage imageWithSymbolConfiguration:
          [NSImageSymbolConfiguration configurationWithPointSize:15 weight:NSFontWeightMedium]];
      cell.icon.image = iconImage;
    }
    cell.label.font = SourceListFont();
    cell.label.stringValue = value;
    cell.label.accessibilityLabel = value;
    cell.accessibilityLabel = value;
    return cell;
  }
  const NSUInteger columnIndex = [tableView.tableColumns indexOfObject:tableColumn];
  if (
      columnIndex == NSNotFound ||
      static_cast<size_t>(columnIndex) >= columnCount) {
    return nil;
  }
  const size_t cellIndex = static_cast<size_t>(row) * columnCount + static_cast<size_t>(columnIndex);
  NSString *value = cellIndex < viewProps.cells.size() ? StringFromStdString(viewProps.cells[cellIndex]) : @"";
  // A source-list row without an icon tile is the settings window's own
  // subordinate rail — the runtime table of contents, the backup & sync tabs,
  // and the external client list. It is a navigation list one level below the
  // sidebar, so it carries the sidebar's own type step and ink instead of
  // falling through to an ordinary body cell.
  const bool railRow = viewProps.sourceList;
  // A rail row with a second line is its own cell class and identifier: the
  // rows of one table agree, and reusing a one-line cell for a two-line row
  // would leave the subtitle with nowhere to go.
  NSString *detail = @"";
  if (railRow && static_cast<size_t>(row) < viewProps.rowDetails.size()) {
    detail = StringFromStdString(viewProps.rowDetails[static_cast<size_t>(row)]);
  }
  // One class for the whole table, not per row: a table whose rows can carry a
  // second line draws every rail row in the same cell, so a row without one
  // keeps the same height and the same leading edge as its neighbours.
  const bool detailRow = railRow && !viewProps.rowDetails.empty();
  NSUserInterfaceItemIdentifier identifier = detailRow
      ? @"LiteLLMAppKitSourceListDetailCell"
      : (railRow ? @"LiteLLMAppKitSourceListTextCell" : @"LiteLLMAppKitTableCell");
  NSTableCellView *cell = [tableView makeViewWithIdentifier:identifier owner:self];
  if (cell == nil) {
    Class cellClass = detailRow
        ? [LiteLLMSourceListDetailCellView class]
        : (railRow ? [LiteLLMSourceListTextCellView class] : [NSTableCellView class]);
    cell = [[cellClass alloc] initWithFrame:NSZeroRect];
    cell.identifier = identifier;
    LiteLLMTruncatingLabel *label = [LiteLLMTruncatingLabel truncatingLabel];
    label.translatesAutoresizingMaskIntoConstraints = NO;
    label.font = TableCellFont();
    label.lineBreakMode = NSLineBreakByTruncatingTail;
    label.maximumNumberOfLines = 1;
    [cell addSubview:label];
    cell.textField = label;
    if (detailRow) {
      // The name sits on the row's first line, the small print under it: the
      // pair is a stack, so both lines share the leading edge and the second
      // one never claims the row's height.
      LiteLLMSourceListDetailCellView *detailCell = (LiteLLMSourceListDetailCellView *)cell;
      LiteLLMTruncatingLabel *secondary = [LiteLLMTruncatingLabel truncatingLabel];
      secondary.translatesAutoresizingMaskIntoConstraints = NO;
      secondary.font = [NSFont systemFontOfSize:LiteLLMSourceListDetailFontSize weight:NSFontWeightRegular];
      secondary.lineBreakMode = NSLineBreakByTruncatingTail;
      secondary.maximumNumberOfLines = 1;
      secondary.textColor = NSColor.secondaryLabelColor;
      [cell addSubview:secondary];
      detailCell.detailField = secondary;
      [NSLayoutConstraint activateConstraints:@[
        [label.leadingAnchor constraintEqualToAnchor:cell.leadingAnchor constant:8],
        [label.trailingAnchor constraintEqualToAnchor:cell.trailingAnchor constant:-8],
        [label.topAnchor constraintEqualToAnchor:cell.topAnchor constant:5],
        [secondary.leadingAnchor constraintEqualToAnchor:label.leadingAnchor],
        [secondary.trailingAnchor constraintEqualToAnchor:cell.trailingAnchor constant:-8],
        [secondary.topAnchor constraintEqualToAnchor:label.bottomAnchor constant:1],
      ]];
    } else {
      [NSLayoutConstraint activateConstraints:@[
        [label.leadingAnchor constraintEqualToAnchor:cell.leadingAnchor constant:8],
        [label.trailingAnchor constraintEqualToAnchor:cell.trailingAnchor constant:-8],
        [label.centerYAnchor constraintEqualToAnchor:cell.centerYAnchor],
      ]];
    }
  }
  const CGFloat horizontalPadding = MAX(
      LiteLLMTableMinimumHorizontalPadding,
      static_cast<CGFloat>(viewProps.cellHorizontalPadding));
  const CGFloat firstColumnHorizontalPadding = MAX(
      LiteLLMTableMinimumHorizontalPadding,
      static_cast<CGFloat>(viewProps.firstColumnHorizontalPadding));
  const CGFloat columnPadding = columnIndex == 0 ? firstColumnHorizontalPadding : horizontalPadding;
  // A detail cell's second label shares the same edge, so both of its
  // constraints move with the column padding; any other cell only has the one.
  NSTextField *detailLabel = [cell isKindOfClass:[LiteLLMSourceListDetailCellView class]]
      ? ((LiteLLMSourceListDetailCellView *)cell).detailField
      : nil;
  for (NSLayoutConstraint *constraint in cell.constraints) {
    if (constraint.secondItem != cell) continue;
    if (constraint.firstItem != cell.textField &&
        (detailLabel == nil || constraint.firstItem != detailLabel)) {
      continue;
    }
    if (constraint.firstAttribute == NSLayoutAttributeLeading) constraint.constant = columnPadding;
    else if (constraint.firstAttribute == NSLayoutAttributeTrailing) constraint.constant = -columnPadding;
  }
  LiteLLMTruncatingLabel *label = (LiteLLMTruncatingLabel *)cell.textField;
  if (detailRow) {
    LiteLLMSourceListDetailCellView *detailCell = (LiteLLMSourceListDetailCellView *)cell;
    detailCell.detailField.stringValue = detail;
    detailCell.detailField.accessibilityLabel = detail;
  }
  const std::string &rowKey = viewProps.rowKeys[static_cast<size_t>(row)];
  if (railRow) {
    label.stringValue = value;
    label.font = SourceListFont();
    label.textColor = SourceListTitleColor(self.effectiveAppearance);
  } else {
    const bool disabled = std::find(viewProps.disabledRowKeys.begin(), viewProps.disabledRowKeys.end(), rowKey) != viewProps.disabledRowKeys.end();
    const bool secondaryRow = std::find(viewProps.secondaryRowKeys.begin(), viewProps.secondaryRowKeys.end(), rowKey) != viewProps.secondaryRowKeys.end();
    const std::string cellKey = rowKey + "\x1f" + std::to_string(columnIndex);
    const bool secondary = std::find(viewProps.secondaryCellKeys.begin(), viewProps.secondaryCellKeys.end(), cellKey) != viewProps.secondaryCellKeys.end();
    const bool alert = std::find(viewProps.alertRowKeys.begin(), viewProps.alertRowKeys.end(), rowKey) != viewProps.alertRowKeys.end();
    NSColor *textColor = alert ? NSColor.systemBrownColor : (disabled || secondaryRow || secondary ? NSColor.secondaryLabelColor : NSColor.labelColor);
    label.font = TableCellFont();
    label.textColor = textColor;
    label.attributedStringValue = TableCellTitle(value, textColor);
  }
  // A cell that abbreviates what it holds (`M→C`) states the long form here:
  // the hover and the VoiceOver label are the only places the shortened cell
  // can still give the whole answer.  Every other cell states its own text, and
  // its label raises that on hover only while the column could not hold it - a
  // cell the table drew in full has nothing further to say under the pointer.
  NSString *cellTooltip = cellIndex < viewProps.cellTooltips.size()
      ? StringFromStdString(viewProps.cellTooltips[cellIndex])
      : @"";
  NSString *voiceOver = cellTooltip.length > 0 ? cellTooltip : value;
  label.hoverText = cellTooltip.length > 0 ? cellTooltip : nil;
  label.accessibilityLabel = voiceOver;
  cell.accessibilityLabel = voiceOver;
  return cell;
}

- (void)tableViewSelectionDidChange:(NSNotification *)notification
{
  if (_synchronizingSelection || _tableView.applyingKeyboardSelection || notification.object != _tableView || !_eventEmitter) {
    return;
  }
  const auto &viewProps = *std::static_pointer_cast<const LiteLLMAppKitTableProps>(_props);
  const NSIndexSet *selectedRows = _tableView.selectedRowIndexes;
  NSEvent *event = NSApp.currentEvent;
  const BOOL mouseClick = event.type == NSEventTypeLeftMouseDown || event.type == NSEventTypeLeftMouseUp ||
      event.type == NSEventTypeRightMouseDown || event.type == NSEventTypeRightMouseUp;
  const NSInteger clickedRow = mouseClick ? _tableView.clickedRow : -1;
  if (clickedRow >= 0 && static_cast<size_t>(clickedRow) < viewProps.rowKeys.size() &&
      ([self isDisabledRow:clickedRow] || [self isSpanningRow:clickedRow])) {
    _synchronizingSelection = YES;
    [self synchronizeSelectionFromProps];
    _synchronizingSelection = NO;
    return;
  }
  if (selectedRows.count == 0 && clickedRow < 0) {
    // A click below the rows — or on a group header — names no row, and AppKit
    // answers it by dropping the native selection.  That is not a state these
    // lists can be in: the highlighted row is the only thing that says what the
    // pane beside the list is editing, so a cleared selection leaves an editor
    // with nothing in it and no row to click that would bring the old one back.
    // Put the highlight back on the row ``selectedKey`` names and report
    // nothing: a click on a row is a selection, a click on the space around the
    // rows is not.
    _synchronizingSelection = YES;
    [self synchronizeSelectionFromProps];
    _synchronizingSelection = NO;
    return;
  }
  NSInteger activeRow = clickedRow >= 0 && [selectedRows containsIndex:static_cast<NSUInteger>(clickedRow)]
      ? clickedRow : _tableView.selectedRow;
  if (activeRow < 0 || ![selectedRows containsIndex:static_cast<NSUInteger>(activeRow)]) {
    activeRow = selectedRows.firstIndex == NSNotFound ? -1 : static_cast<NSInteger>(selectedRows.firstIndex);
  }
  [self emitSelectionChangeForActiveRow:activeRow];
}

- (void)handleRowClick:(__unused id)sender
{
  if (!_eventEmitter) {
    return;
  }
  const auto &viewProps = *std::static_pointer_cast<const LiteLLMAppKitTableProps>(_props);
  const NSInteger row = _tableView.clickedRow;
  if (row < 0 || static_cast<size_t>(row) >= viewProps.rowKeys.size()) {
    return;
  }
  // A selectable group row is not a native selection at all: AppKit refuses
  // to select group rows, so this action is its only report path.
  //
  // An ordinary row normally reports through tableViewSelectionDidChange, and
  // re-reporting it here would reach React twice for one click.  Clicking the
  // row that is already selected is the exception: that click changes no
  // native selection, so the notification never fires and the shared view
  // never learns the row was pressed.  A list whose panes are driven by more
  // than the highlighted row — the provider list beside the model list, whose
  // row click also returns the detail pane from a model to its provider —
  // would then keep showing the pane the previous click opened.  Report the
  // row only in that case, where the notification is not already coming.
  // A disabled row answers no click, including the one that repeats the
  // selection it already holds.
  if ([self isDisabledRow:row]) {
    return;
  }
  if ([_tableView.selectedRowIndexes containsIndex:static_cast<NSUInteger>(row)]) {
    [self emitSelectionChangeForActiveRow:row];
    return;
  }
  if (![self isSelectableSpanningRow:row]) {
    return;
  }
  // AppKit does not select group rows, but selectable spanning entries remain
  // the row that drives their inspector. Include that active key in the same
  // shared selection event while the ordinary selection stays empty.
  LiteLLMAppKitTableEventEmitter::OnSelectedKeysChange multiEvent{
      {viewProps.rowKeys[static_cast<size_t>(row)]}, viewProps.rowKeys[static_cast<size_t>(row)], static_cast<int>(row)};
  std::static_pointer_cast<const LiteLLMAppKitTableEventEmitter>(_eventEmitter)->onSelectedKeysChange(multiEvent);
}

- (void)handleDoubleClick:(__unused id)sender
{
  if (!_eventEmitter) {
    return;
  }
  const auto &viewProps = *std::static_pointer_cast<const LiteLLMAppKitTableProps>(_props);
  const NSInteger row = _tableView.clickedRow;
  if (row < 0 || static_cast<size_t>(row) >= viewProps.rowKeys.size() || [self isSpanningRow:row] ||
      [self isDisabledRow:row]) {
    return;
  }
  LiteLLMAppKitTableEventEmitter::OnRowDoublePress event{
      viewProps.rowKeys[static_cast<size_t>(row)], static_cast<int>(row)};
  std::static_pointer_cast<const LiteLLMAppKitTableEventEmitter>(_eventEmitter)->onRowDoublePress(event);
}

- (NSView *)accessibilityElement
{
  return _tableView;
}

@end

Class<RCTComponentViewProtocol> LiteLLMAppKitTableCls(void)
{
  return LiteLLMAppKitTableComponentView.class;
}

@interface LiteLLMAppKitTextEditorComponentView () <NSTextViewDelegate, RCTLiteLLMAppKitTextEditorViewProtocol>
@end

@implementation LiteLLMAppKitTextEditorComponentView {
  NSScrollView *_scrollView;
  NSTextView *_textView;
  NSMutableDictionary<NSString *, LiteLLMTextEditorViewportState *> *_viewportStates;
  NSString *_documentKey;
  BOOL _synchronizingText;
}

+ (ComponentDescriptorProvider)componentDescriptorProvider
{
  return concreteComponentDescriptorProvider<LiteLLMAppKitTextEditorComponentDescriptor>();
}

- (instancetype)initWithFrame:(CGRect)frame
{
  if (self = [super initWithFrame:frame]) {
    static const auto defaultProps = std::make_shared<const LiteLLMAppKitTextEditorProps>();
    _props = defaultProps;

    _textView = [[NSTextView alloc] initWithFrame:NSZeroRect];
    _textView.allowsUndo = YES;
    _textView.delegate = self;
    _textView.font = [NSFont monospacedSystemFontOfSize:LiteLLMUIFontSize weight:NSFontWeightRegular];
    _textView.richText = NO;
    _textView.textContainerInset = NSMakeSize(6, 6);
    _textView.usesFindPanel = YES;
    _textView.verticallyResizable = YES;
    _textView.horizontallyResizable = NO;
    _textView.autoresizingMask = NSViewWidthSizable;
    _textView.textContainer.widthTracksTextView = YES;
    _textView.textContainer.containerSize = NSMakeSize(CGFLOAT_MAX, CGFLOAT_MAX);

    _scrollView = [[NSScrollView alloc] initWithFrame:NSZeroRect];
    _scrollView.autohidesScrollers = YES;
    _scrollView.borderType = NSBezelBorder;
    _scrollView.hasVerticalScroller = YES;
    _scrollView.documentView = _textView;
    self.contentView = _scrollView;
    _viewportStates = [NSMutableDictionary new];
    _documentKey = @"";
  }
  return self;
}

- (void)updateProps:(const Props::Shared &)props oldProps:(const Props::Shared &)oldProps
{
  const auto &oldViewProps = *std::static_pointer_cast<const LiteLLMAppKitTextEditorProps>(_props);
  const auto &newViewProps = *std::static_pointer_cast<const LiteLLMAppKitTextEditorProps>(props);
  NSString *nextDocumentKey = StringFromStdString(newViewProps.documentKey);
  BOOL documentChanged = ![_documentKey isEqualToString:nextDocumentKey];
  if (documentChanged && _documentKey.length > 0) {
    _viewportStates[_documentKey] = CaptureTextEditorViewport(_scrollView, _textView);
  }

  if (oldViewProps.value != newViewProps.value) {
    NSString *value = StringFromStdString(newViewProps.value);
    if (![_textView.string isEqualToString:value]) {
      LiteLLMTextEditorViewportState *previousState = CaptureTextEditorViewport(_scrollView, _textView);
      _synchronizingText = YES;
      _textView.string = value;
      _synchronizingText = NO;
      RestoreTextEditorState(
          _scrollView,
          _textView,
          documentChanged ? _viewportStates[nextDocumentKey] : previousState);
    }
  } else if (documentChanged) {
    RestoreTextEditorState(_scrollView, _textView, _viewportStates[nextDocumentKey]);
  }
  _documentKey = nextDocumentKey;
  if (oldViewProps.readOnly != newViewProps.readOnly) {
    _textView.editable = !newViewProps.readOnly;
    _textView.selectable = YES;
  }
  if (oldViewProps.wrap != newViewProps.wrap) {
    _scrollView.hasHorizontalScroller = !newViewProps.wrap;
    _textView.horizontallyResizable = !newViewProps.wrap;
    _textView.autoresizingMask = newViewProps.wrap ? NSViewWidthSizable : NSViewNotSizable;
    _textView.textContainer.widthTracksTextView = newViewProps.wrap;
    _textView.textContainer.containerSize = NSMakeSize(CGFLOAT_MAX, CGFLOAT_MAX);
  }

  [super updateProps:props oldProps:oldProps];
}

- (void)prepareForRecycle
{
  [super prepareForRecycle];
  static const auto defaultProps = std::make_shared<const LiteLLMAppKitTextEditorProps>();
  _props = defaultProps;
  [_viewportStates removeAllObjects];
  _documentKey = @"";
  _synchronizingText = YES;
  _textView.string = @"";
  _synchronizingText = NO;
  _textView.editable = YES;
  _textView.selectable = YES;
  _scrollView.hasHorizontalScroller = NO;
  _textView.horizontallyResizable = NO;
  _textView.autoresizingMask = NSViewWidthSizable;
  _textView.textContainer.widthTracksTextView = YES;
}

- (void)textDidChange:(NSNotification *)notification
{
  if (_synchronizingText || notification.object != _textView || !_eventEmitter) {
    return;
  }
  LiteLLMAppKitTextEditorEventEmitter::OnChangeText event{StdStringFromString(_textView.string)};
  std::static_pointer_cast<const LiteLLMAppKitTextEditorEventEmitter>(_eventEmitter)->onChangeText(event);
}

- (NSView *)accessibilityElement
{
  return _textView;
}

@end


Class<RCTComponentViewProtocol> LiteLLMAppKitTextEditorCls(void)
{
  return LiteLLMAppKitTextEditorComponentView.class;
}

@interface LiteLLMWeakScriptMessageHandler : NSObject <WKScriptMessageHandler>
@property(nonatomic, weak) id<WKScriptMessageHandler> target;
@end

@implementation LiteLLMWeakScriptMessageHandler

- (void)userContentController:(WKUserContentController *)userContentController
      didReceiveScriptMessage:(WKScriptMessage *)message
{
  [self.target userContentController:userContentController didReceiveScriptMessage:message];
}

@end

// RCTViewComponentView does not participate in AppKit's responder chain on
// every macOS release.  WKWebView normally accepts the first responder, but
// the wrapper can otherwise leave the embedded content visible yet unable to
// receive the first key event.  Keep the code pane explicitly focusable and
// make a click on its native surface establish the responder before WebKit
// dispatches the event into the page.
@interface LiteLLMCodeEditorWebView : WKWebView
@end

@implementation LiteLLMCodeEditorWebView

- (BOOL)acceptsFirstResponder
{
  return YES;
}

- (void)mouseDown:(NSEvent *)event
{
  [self.window makeFirstResponder:self];
  [super mouseDown:event];
}

@end

WKProcessPool *LiteLLMCodeEditorProcessPool(void)
{
  static WKProcessPool *processPool;
  static dispatch_once_t onceToken;
  dispatch_once(&onceToken, ^{
    processPool = [WKProcessPool new];
  });
  return processPool;
}

@interface LiteLLMAppKitCodeWebViewComponentView ()
    <RCTLiteLLMAppKitCodeWebViewViewProtocol, WKNavigationDelegate, WKScriptMessageHandler>
- (void)loadEditorHTML:(NSString *)html;
- (void)recoverEditorPageWithError:(NSString *)error;
- (void)insertPasteboardText:(NSString *)text;
@end

@implementation LiteLLMAppKitCodeWebViewComponentView {
  WKWebView *_webView;
  LiteLLMWeakScriptMessageHandler *_messageHandler;
  WKNavigation *_activeNavigation;
  NSString *_lastEditorText;
  BOOL _editorReady;
  BOOL _pendingSync;
  NSUInteger _editorStateGeneration;
  NSUInteger _htmlStateGeneration;
  NSUInteger _pageRecoveryAttempts;
}

+ (ComponentDescriptorProvider)componentDescriptorProvider
{
  return concreteComponentDescriptorProvider<LiteLLMAppKitCodeWebViewComponentDescriptor>();
}

- (instancetype)initWithFrame:(CGRect)frame
{
  if (self = [super initWithFrame:frame]) {
    static const auto defaultProps = std::make_shared<const LiteLLMAppKitCodeWebViewProps>();
    _props = defaultProps;

    _messageHandler = [LiteLLMWeakScriptMessageHandler new];
    _messageHandler.target = self;

    WKUserContentController *userContentController = [WKUserContentController new];
    [userContentController addScriptMessageHandler:_messageHandler name:@"litellmCodeEditor"];
    WKWebViewConfiguration *configuration = [WKWebViewConfiguration new];
    configuration.userContentController = userContentController;
    configuration.processPool = LiteLLMCodeEditorProcessPool();
    configuration.preferences.javaScriptCanOpenWindowsAutomatically = NO;

    _webView = [[LiteLLMCodeEditorWebView alloc] initWithFrame:NSZeroRect configuration:configuration];
    _webView.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
    _webView.navigationDelegate = self;
    ConfigureImmediateView(_webView);
    self.contentView = _webView;
  }
  return self;
}

- (BOOL)acceptsFirstResponder
{
  return YES;
}

- (BOOL)becomeFirstResponder
{
  return [_webView becomeFirstResponder] || [super becomeFirstResponder];
}

- (void)updateProps:(const Props::Shared &)props oldProps:(const Props::Shared &)oldProps
{
  const auto &oldViewProps = *std::static_pointer_cast<const LiteLLMAppKitCodeWebViewProps>(_props);
  const auto &newViewProps = *std::static_pointer_cast<const LiteLLMAppKitCodeWebViewProps>(props);

  const BOOL documentChanged = oldViewProps.documentKey != newViewProps.documentKey;
  const BOOL valueChanged = oldViewProps.value != newViewProps.value;
  const BOOL echoedEditorText = valueChanged && !documentChanged && _lastEditorText != nil &&
      [_lastEditorText isEqualToString:StringFromStdString(newViewProps.value)];
  if (documentChanged) {
    _lastEditorText = nil;
  }
  const BOOL editorStateChanged = documentChanged ||
      (valueChanged && !echoedEditorText) ||
      oldViewProps.baseline != newViewProps.baseline ||
      oldViewProps.language != newViewProps.language ||
      oldViewProps.readOnly != newViewProps.readOnly ||
      oldViewProps.showDiff != newViewProps.showDiff;
  if (editorStateChanged) {
    _editorStateGeneration += 1;
    _pendingSync = YES;
  }

  if (oldViewProps.html != newViewProps.html) {
    _htmlStateGeneration = _editorStateGeneration;
    _pageRecoveryAttempts = 0;
    [self loadEditorHTML:StringFromStdString(newViewProps.html)];
  }

  [super updateProps:props oldProps:oldProps];
  [self synchronizeEditorIfReady];
}

- (void)loadEditorHTML:(NSString *)html
{
  _editorReady = NO;
  _pendingSync = YES;
  _activeNavigation = [_webView loadHTMLString:html baseURL:nil];
}

- (void)recoverEditorPageWithError:(NSString *)error
{
  if (_pageRecoveryAttempts >= 1) {
    [self emitEditorError:error];
    return;
  }
  _pageRecoveryAttempts += 1;
  const auto &viewProps = *std::static_pointer_cast<const LiteLLMAppKitCodeWebViewProps>(_props);
  NSString *html = StringFromStdString(viewProps.html);
  if (html.length == 0) {
    [self emitEditorError:error];
    return;
  }
  dispatch_async(dispatch_get_main_queue(), ^{
    [self loadEditorHTML:html];
  });
}

- (void)synchronizeEditorIfReady
{
  if (!_editorReady || !_pendingSync) {
    return;
  }

  const auto &viewProps = *std::static_pointer_cast<const LiteLLMAppKitCodeWebViewProps>(_props);
  NSDictionary<NSString *, id> *payload = @{
    @"type": @"replace",
    @"documentKey": StringFromStdString(viewProps.documentKey),
    @"value": StringFromStdString(viewProps.value),
    @"baseline": StringFromStdString(viewProps.baseline),
    @"language": StringFromStdString(viewProps.language),
    @"readOnly": @(viewProps.readOnly),
    @"showDiff": @(viewProps.showDiff),
  };
  NSError *serializationError = nil;
  NSData *jsonData = [NSJSONSerialization dataWithJSONObject:payload options:0 error:&serializationError];
  if (jsonData == nil) {
    _pendingSync = NO;
    [self emitEditorError:serializationError.localizedDescription ?: @"editor_payload_serialization_failed"];
    return;
  }
  NSString *json = [[NSString alloc] initWithData:jsonData encoding:NSUTF8StringEncoding];
  NSString *script = [NSString stringWithFormat:
      @"window.LiteLLMCodeEditor && window.LiteLLMCodeEditor.receive(%@);", json];
  _pendingSync = NO;
  __weak LiteLLMAppKitCodeWebViewComponentView *weakSelf = self;
  [_webView evaluateJavaScript:script completionHandler:^(__unused id result, NSError *error) {
    LiteLLMAppKitCodeWebViewComponentView *strongSelf = weakSelf;
    if (strongSelf == nil || error == nil) {
      return;
    }
    [strongSelf emitEditorError:error.localizedDescription ?: @"javascript_evaluation_failed"];
  }];
}

- (void)webView:(WKWebView *)webView
    didFailProvisionalNavigation:(WKNavigation *)navigation
                       withError:(NSError *)error
{
  [self handleNavigationFailureForWebView:webView navigation:navigation error:error];
}

- (void)webView:(WKWebView *)webView
    didFailNavigation:(WKNavigation *)navigation
             withError:(NSError *)error
{
  [self handleNavigationFailureForWebView:webView navigation:navigation error:error];
}

- (void)webViewWebContentProcessDidTerminate:(WKWebView *)webView
{
  if (webView != _webView) {
    return;
  }
  [self recoverEditorPageWithError:@"web_content_process_terminated"];
}

- (void)handleNavigationFailureForWebView:(WKWebView *)webView
                               navigation:(WKNavigation *)navigation
                                    error:(NSError *)error
{
  if (webView != _webView || navigation != _activeNavigation) {
    return;
  }
  [self recoverEditorPageWithError:error.localizedDescription ?: @"page_load_failed"];
}

- (void)userContentController:(WKUserContentController *)userContentController
      didReceiveScriptMessage:(WKScriptMessage *)message
{
  if (userContentController != _webView.configuration.userContentController ||
      ![message.name isEqualToString:@"litellmCodeEditor"]) {
    return;
  }

  NSDictionary<NSString *, id> *payload = nil;
  if ([message.body isKindOfClass:NSString.class]) {
    NSData *json = [(NSString *)message.body dataUsingEncoding:NSUTF8StringEncoding];
    id parsed = json == nil ? nil : [NSJSONSerialization JSONObjectWithData:json options:0 error:nil];
    if ([parsed isKindOfClass:NSDictionary.class]) {
      payload = (NSDictionary<NSString *, id> *)parsed;
    }
  } else if ([message.body isKindOfClass:NSDictionary.class]) {
    payload = (NSDictionary<NSString *, id> *)message.body;
  }
  if (payload == nil) {
    [self emitEditorError:@"invalid_editor_message"];
    return;
  }

  NSString *type = [payload[@"type"] isKindOfClass:NSString.class] ? payload[@"type"] : @"";
  if ([type isEqualToString:@"ready"]) {
    _editorReady = YES;
    _pageRecoveryAttempts = 0;
    const auto &viewProps = *std::static_pointer_cast<const LiteLLMAppKitCodeWebViewProps>(_props);
    NSString *documentKey = [payload[@"documentKey"] isKindOfClass:NSString.class]
        ? payload[@"documentKey"]
        : @"";
    const BOOL initialDocumentIsCurrent =
        [documentKey isEqualToString:StringFromStdString(viewProps.documentKey)] &&
        _htmlStateGeneration == _editorStateGeneration;
    _pendingSync = !initialDocumentIsCurrent;
    [self synchronizeEditorIfReady];
    return;
  }
  if ([type isEqualToString:@"error"]) {
    NSString *error = [payload[@"message"] isKindOfClass:NSString.class]
        ? payload[@"message"]
        : @"editor_error";
    [self emitEditorError:error];
    return;
  }
  if ([type isEqualToString:@"paste"]) {
    [self insertPasteboardText:[[NSPasteboard generalPasteboard] stringForType:NSPasteboardTypeString]];
    return;
  }
  if (![type isEqualToString:@"change"]) {
    [self emitEditorError:@"unknown_editor_message"];
    return;
  }

  NSString *text = [payload[@"text"] isKindOfClass:NSString.class] ? payload[@"text"] : nil;
  if (text == nil) {
    [self emitEditorError:@"invalid_editor_change"];
    return;
  }
  _lastEditorText = [text copy];
  if (!_eventEmitter) {
    return;
  }
  const auto boundedCount = ^int(id value) {
    if (![value isKindOfClass:NSNumber.class]) {
      return 0;
    }
    return static_cast<int>(MIN(MAX(0, [(NSNumber *)value integerValue]), INT32_MAX));
  };
  LiteLLMAppKitCodeWebViewEventEmitter::OnEditorChange event{
      StdStringFromString(text),
      boundedCount(payload[@"added"]),
      boundedCount(payload[@"changed"]),
      boundedCount(payload[@"deleted"])};
  std::static_pointer_cast<const LiteLLMAppKitCodeWebViewEventEmitter>(_eventEmitter)->onEditorChange(event);
}

// The page cannot read the system pasteboard from its own script context, so
// its context menu asks the host for the text and receives it as plain text.
- (void)insertPasteboardText:(NSString *)text
{
  if (text.length == 0) {
    return;
  }
  // Keep the injected payload bounded; the editor document itself is capped
  // at 2 MiB. Never split a surrogate pair at the truncation point.
  static const NSUInteger maximumLength = 262144;
  if (text.length > maximumLength) {
    NSRange range = NSMakeRange(0, maximumLength);
    unichar last = [text characterAtIndex:maximumLength - 1];
    if (last >= 0xD800 && last <= 0xDBFF) {
      range.length -= 1;
    }
    text = [text substringWithRange:range];
  }
  NSDictionary<NSString *, id> *payload = @{@"type": @"insertText", @"text": text};
  NSData *jsonData = [NSJSONSerialization dataWithJSONObject:payload options:0 error:nil];
  if (jsonData == nil) {
    return;
  }
  NSString *json = [[NSString alloc] initWithData:jsonData encoding:NSUTF8StringEncoding];
  NSString *script = [NSString stringWithFormat:
      @"window.LiteLLMCodeEditor && window.LiteLLMCodeEditor.receive(%@);", json];
  [_webView evaluateJavaScript:script completionHandler:nil];
}

- (void)emitEditorError:(NSString *)message
{
  if (!_eventEmitter) {
    return;
  }
  LiteLLMAppKitCodeWebViewEventEmitter::OnEditorError event{StdStringFromString(message)};
  std::static_pointer_cast<const LiteLLMAppKitCodeWebViewEventEmitter>(_eventEmitter)->onEditorError(event);
}

- (void)prepareForRecycle
{
  [super prepareForRecycle];
  static const auto defaultProps = std::make_shared<const LiteLLMAppKitCodeWebViewProps>();
  _props = defaultProps;
  _editorReady = NO;
  _pendingSync = NO;
  _editorStateGeneration = 0;
  _htmlStateGeneration = 0;
  _pageRecoveryAttempts = 0;
  _lastEditorText = nil;
  [_webView stopLoading];
  _activeNavigation = [_webView loadHTMLString:@"" baseURL:nil];
}

- (void)invalidate
{
  [_webView stopLoading];
  _webView.navigationDelegate = nil;
  [_webView.configuration.userContentController removeScriptMessageHandlerForName:@"litellmCodeEditor"];
  _messageHandler.target = nil;
  _activeNavigation = nil;
  _lastEditorText = nil;
  [super invalidate];
}

- (NSView *)accessibilityElement
{
  return _webView;
}

@end

Class<RCTComponentViewProtocol> LiteLLMAppKitCodeWebViewCls(void)
{
  return LiteLLMAppKitCodeWebViewComponentView.class;
}


@interface LiteLLMAppKitPersistentScrollIndicatorComponentView ()
    <RCTLiteLLMAppKitPersistentScrollIndicatorViewProtocol>
@end

@implementation LiteLLMAppKitPersistentScrollIndicatorComponentView {
  __weak NSScrollView *_managedScrollView;
  BOOL _enabled;
}

+ (ComponentDescriptorProvider)componentDescriptorProvider
{
  return concreteComponentDescriptorProvider<LiteLLMAppKitPersistentScrollIndicatorComponentDescriptor>();
}

- (instancetype)initWithFrame:(CGRect)frame
{
  if (self = [super initWithFrame:frame]) {
    static const auto defaultProps =
        std::make_shared<const LiteLLMAppKitPersistentScrollIndicatorProps>();
    _props = defaultProps;
    _enabled = YES;
    self.accessibilityElement = NO;
  }
  return self;
}
- (NSScrollView *)nearestScrollView
{
  for (NSView *view = self.superview; view != nil; view = view.superview) {
    if ([view isKindOfClass:NSScrollView.class]) {
      return (NSScrollView *)view;
    }
  }
  return nil;
}

- (void)restoreManagedScrollView
{
  NSScrollView *scrollView = _managedScrollView;
  if (scrollView == nil) {
    return;
  }
  scrollView.scrollerStyle = NSScrollerStyleOverlay;
  scrollView.autohidesScrollers = YES;
  [scrollView tile];
  _managedScrollView = nil;
}

- (void)applyPersistentScrollIndicator
{
  NSScrollView *scrollView = _enabled ? [self nearestScrollView] : nil;
  if (_managedScrollView != scrollView) {
    [self restoreManagedScrollView];
    _managedScrollView = scrollView;
  }
  if (scrollView == nil) {
    return;
  }
  // The pane keeps a scroller only while its content actually overflows: the
  // overlay scroller AppKit shows in the fitting case fades out after a scroll.
  // An overflowing pane keeps the app's translucent capsule scroller instead,
  // floated over the content so it reserves no gutter - a legacy bar took 16 pt
  // of the pane width and clipped the right frame border of the full-width
  // tables inside it.
  NSView *documentView = scrollView.documentView;
  const BOOL overflows = documentView != nil &&
      NSHeight(documentView.frame) > NSHeight(scrollView.contentView.bounds) + 0.5;
  const NSScrollerStyle scrollerStyle = overflows ? NSScrollerStyleLegacy : NSScrollerStyleOverlay;
  const BOOL autohidesScrollers = !overflows;
  const BOOL chromeChanged =
      scrollView.scrollerStyle != scrollerStyle || scrollView.autohidesScrollers != autohidesScrollers;
  if (chromeChanged) {
    scrollView.scrollerStyle = scrollerStyle;
    scrollView.autohidesScrollers = autohidesScrollers;
    [scrollView tile];
  }
  if (!overflows) {
    return;
  }
  if (!scrollView.hasVerticalScroller) {
    scrollView.hasVerticalScroller = YES;
    [scrollView tile];
  }
  InstallPersistentScrollers(scrollView, NO, YES);
}

- (void)updateProps:(const Props::Shared &)props oldProps:(const Props::Shared &)oldProps
{
  const auto &newViewProps =
      *std::static_pointer_cast<const LiteLLMAppKitPersistentScrollIndicatorProps>(props);
  _enabled = newViewProps.enabled;
  [super updateProps:props oldProps:oldProps];
  [self applyPersistentScrollIndicator];
}

- (void)viewDidMoveToSuperview
{
  [super viewDidMoveToSuperview];
  [self applyPersistentScrollIndicator];
  __weak LiteLLMAppKitPersistentScrollIndicatorComponentView *weakSelf = self;
  dispatch_async(dispatch_get_main_queue(), ^{
    [weakSelf applyPersistentScrollIndicator];
  });
}

- (void)viewDidMoveToWindow
{
  [super viewDidMoveToWindow];
  [self applyPersistentScrollIndicator];
}

- (void)layout
{
  [super layout];
  [self applyPersistentScrollIndicator];
}

- (void)prepareForRecycle
{
  [self restoreManagedScrollView];
  [super prepareForRecycle];
  static const auto defaultProps =
      std::make_shared<const LiteLLMAppKitPersistentScrollIndicatorProps>();
  _props = defaultProps;
  _enabled = YES;
}

- (void)invalidate
{
  [self restoreManagedScrollView];
  [super invalidate];
}

@end

Class<RCTComponentViewProtocol> LiteLLMAppKitPersistentScrollIndicatorCls(void)
{
  return LiteLLMAppKitPersistentScrollIndicatorComponentView.class;
}


// The app's one busy wheel, as a React control.
//
// Every wait the app reports draws `AppKitBusySpinner.frames` — the busy button,
// the provider wizard's model step, the 分组管理 sheet beside 密钥 — so a
// standalone spinner must draw that same wheel rather than a second one from
// another framework: `ActivityIndicator` renders AppKit's system progress
// indicator, whose spokes, weight, and fade differ from the app's, and sizing
// it into the app's 12 pt slot clipped the leading spokes as well.
//
// The frames are template images, so the wheel inherits whatever ink the row
// draws beside it; the step timer is the only state this view owns.
@interface LiteLLMAppKitBusySpinnerComponentView ()
    <RCTLiteLLMAppKitBusySpinnerViewProtocol>
@end

@implementation LiteLLMAppKitBusySpinnerComponentView {
  NSImageView *_wheel;
  NSTimer *_stepTimer;
  NSInteger _step;
  BOOL _running;
}

+ (ComponentDescriptorProvider)componentDescriptorProvider
{
  return concreteComponentDescriptorProvider<LiteLLMAppKitBusySpinnerComponentDescriptor>();
}

- (instancetype)initWithFrame:(CGRect)frame
{
  if (self = [super initWithFrame:frame]) {
    static const auto defaultProps =
        std::make_shared<const LiteLLMAppKitBusySpinnerProps>();
    _props = defaultProps;
    _running = YES;
    _wheel = [[NSImageView alloc] initWithFrame:NSMakeRect(0, 0, AppKitBusySpinner.size, AppKitBusySpinner.size)];
    _wheel.imageScaling = NSImageScaleNone;
    _wheel.image = AppKitBusySpinner.frames.firstObject;
    [self addSubview:_wheel];
    self.accessibilityRole = NSAccessibilityImageRole;
  }
  return self;
}

// The wheel keeps the size the caller reserved for it and centres itself there:
// a spinner's frame is a slot, never a stretched image.
- (void)layout
{
  [super layout];
  const CGFloat side = AppKitBusySpinner.size;
  _wheel.frame = NSMakeRect(
      (NSWidth(self.bounds) - side) / 2,
      (NSHeight(self.bounds) - side) / 2,
      side,
      side);
}

- (void)viewDidMoveToWindow
{
  [super viewDidMoveToWindow];
  [self applyRunning];
}

- (void)updateProps:(const Props::Shared &)props oldProps:(const Props::Shared &)oldProps
{
  const auto &newViewProps =
      *std::static_pointer_cast<const LiteLLMAppKitBusySpinnerProps>(props);
  _running = newViewProps.running;
  const std::string label = newViewProps.accessibilityLabel;
  self.accessibilityLabel = label.empty()
      ? nil
      : [NSString stringWithUTF8String:label.c_str()];
  [super updateProps:props oldProps:oldProps];
  [self applyRunning];
}

- (void)applyRunning
{
  if (!_running) {
    [_stepTimer invalidate];
    _stepTimer = nil;
    _wheel.image = AppKitBusySpinner.frames.firstObject;
    return;
  }
  if (self.window == nil) {
    // A detached wheel draws nothing; viewDidMoveToWindow starts the timer
    // again once the view is attached.
    [_stepTimer invalidate];
    _stepTimer = nil;
    return;
  }
  if (_stepTimer != nil || AppKitBusySpinner.frames.count == 0) return;
  __weak LiteLLMAppKitBusySpinnerComponentView *weakSelf = self;
  _stepTimer = [NSTimer timerWithTimeInterval:AppKitBusySpinner.stepInterval
                                      repeats:YES
                                        block:^(NSTimer *timer) {
    [weakSelf advanceStep];
  }];
  // A modal run loop must not stop the wheel: the busy button registers its
  // timer in the same common modes.
  [[NSRunLoop mainRunLoop] addTimer:_stepTimer forMode:NSRunLoopCommonModes];
}

- (void)advanceStep
{
  const NSUInteger count = AppKitBusySpinner.frames.count;
  if (count == 0) return;
  _step = (_step + 1) % (NSInteger)count;
  _wheel.image = AppKitBusySpinner.frames[(NSUInteger)_step];
}

- (void)prepareForRecycle
{
  [_stepTimer invalidate];
  _stepTimer = nil;
  [super prepareForRecycle];
  static const auto defaultProps =
      std::make_shared<const LiteLLMAppKitBusySpinnerProps>();
  _props = defaultProps;
  _running = YES;
  _step = 0;
  _wheel.image = AppKitBusySpinner.frames.firstObject;
}

- (void)invalidate
{
  [_stepTimer invalidate];
  _stepTimer = nil;
  [super invalidate];
}

@end

Class<RCTComponentViewProtocol> LiteLLMAppKitBusySpinnerCls(void)
{
  return LiteLLMAppKitBusySpinnerComponentView.class;
}

static BOOL IsDirectApiKey(NSString *domain, NSString *field, NSString *target)
{
  return target.length > 0 && [field isEqualToString:@"direct_api_key"] &&
      ([domain isEqualToString:@"codex"] || [domain isEqualToString:@"claude"]);
}

@interface LiteLLMAppKitSecureTextInputComponentView () <NSTextFieldDelegate, NSTextViewDelegate, RCTLiteLLMAppKitSecureTextInputViewProtocol>
- (NSView *)activeControl;
- (NSString *)activeText;
- (void)setActiveText:(NSString *)value;
- (void)setActiveEnabled:(BOOL)enabled editable:(BOOL)editable selectable:(BOOL)selectable;
- (BOOL)isPlainTextAutoCommitField;
- (void)endActiveEditingOnLineField:(NSTextField *)field;
- (void)stageCurrentSecretForRequest:(NSInteger)commitRequest;
- (void)loadPlainTextSecretForGeneration:(NSUInteger)generation;
- (void)readPlainTextSecretForGeneration:(NSUInteger)generation attempt:(NSInteger)attempt;
@end

@implementation LiteLLMAppKitSecureTextInputComponentView {
  LiteLLMTabSecureTextField *_field;
  LiteLLMTabTextField *_plainField;
  NSScrollView *_scrollView;
  LiteLLMTabTextView *_multilineField;
  LiteLLMAppKitControlHostView *_host;
  NSString *_domain;
  NSString *_secretField;
  NSString *_target;
  NSString *_label;
  NSInteger _lastCommitRequest;
  NSInteger _lastResetRequest;
  NSInteger _lastRevision;
  BOOL _lastPresent;
  NSString *_lastStatus;
  NSString *_lastError;
  NSUInteger _generation;
  BOOL _stageInFlight;
  BOOL _autoCommit;
  BOOL _plainText;
  BOOL _readablePlainText;
  BOOL _secretDirty;
  BOOL _synchronizingField;
  NSString *_lastSyncedPlainText;
  // The click that ends editing at a blank spot or a heading; see
  // LiteLLMInstallOutsideClickMonitor.
  id _outsideClickMonitor;
}

- (void)endActiveEditingOnLineField:(NSTextField *)field
{
  // NSTextField keeps the edited value in its field editor until the responder
  // changes; commit that value before Core reads the plain-text secret.
  if (field == nil) return;
  NSWindow *window = field.window;
  NSText *editor = field.currentEditor;
  if (window == nil || editor == nil) return;
  NSString *text = editor.string;
  if ([window makeFirstResponder:nil]) {
    field.stringValue = text;
  }
}

+ (ComponentDescriptorProvider)componentDescriptorProvider
{
  return concreteComponentDescriptorProvider<LiteLLMAppKitSecureTextInputComponentDescriptor>();
}

- (instancetype)initWithFrame:(CGRect)frame
{
  if (self = [super initWithFrame:frame]) {
    static const auto defaultProps = std::make_shared<const LiteLLMAppKitSecureTextInputProps>();
    _props = defaultProps;
    _field = [[LiteLLMTabSecureTextField alloc] initWithFrame:NSZeroRect];
    _field.identifier = LiteLLMTabStopIdentifier;
    _field.delegate = self;
    _field.target = self;
    _field.action = @selector(submitSecret:);
    _field.bezelStyle = NSTextFieldRoundedBezel;
    _field.font = [NSFont systemFontOfSize:LiteLLMUIFontSize];
    ConfigureSingleLineTextField(_field);
    _plainField = [[LiteLLMTabTextField alloc] initWithFrame:NSZeroRect];
    _plainField.identifier = LiteLLMTabStopIdentifier;
    _plainField.delegate = self;
    _plainField.target = self;
    _plainField.action = @selector(submitSecret:);
    _plainField.bezelStyle = NSTextFieldRoundedBezel;
    _plainField.font = [NSFont systemFontOfSize:LiteLLMUIFontSize];
    ConfigureSingleLineTextField(_plainField);
    _multilineField = [[LiteLLMTabTextView alloc] initWithFrame:NSZeroRect];
    _multilineField.identifier = LiteLLMTabStopIdentifier;
    _multilineField.delegate = self;
    _multilineField.font = [NSFont systemFontOfSize:LiteLLMUIFontSize];
    _multilineField.usesFindPanel = YES;
    _multilineField.richText = NO;
    _multilineField.allowsUndo = YES;
    _multilineField.verticallyResizable = YES;
    _multilineField.horizontallyResizable = YES;
    _multilineField.textContainer.containerSize = NSMakeSize(CGFLOAT_MAX, CGFLOAT_MAX);
    _multilineField.textContainer.widthTracksTextView = YES;
    _multilineField.textContainerInset = NSMakeSize(5, 4);
    _scrollView = [[LiteLLMTextFieldScrollView alloc] initWithFrame:NSZeroRect];
    _scrollView.borderType = NSBezelBorder;
    _scrollView.hasVerticalScroller = YES;
    _scrollView.autohidesScrollers = YES;
    _scrollView.documentView = _multilineField;
    _host = [[LiteLLMAppKitControlHostView alloc] initWithFrame:NSZeroRect];
    // Match ordinary text fields: preserve the native bezel height and center
    // it inside the shared compact form row.
    _host.fillsHeight = NO;
    _host.control = _field;
    self.contentView = _host;
    _domain = @"";
    _secretField = @"";
    _target = @"";
    _label = @"";
    _lastStatus = @"";
    _lastError = @"";
    _lastSyncedPlainText = @"";
    _readablePlainText = NO;
  }
  return self;
}

- (void)updateProps:(const Props::Shared &)props oldProps:(const Props::Shared &)oldProps
{
  const auto &oldViewProps = *std::static_pointer_cast<const LiteLLMAppKitSecureTextInputProps>(_props);
  const auto &newViewProps = *std::static_pointer_cast<const LiteLLMAppKitSecureTextInputProps>(props);
  NSString *domain = StringFromStdString(newViewProps.domain);
  NSString *field = StringFromStdString(newViewProps.field);
  NSString *target = StringFromStdString(newViewProps.target);
  NSString *label = StringFromStdString(newViewProps.label);
  const BOOL isMultiline = newViewProps.multiline;
  NSView *activeControl = isMultiline ? _scrollView : (newViewProps.plainText ? _plainField : _field);
  const BOOL activeControlChanged = _host.control != activeControl;
  const BOOL directApi = newViewProps.plainText && IsDirectApiKey(domain, field, target);
  const BOOL canReadPlainText = directApi || (newViewProps.plainText && (newViewProps.autoCommit || newViewProps.disabled));
  const BOOL visibleChanged = _readablePlainText != canReadPlainText;
  _readablePlainText = canReadPlainText;
  const BOOL resetReadable = newViewProps.resetRequest != oldViewProps.resetRequest &&
      newViewProps.resetRequest != _lastResetRequest;
  if (_host.control != activeControl) {
    _field.liteLLMShowsFocusBorder = NO;
    _plainField.liteLLMShowsFocusBorder = NO;
    _host.control = activeControl;
  }
  _host.fillsHeight = isMultiline;
  BOOL identityChanged = ![_domain isEqualToString:domain] || ![_secretField isEqualToString:field] ||
      ![_target isEqualToString:target];
  if (identityChanged) {
    _generation += 1;
    _stageInFlight = NO;
    _secretDirty = NO;
    _domain = domain;
    _secretField = field;
    _target = target;
    _synchronizingField = YES;
    _field.stringValue = @"";
    _plainField.stringValue = @"";
    _multilineField.string = @"";
    _synchronizingField = NO;
    _lastRevision = 0;
    _lastPresent = NO;
    _lastStatus = @"ready";
    _lastError = @"";
    _lastSyncedPlainText = @"";
  }
  _autoCommit = newViewProps.autoCommit;
  _plainText = newViewProps.plainText;
  _label = label;
  _field.placeholderString = StringFromStdString(newViewProps.placeholder);
  _plainField.placeholderString = StringFromStdString(newViewProps.placeholder);
  _field.accessibilityLabel = label;
  _plainField.accessibilityLabel = label;
  _multilineField.accessibilityLabel = label;
  const BOOL readOnlyPlainText = newViewProps.plainText && newViewProps.disabled;
  [self setActiveEnabled:(readOnlyPlainText || !newViewProps.disabled) && !_stageInFlight
                 editable:!readOnlyPlainText
               selectable:readOnlyPlainText || !newViewProps.disabled];

  if (newViewProps.resetRequest != oldViewProps.resetRequest &&
      newViewProps.resetRequest != _lastResetRequest) {
    _lastResetRequest = newViewProps.resetRequest;
    // The pane uses a reset to re-read a value that changed underneath it, so
    // the remembered copy goes with it.
    LiteLLMForgetPlainText(_domain, _secretField, _target);
    if (directApi) _generation += 1;
    _synchronizingField = YES;
    _field.stringValue = @"";
    _plainField.stringValue = @"";
    _multilineField.string = @"";
    _synchronizingField = NO;
    _secretDirty = NO;
    _lastSyncedPlainText = @"";
    if (!_stageInFlight) [self emitRevision:_lastRevision present:_lastPresent status:@"ready" error:@"" commitRequest:_lastCommitRequest];
  }
  if (newViewProps.commitRequest != oldViewProps.commitRequest &&
      newViewProps.commitRequest != _lastCommitRequest) {
    [self stageCurrentSecretForRequest:newViewProps.commitRequest];
  }
  const BOOL readablePlainText = !isMultiline && canReadPlainText;
  // A direct API URL/auth change intentionally clears the editable key. Core
  // still holds the old connection until Save, so reading here would put the
  // old key straight back into the field.
  if ((identityChanged || activeControlChanged || visibleChanged || resetReadable) && readablePlainText &&
      !(directApi && resetReadable)) {
    [self loadPlainTextSecretForGeneration:_generation];
  }
  [_host setNeedsLayout:YES];
  [super updateProps:props oldProps:oldProps];
}

- (void)updateEventEmitter:(const EventEmitter::Shared &)eventEmitter
{
  [super updateEventEmitter:eventEmitter];
  if (_lastStatus.length > 0) {
    [self emitRevision:_lastRevision present:_lastPresent status:_lastStatus error:_lastError commitRequest:_lastCommitRequest];
  }
}

- (void)stageCurrentSecretForRequest:(NSInteger)commitRequest
{
  if (_stageInFlight) return;
  const BOOL directApi = _plainText && IsDirectApiKey(_domain, _secretField, _target);
  NSString *value = [(directApi ? (_plainField.currentEditor.string ?: [self activeText]) : [self activeText]) copy];
  const BOOL rememberPlainText = [self isPlainTextAutoCommitField];
  const BOOL preservePlainText = rememberPlainText || directApi;
  if (value.length == 0 && !preservePlainText) {
    _lastCommitRequest = MAX(_lastCommitRequest, commitRequest);
    [self emitRevision:_lastRevision present:_lastPresent status:@"ready" error:@"" commitRequest:_lastCommitRequest];
    return;
  }
  if (_domain.length == 0 || _secretField.length == 0 || value.length > 16 * 1024) {
    _synchronizingField = YES;
    _field.stringValue = @"";
    _plainField.stringValue = @"";
    _multilineField.string = @"";
    _synchronizingField = NO;
    _lastCommitRequest = MAX(_lastCommitRequest, commitRequest);
    [self emitRevision:_lastRevision present:_lastPresent status:@"error" error:@"invalid_secret" commitRequest:_lastCommitRequest];
    return;
  }

  _stageInFlight = YES;
  [self setActiveEnabled:NO editable:NO selectable:NO];
  _lastCommitRequest = MAX(_lastCommitRequest, commitRequest);
  const NSUInteger generation = _generation;
  NSString *domain = [_domain copy];
  NSString *field = [_secretField copy];
  NSString *target = [_target copy];
  [self.window makeFirstResponder:nil];
  NSString *secret = value;
  if (!preservePlainText) {
    _synchronizingField = YES;
    _field.stringValue = @"";
    _plainField.stringValue = @"";
    _multilineField.string = @"";
    _synchronizingField = NO;
  }
  _secretDirty = NO;
  [self emitRevision:_lastRevision present:_lastPresent status:@"saving" error:@"" commitRequest:_lastCommitRequest];
  __weak LiteLLMAppKitSecureTextInputComponentView *weakSelf = self;
  [CoreIPCBridge.shared stageSecretForDomain:domain
                                        field:field
                                       target:(target.length > 0 ? target : nil)
                                       value:secret
                                  completion:^(NSNumber *_Nullable revision, NSNumber *_Nullable present, NSString *_Nullable error) {
    LiteLLMAppKitSecureTextInputComponentView *strongSelf = weakSelf;
    if (strongSelf == nil || generation != strongSelf->_generation) return;
    strongSelf->_stageInFlight = NO;
    const auto &viewProps = *std::static_pointer_cast<const LiteLLMAppKitSecureTextInputProps>(strongSelf->_props);
    const BOOL readOnlyPlainText = viewProps.plainText && viewProps.disabled;
    [strongSelf setActiveEnabled:readOnlyPlainText || !viewProps.disabled
                         editable:!readOnlyPlainText
                       selectable:readOnlyPlainText || !viewProps.disabled];
    if (error.length > 0 || revision == nil || present == nil) {
      strongSelf->_secretDirty = preservePlainText;
      [strongSelf emitRevision:strongSelf->_lastRevision present:strongSelf->_lastPresent status:@"error" error:@"stage_failed" commitRequest:strongSelf->_lastCommitRequest];
      return;
    }
    if (preservePlainText) {
      strongSelf->_lastSyncedPlainText = [secret copy];
      // What the user staged is what this field now holds, so the next read
      // shows it instead of the value it replaced.
      if (rememberPlainText) LiteLLMRememberPlainText(domain, field, target, secret);
    }
    [strongSelf emitRevision:revision.integerValue present:present.boolValue status:@"saved" error:@"" commitRequest:strongSelf->_lastCommitRequest];
  }];
}

- (void)loadPlainTextSecretForGeneration:(NSUInteger)generation
{
  NSString *domain = [_domain copy];
  NSString *field = [_secretField copy];
  NSString *target = [_target copy];
  [self endEditingForPlainTextRead];
  // A value this process already read is shown at once: the field never
  // returns to its loading hint for a key the app already knows.
  NSString *memoized = LiteLLMPlainTextSecretMemo()[LiteLLMPlainTextMemoKey(domain, field, target)];
  if (memoized.length > 0) {
    _synchronizingField = YES;
    [self setActiveText:memoized];
    _lastSyncedPlainText = [memoized copy];
    _synchronizingField = NO;
    _secretDirty = NO;
    [self emitRevision:_lastRevision present:_lastPresent status:@"ready" error:@"" commitRequest:_lastCommitRequest];
    return;
  }
  [self readPlainTextSecretForGeneration:generation attempt:0];
}

// A read that could not answer leaves the field on its loading hint with
// nothing to ask again: the pane opens within a second of a launch, when Core
// may still be starting, and a host read that fails then would keep the saved
// key hidden for as long as the field is on screen.  Ask again a bounded number
// of times instead, keeping the new value and the final failure as the only
// things it reports.
static const NSInteger kPlainTextSecretReadAttempts = 12;
static const NSTimeInterval kPlainTextSecretReadRetrySeconds = 0.5;

- (void)readPlainTextSecretForGeneration:(NSUInteger)generation attempt:(NSInteger)attempt
{
  NSString *domain = [_domain copy];
  NSString *field = [_secretField copy];
  NSString *target = [_target copy];
  __weak LiteLLMAppKitSecureTextInputComponentView *weakSelf = self;
  [CoreIPCBridge.shared readPlainTextSecretForDomain:domain
                                               field:field
                                              target:(target.length > 0 ? target : nil)
                                          completion:^(NSString *_Nullable value, NSString *_Nullable error) {
    LiteLLMAppKitSecureTextInputComponentView *strongSelf = weakSelf;
    if (strongSelf == nil || generation != strongSelf->_generation ||
        !strongSelf->_readablePlainText ||
        strongSelf->_secretDirty ||
        ![strongSelf->_domain isEqualToString:domain] ||
        ![strongSelf->_secretField isEqualToString:field] ||
        ![strongSelf->_target isEqualToString:target]) return;
    if (error.length > 0 || value == nil) {
      if (attempt + 1 < kPlainTextSecretReadAttempts) {
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(kPlainTextSecretReadRetrySeconds * NSEC_PER_SEC)), dispatch_get_main_queue(), ^{
          LiteLLMAppKitSecureTextInputComponentView *retrySelf = weakSelf;
          if (retrySelf == nil || generation != retrySelf->_generation) return;
          [retrySelf readPlainTextSecretForGeneration:generation attempt:attempt + 1];
        });
        return;
      }
      [strongSelf emitRevision:strongSelf->_lastRevision present:strongSelf->_lastPresent status:@"error" error:@"read_failed" commitRequest:strongSelf->_lastCommitRequest];
      return;
    }
    if (!IsDirectApiKey(domain, field, target)) LiteLLMRememberPlainText(domain, field, target, value);
    strongSelf->_synchronizingField = YES;
    [strongSelf setActiveText:value];
    strongSelf->_lastSyncedPlainText = [value copy];
    strongSelf->_synchronizingField = NO;
    strongSelf->_secretDirty = NO;
    [strongSelf emitRevision:strongSelf->_lastRevision present:value.length > 0 status:@"ready" error:@"" commitRequest:strongSelf->_lastCommitRequest];
  }];
}

- (void)endEditingForPlainTextRead
{
  [self endActiveEditingOnLineField:_plainField];
}

- (void)submitSecret:(__unused id)sender
{
  if (!_autoCommit || !_secretDirty) return;
  [self stageCurrentSecretForRequest:_lastCommitRequest + 1];
}

- (void)controlTextDidChange:(NSNotification *)notification
{
  if (_synchronizingField || notification.object != [self activeControl]) return;
  if ([self isPlainTextAutoCommitField] && [_lastSyncedPlainText isEqualToString:[self activeText]]) {
    _secretDirty = NO;
    return;
  }
  _secretDirty = YES;
  [self emitRevision:_lastRevision present:_lastPresent status:@"dirty" error:@"" commitRequest:_lastCommitRequest];
}

- (void)controlTextDidBeginEditing:(__unused NSNotification *)notification
{
  [self beginOutsideClickMonitor];
}

- (void)textDidBeginEditing:(NSNotification *)notification
{
  if (notification.object == _multilineField) {
    [self beginOutsideClickMonitor];
  }
}

- (void)beginOutsideClickMonitor
{
  [self endOutsideClickMonitor];
  _outsideClickMonitor = LiteLLMInstallOutsideClickMonitor(self);
}

- (void)endOutsideClickMonitor
{
  if (_outsideClickMonitor == nil) {
    return;
  }
  [NSEvent removeMonitor:_outsideClickMonitor];
  _outsideClickMonitor = nil;
}

- (void)controlTextDidEndEditing:(NSNotification *)notification
{
  [self endOutsideClickMonitor];
  if (notification.object == _field) {
    _field.liteLLMShowsFocusBorder = NO;
  } else if (notification.object == _plainField) {
    _plainField.liteLLMShowsFocusBorder = NO;
  }
  if (_synchronizingField || notification.object != [self activeControl] || !_autoCommit || !_secretDirty) return;
  [self stageCurrentSecretForRequest:_lastCommitRequest + 1];
}

- (void)textDidChange:(NSNotification *)notification
{
  if (_synchronizingField || notification.object != _multilineField || _host.control != _scrollView) return;
  if ([self isPlainTextAutoCommitField] && [_lastSyncedPlainText isEqualToString:[self activeText]]) {
    _secretDirty = NO;
    return;
  }
  _secretDirty = YES;
  [self emitRevision:_lastRevision present:_lastPresent status:@"dirty" error:@"" commitRequest:_lastCommitRequest];
}

- (void)textDidEndEditing:(NSNotification *)notification
{
  if (notification.object == _multilineField) {
    [self endOutsideClickMonitor];
  }
  if (_synchronizingField || notification.object != _multilineField || _host.control != _scrollView ||
      !_autoCommit || !_secretDirty) return;
  [self stageCurrentSecretForRequest:_lastCommitRequest + 1];
}

- (BOOL)control:(__unused NSControl *)control
       textView:(__unused NSTextView *)textView
doCommandBySelector:(SEL)commandSelector
{
  return HandleLiteLLMTabCommand([self activeControl], commandSelector);
}

- (BOOL)textView:(NSTextView *)textView doCommandBySelector:(SEL)commandSelector
{
  return textView == _multilineField && HandleLiteLLMTabCommand(textView, commandSelector);
}

- (void)emitRevision:(NSInteger)revision present:(BOOL)present status:(NSString *)status error:(NSString *)error commitRequest:(NSInteger)commitRequest
{
  _lastRevision = MIN(MAX(0, revision), INT32_MAX);
  _lastPresent = present;
  _lastStatus = [status copy];
  _lastError = [error copy];
  _lastCommitRequest = MIN(MAX(0, commitRequest), INT32_MAX);
  if (!_eventEmitter) return;
  LiteLLMAppKitSecureTextInputEventEmitter::OnSecretState event{
      static_cast<int>(_lastRevision), static_cast<bool>(_lastPresent), StdStringFromString(_lastStatus),
      StdStringFromString(_lastError), static_cast<int>(_lastCommitRequest)};
  std::static_pointer_cast<const LiteLLMAppKitSecureTextInputEventEmitter>(_eventEmitter)->onSecretState(event);
}

- (void)prepareForRecycle
{
  [super prepareForRecycle];
  static const auto defaultProps = std::make_shared<const LiteLLMAppKitSecureTextInputProps>();
  _props = defaultProps;
  _generation += 1;
  _stageInFlight = NO;
  _autoCommit = NO;
  _plainText = NO;
  _secretDirty = NO;
  _synchronizingField = YES;
  _field.stringValue = @"";
  _plainField.stringValue = @"";
  _multilineField.string = @"";
  _synchronizingField = NO;
  _host.control = _field;
  _host.fillsHeight = NO;
  _field.placeholderString = nil;
  _plainField.placeholderString = nil;
  _field.enabled = YES;
  _plainField.enabled = YES;
  _field.liteLLMShowsFocusBorder = NO;
  _plainField.liteLLMShowsFocusBorder = NO;
  _field.editable = YES;
  _plainField.editable = YES;
  _field.selectable = YES;
  _plainField.selectable = YES;
  _multilineField.editable = YES;
  _multilineField.selectable = YES;
  _domain = @"";
  _secretField = @"";
  _target = @"";
  _lastSyncedPlainText = @"";
  _lastStatus = @"";
  _lastError = @"";
}

- (void)invalidate
{
  [self endOutsideClickMonitor];
  _generation += 1;
  _secretDirty = NO;
  _lastSyncedPlainText = @"";
  _field.stringValue = @"";
  _plainField.stringValue = @"";
  _field.liteLLMShowsFocusBorder = NO;
  _plainField.liteLLMShowsFocusBorder = NO;
  _multilineField.string = @"";
  _multilineField.delegate = nil;
  [super invalidate];
}

- (NSView *)activeControl
{
  return _host.control ?: _field;
}

- (NSString *)activeText
{
  return _host.control == _scrollView ? _multilineField.string : ((NSTextField *)[self activeControl]).stringValue;
}

- (void)setActiveText:(NSString *)value
{
  if (_host.control == _scrollView) {
    _multilineField.string = value;
    return;
  }
  ((NSTextField *)[self activeControl]).stringValue = value;
}

- (void)setActiveEnabled:(BOOL)enabled editable:(BOOL)editable selectable:(BOOL)selectable
{
  const BOOL multilineActive = _host.control == _scrollView;
  const BOOL secureActive = _host.control == _field;
  const BOOL plainActive = _host.control == _plainField;
  _field.enabled = secureActive && enabled;
  _field.editable = secureActive && editable;
  _field.selectable = secureActive && selectable;
  _plainField.enabled = plainActive && enabled;
  _plainField.editable = plainActive && editable;
  _plainField.selectable = plainActive && selectable;
  _multilineField.editable = multilineActive && editable;
  _multilineField.selectable = multilineActive && selectable;
}

- (BOOL)isPlainTextAutoCommitField
{
  if (!_plainText || !_autoCommit) return NO;
  if ([_domain isEqualToString:@"providers_models"] || [_domain isEqualToString:@"relay_accounts"]) {
    return [_secretField isEqualToString:@"api_key"] && _target.length > 0;
  }
  if ([_domain isEqualToString:@"codex"]) {
    return [_secretField isEqualToString:@"api_key"] && _target.length == 0;
  }
  if ([_domain isEqualToString:@"claude"]) {
    return (_target.length == 0 &&
        ([_secretField isEqualToString:@"deployment_token"] || [_secretField isEqualToString:@"desktop_gateway_api_key"]));
  }
  // The same three runtime settings ``updateProps`` reads in the clear
  // (``readablePlainText``).  Naming only the first here made a save of the
  // proxy key or the page key take the "not a plain-text field" path: the
  // field was blanked and the remembered value was left at the old key.
  return [_domain isEqualToString:@"runtime"] && [_secretField isEqualToString:@"setting"] &&
      ([_target isEqualToString:@"YOUNG_ROUTER_DSH_VISION_ROUTER_CONFIG_JSON"] ||
       [_target isEqualToString:@"YOUNG_ROUTER_MASTER_KEY"] ||
       [_target isEqualToString:@"YOUNG_ROUTER_WEB_PASSWORD"]);
}

- (NSView *)accessibilityElement
{
  return _host.control == _scrollView ? _multilineField : [self activeControl];
}

@end

Class<RCTComponentViewProtocol> LiteLLMAppKitSecureTextInputCls(void)
{
  return LiteLLMAppKitSecureTextInputComponentView.class;
}

@interface LiteLLMAppKitSplitHostView : NSSplitView
@property(nonatomic, assign) BOOL dividerEnabled;
@end

@implementation LiteLLMAppKitSplitHostView

- (void)mouseDown:(NSEvent *)event
{
  if (!self.dividerEnabled) {
    return;
  }
  [super mouseDown:event];
}

@end

@interface LiteLLMAppKitSplitViewComponentView () <NSSplitViewDelegate, RCTLiteLLMAppKitSplitViewViewProtocol>
@end

@implementation LiteLLMAppKitSplitViewComponentView {
  LiteLLMAppKitSplitHostView *_splitView;
  CGFloat _minimumPaneWidth;
  CGFloat _maximumPaneWidth;
  CGFloat _requestedPaneWidth;
  BOOL _paneOpen;
  BOOL _synchronizingDivider;
  BOOL _needsInitialPaneLayout;
  BOOL _pendingInitialPaneReplay;
  NSUInteger _paneReplayGeneration;
}

+ (ComponentDescriptorProvider)componentDescriptorProvider
{
  return concreteComponentDescriptorProvider<LiteLLMAppKitSplitViewComponentDescriptor>();
}

- (instancetype)initWithFrame:(CGRect)frame
{
  if (self = [super initWithFrame:frame]) {
    static const auto defaultProps = std::make_shared<const LiteLLMAppKitSplitViewProps>();
    _props = defaultProps;
    _splitView = [[LiteLLMAppKitSplitHostView alloc] initWithFrame:NSZeroRect];
    _splitView.arrangesAllSubviews = NO;
    _splitView.delegate = self;
    _splitView.dividerEnabled = YES;
    _splitView.dividerStyle = NSSplitViewDividerStyleThin;
    _splitView.vertical = YES;
    _needsInitialPaneLayout = YES;
    _paneReplayGeneration = 1;
    self.contentView = _splitView;
  }
  return self;
}

- (void)updateProps:(const Props::Shared &)props oldProps:(const Props::Shared &)oldProps
{
  const auto &newViewProps = *std::static_pointer_cast<const LiteLLMAppKitSplitViewProps>(props);
  _minimumPaneWidth = std::max<CGFloat>(0, static_cast<CGFloat>(newViewProps.minPaneWidth));
  _maximumPaneWidth = std::max<CGFloat>(_minimumPaneWidth, static_cast<CGFloat>(newViewProps.maxPaneWidth));
  _requestedPaneWidth = std::clamp(
      static_cast<CGFloat>(newViewProps.paneWidth), _minimumPaneWidth, _maximumPaneWidth);
  _paneOpen = newViewProps.paneOpen;
  _splitView.dividerEnabled = !newViewProps.disabled;
  [self applyRequestedPaneWidth];
  [super updateProps:props oldProps:oldProps];
}

- (void)mountChildComponentView:(RCTPlatformView<RCTComponentViewProtocol> *)childComponentView
                          index:(NSInteger)index
{
  if (_splitView.arrangedSubviews.count == 0) {
    _needsInitialPaneLayout = YES;
  }
  [_splitView insertArrangedSubview:childComponentView atIndex:index];
  // Mount-time constraint resolution chooses a provisional divider position.
  // Do not feed that implementation detail back through React before the
  // requested pane width has been applied.
  _synchronizingDivider = YES;
  [_splitView adjustSubviews];
  _synchronizingDivider = NO;
  [self applyRequestedPaneWidth];
  if (_splitView.arrangedSubviews.count == 2) {
    [self scheduleInitialPaneReplay];
  }
}

- (void)layout
{
  [super layout];
  if (!_needsInitialPaneLayout || _splitView.arrangedSubviews.count < 2 ||
      _splitView.bounds.size.width <= 0) {
    return;
  }
  _needsInitialPaneLayout = NO;
  // NSSplitView may choose an equal split while its children first acquire
  // their real frames. Reapply the React value once that layout has settled.
  [self applyRequestedPaneWidth];
}

- (void)updateLayoutMetrics:(const LayoutMetrics &)layoutMetrics
           oldLayoutMetrics:(const LayoutMetrics &)oldLayoutMetrics
{
  [super updateLayoutMetrics:layoutMetrics oldLayoutMetrics:oldLayoutMetrics];
  // Fabric owns the outer component frame, but NSSplitView owns the frames
  // of its arranged panes. Keep its content view in the new bounds and then
  // restore the controlled divider after Fabric has committed a resize.
  _splitView.frame = self.bounds;
  [self applyRequestedPaneWidth];
}

- (void)unmountChildComponentView:(RCTPlatformView<RCTComponentViewProtocol> *)childComponentView
                            index:(__unused NSInteger)index
{
  _paneReplayGeneration += 1;
  _pendingInitialPaneReplay = NO;
  [_splitView removeArrangedSubview:childComponentView];
  [childComponentView removeFromSuperview];
  _synchronizingDivider = YES;
  [_splitView adjustSubviews];
  _synchronizingDivider = NO;
}

- (void)scheduleInitialPaneReplay
{
  if (_pendingInitialPaneReplay) {
    return;
  }
  _pendingInitialPaneReplay = YES;
  const NSUInteger generation = _paneReplayGeneration;
  __weak LiteLLMAppKitSplitViewComponentView *weakSelf = self;
  dispatch_async(dispatch_get_main_queue(), ^{
    LiteLLMAppKitSplitViewComponentView *strongSelf = weakSelf;
    if (strongSelf == nil || strongSelf->_paneReplayGeneration != generation) {
      return;
    }
    strongSelf->_pendingInitialPaneReplay = NO;
    if (strongSelf->_splitView.arrangedSubviews.count == 2) {
      // Fabric finishes attaching the child views after mountChildComponentView.
      // Replay the controlled divider on the next main-loop turn, once that
      // AppKit layout pass has settled.
      [strongSelf applyRequestedPaneWidth];
    }
  });
}

- (void)applyRequestedPaneWidth
{
  if (_splitView.arrangedSubviews.count < 2) {
    return;
  }
  _synchronizingDivider = YES;
  NSView *leadingPane = _splitView.arrangedSubviews.firstObject;
  leadingPane.hidden = !_paneOpen;
  if (_paneOpen) {
    [_splitView setPosition:_requestedPaneWidth ofDividerAtIndex:0];
  } else {
    [_splitView setPosition:0 ofDividerAtIndex:0];
  }
  _synchronizingDivider = NO;
}

- (CGFloat)splitView:(__unused NSSplitView *)splitView
    constrainMinCoordinate:(CGFloat)proposedMinimumPosition
           ofSubviewAt:(NSInteger)dividerIndex
{
  return dividerIndex == 0 ? std::max(proposedMinimumPosition, _minimumPaneWidth) : proposedMinimumPosition;
}

- (CGFloat)splitView:(__unused NSSplitView *)splitView
    constrainMaxCoordinate:(CGFloat)proposedMaximumPosition
           ofSubviewAt:(NSInteger)dividerIndex
{
  return dividerIndex == 0 ? std::min(proposedMaximumPosition, _maximumPaneWidth) : proposedMaximumPosition;
}

- (CGFloat)splitView:(__unused NSSplitView *)splitView
    constrainSplitPosition:(CGFloat)proposedPosition
           ofSubviewAt:(NSInteger)dividerIndex
{
  return dividerIndex == 0
      ? std::clamp(proposedPosition, _minimumPaneWidth, _maximumPaneWidth)
      : proposedPosition;
}

- (void)splitViewDidResizeSubviews:(NSNotification *)notification
{
  if (_synchronizingDivider || notification.object != _splitView || !_eventEmitter ||
      _splitView.arrangedSubviews.count < 2 ||
      ![notification.userInfo[@"NSSplitViewDividerIndex"] isKindOfClass:NSNumber.class]) {
    return;
  }
  const CGFloat width = _splitView.arrangedSubviews.firstObject.frame.size.width;
  LiteLLMAppKitSplitViewEventEmitter::OnPaneWidthChange event{static_cast<float>(width)};
  std::static_pointer_cast<const LiteLLMAppKitSplitViewEventEmitter>(_eventEmitter)->onPaneWidthChange(event);
}

- (void)splitView:(NSSplitView *)splitView resizeSubviewsWithOldSize:(NSSize)oldSize
{
  if (splitView != _splitView) {
    return;
  }
  _synchronizingDivider = YES;
  [splitView adjustSubviews];
  [self applyRequestedPaneWidth];
  _synchronizingDivider = NO;
}

@end

Class<RCTComponentViewProtocol> LiteLLMAppKitSplitViewCls(void)
{
  return LiteLLMAppKitSplitViewComponentView.class;
}

/**
 * The settings window is a full-height content window: the surface paints the
 * title band -- the sidebar's name and the pane's title on the window's
 * material -- and the transparent title bar above it is only the traffic
 * lights' row.  A press on the painted band landed on a leaf with no mouse
 * handling, so the window moved only from the AppKit title bar above it.
 *
 * The band is the window's chrome, so its press must not reach the surface's
 * gesture recognizer at all: a drag session started from `mouseDown:` swallows
 * the mouse-up the recognizer needs to finish the touch it started.  The window
 * therefore starts the drag (`YoungRouterRouteWindow` in AppDelegate.mm) after
 * finding this leaf under the press; the leaf itself only marks the band.
 */
@implementation LiteLLMWindowDragBandView
@end

BOOL LiteLLMViewIsWindowDragBand(NSView *view)
{
  return [view isKindOfClass:LiteLLMWindowDragBandView.class];
}

@implementation LiteLLMAppKitWindowDragComponentView {
  LiteLLMWindowDragBandView *_band;
}

+ (ComponentDescriptorProvider)componentDescriptorProvider
{
  return concreteComponentDescriptorProvider<LiteLLMAppKitWindowDragComponentDescriptor>();
}

- (instancetype)initWithFrame:(CGRect)frame
{
  if (self = [super initWithFrame:frame]) {
    static const auto defaultProps = std::make_shared<const LiteLLMAppKitWindowDragProps>();
    _props = defaultProps;
    _band = [[LiteLLMWindowDragBandView alloc] initWithFrame:self.bounds];
    _band.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
    [self addSubview:_band];
  }
  return self;
}

// The leaf is the band's surface, not a sized child: every layout pass makes it
// the component's whole box, so the press finds it at any header height.
- (void)layout
{
  [super layout];
  _band.frame = self.bounds;
}

@end
