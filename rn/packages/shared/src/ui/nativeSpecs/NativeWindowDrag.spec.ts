// Source of truth for the NativeWindowDragProps native component props.
// `rn/scripts/gen-native-specs.mjs` renders the platform spec files from this one;
// edit this file instead of the generated pair.

import { codegenNativeComponent } from "react-native";
import type { ViewProps } from "react-native";

export const APPKIT_COMPONENT_NAME = "LiteLLMAppKitWindowDrag";
export const PLATFORMS = ["macos"];

/**
 * A transparent leaf over the title band the React surface paints.
 *
 * It carries no state: the band's geometry is the layout's, and the behavior is
 * AppKit's -- the leaf starts the window's drag session from the press it
 * receives, which is the one job a title bar does that a painted band does not
 * get for free.
 */
export interface NativeWindowDragProps extends ViewProps {}
