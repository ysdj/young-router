#import <React/RCTViewComponentView.h>

NS_ASSUME_NONNULL_BEGIN

/// The leaf a full-height content window paints its title band with, and the
/// marker its window looks for under a press before the React surface sees the
/// event.  It draws nothing; the band it covers is already the surface's.
@interface LiteLLMWindowDragBandView : NSView
@end

/// Whether `view` is a painted title band's drag leaf.
BOOL LiteLLMViewIsWindowDragBand(NSView *_Nullable view);

@interface LiteLLMAppKitButtonComponentView : RCTViewComponentView
@end

@interface LiteLLMAppKitCheckboxComponentView : RCTViewComponentView
@end

@interface LiteLLMAppKitPickerComponentView : RCTViewComponentView
@end

@interface LiteLLMAppKitSegmentedControlComponentView : RCTViewComponentView
@end

@interface LiteLLMAppKitTextFieldComponentView : RCTViewComponentView
@end

@interface LiteLLMAppKitSwitchComponentView : RCTViewComponentView
@end

@interface LiteLLMAppKitSelectableRowComponentView : RCTViewComponentView
@end

@interface LiteLLMAppKitTableComponentView : RCTViewComponentView
@end

@interface LiteLLMAppKitTextEditorComponentView : RCTViewComponentView
@end

@interface LiteLLMAppKitCodeWebViewComponentView : RCTViewComponentView
@end

@interface LiteLLMAppKitPersistentScrollIndicatorComponentView : RCTViewComponentView
@end

/// The app's one busy wheel as a React control: draws `AppKitBusySpinner`'s
/// frames, so a standalone wait and the 分组管理 sheet spin alike.
@interface LiteLLMAppKitBusySpinnerComponentView : RCTViewComponentView
@end

@interface LiteLLMAppKitSecureTextInputComponentView : RCTViewComponentView
@end

@interface LiteLLMAppKitSplitViewComponentView : RCTViewComponentView
@end

/// The painted title band's drag handle.  The settings window's content starts
/// at the window's top edge, so the band under the transparent title bar is the
/// surface's own chrome and has no AppKit title bar to move the window.
@interface LiteLLMAppKitWindowDragComponentView : RCTViewComponentView
@end

NS_ASSUME_NONNULL_END
