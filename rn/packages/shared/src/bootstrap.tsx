import React, { useEffect, useState } from "react";
import { AppRegistry } from "react-native";
import { canonicalWindowRoute, CHILD_ROUTES, DESKTOP_ROUTES, isSettingsPaneRoute, LOG_TABS } from "./routes";
import { YoungRouterApp } from "./ui/YoungRouterApp";
import { RenderFaultBoundary } from "./ui/renderFaultBoundary";
import type { AppRoute, IpcClient, LogTab, NativeLeafAdapter } from "./types";

export interface DesktopHostDependencies {
  ipc: IpcClient;
  native: NativeLeafAdapter;
  translate: (key: string, values?: Record<string, string | number>) => string;
  subscribeNativeAction?: (listener: (action: string) => void) => () => void;
}

export function registerYoungRouter(componentName: string, dependencies: DesktopHostDependencies): void {
  AppRegistry.registerComponent(componentName, () => function DesktopHost(props: { initialRoute?: AppRoute; initialLogTab?: LogTab; initialFileTarget?: string; initialRouteNoteTarget?: string; isPrimaryHost?: boolean; isWindowManagerHost?: boolean }): React.JSX.Element {
    const isPrimaryHost = props.isPrimaryHost !== false;
    // Every route window has its own React root, but all roots in the desktop
    // process share this IPC client. Seed the new root before its first render
    // so native tables are built once with real rows instead of an empty shell.
    const [initialSnapshot] = useState(() => dependencies.ipc.latestSnapshot());
    const [routeRequest, setRouteRequest] = useState<AppRoute>();
    const [routeRequestSequence, setRouteRequestSequence] = useState(0);
    const [logTabRequest, setLogTabRequest] = useState<LogTab>();
    const [nativeAction, setNativeAction] = useState<{ id: string; sequence: number }>();
    useEffect(() => dependencies.subscribeNativeAction?.((id) => {
      setNativeAction((current) => ({ id, sequence: (current?.sequence ?? 0) + 1 }));
    }), []);
    useEffect(() => {
      if (!nativeAction?.id.startsWith("open-")) return;
      const raw = nativeAction.id === "open-recovery" ? "logs?tab=recovery" : nativeAction.id.slice(5);
      const [routeText, query] = raw.split("?", 2);
      const route = routeText as AppRoute;
      if (DESKTOP_ROUTES.includes(route)) {
        const tab = query?.startsWith("tab=") ? query.slice(4) as LogTab : undefined;
        if (route === "logs") setLogTabRequest(tab && LOG_TABS.includes(tab) ? tab : "requests");
        const requestedWindow = canonicalWindowRoute(route);
        const currentWindow = canonicalWindowRoute(props.initialRoute ?? "home");
        if (isSettingsPaneRoute(currentWindow) && CHILD_ROUTES.includes(requestedWindow)) return;
        // The settings window hosts every settings pane, so any open-* action
        // that targets a pane belongs to this root even though the requested
        // pane is not the route the window was created with.
        if (!isPrimaryHost && !isSettingsPaneRoute(currentWindow) && requestedWindow !== currentWindow) return;
        setRouteRequest(route);
        setRouteRequestSequence((current) => current + 1);
      }
    }, [isPrimaryHost, nativeAction, props.initialRoute]);

    // Every window's root is one boundary, so a render that throws leaves a
    // stated pane instead of an aborted process.  See RenderFaultBoundary for
    // the failure this answers: an uncaught render error escapes the React
    // TurboModule call as a C++ exception and takes the app down with it.
    return <RenderFaultBoundary translate={dependencies.translate}><YoungRouterApp {...dependencies} initialSnapshot={initialSnapshot} isPrimaryHost={isPrimaryHost} isWindowManagerHost={props.isWindowManagerHost === true} routeRequest={routeRequest ?? props.initialRoute} routeRequestSequence={routeRequestSequence} logTabRequest={logTabRequest ?? props.initialLogTab} fileIdRequest={props.initialFileTarget} routeNoteTarget={props.initialRouteNoteTarget} nativeAction={nativeAction} /></RenderFaultBoundary>;
  });
}
