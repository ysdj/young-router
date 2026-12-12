#pragma once

#include "WinUI3NativeLeaf.h"
#include <memory>
#include <NativeModules.h>

namespace YoungRouter {

REACT_MODULE(WinUI3NativeLeafModule, L"LiteLLMNativeLeaf");
struct WinUI3NativeLeafModule {
  REACT_INIT(Initialize);
  REACT_METHOD(OpenWindow, L"openWindow");
  REACT_METHOD(CloseWindow, L"closeWindow");
  REACT_METHOD(FocusWindow, L"focusWindow");
  REACT_METHOD(SetWindowContentSize, L"setWindowContentSize");
  REACT_METHOD(SetMenuBarStatus, L"setMenuBarStatus");
  REACT_METHOD(SetMenuBarActions, L"setMenuBarActions");
  REACT_METHOD(SetTrayStatus, L"setTrayStatus");
  REACT_METHOD(SetTrayActions, L"setTrayActions");
  REACT_METHOD(OpenFileEditor, L"openFileEditor");
  REACT_METHOD(OpenRouteNote, L"openRouteNote");
  REACT_METHOD(PrepareFileEditor, L"prepareFileEditor");
  REACT_METHOD(PrepareDirectApiWindows, L"prepareDirectApiWindows");
  // Registered beside its sibling: the method was declared and implemented,
  // but without this line RNW never exposed it, so the shared bridge's
  // `leaf.openFilePicker?.(...)` resolved to undefined and Data Management
  // 导入 did nothing at all on Windows — no dialog, no message.
  REACT_METHOD(OpenFilePicker, L"openFilePicker");
  REACT_METHOD(SaveFilePicker, L"saveFilePicker");
  REACT_METHOD(ShowConfirmation, L"showConfirmation");
  REACT_METHOD(ShowReadOnlyText, L"showReadOnlyText");
  REACT_METHOD(ShowActionMenu, L"showActionMenu");
  REACT_METHOD(ShowDisabledActionMenu, L"showDisabledActionMenu");
  REACT_METHOD(ShowGroupedActionMenu, L"showGroupedActionMenu");
  REACT_METHOD(ChooseModelsToAdd, L"chooseModelsToAdd");
  REACT_METHOD(SetLocalization, L"setLocalization");
  REACT_METHOD(EditSecret, L"editSecret");
  REACT_METHOD(ReadSecret, L"readSecret");
  REACT_METHOD(StageSecret, L"stageSecret");
  REACT_METHOD(ShowGroupManager, L"showGroupManager");
  REACT_METHOD(ClearSecret, L"clearSecret");
  REACT_METHOD(CopySecret, L"copySecret");
  REACT_METHOD(RelayLogin, L"relayLogin");
  REACT_METHOD(RestoreRelaySession, L"restoreRelaySession");
  REACT_METHOD(ClearRelayCredentials, L"clearRelayCredentials");
  REACT_METHOD(ClearRelayPassword, L"clearRelayPassword");
  REACT_SYNC_METHOD(SystemLocale, L"systemLocale");
  REACT_METHOD(SetLaunchAtLogin, L"setLaunchAtLogin");
  REACT_METHOD(ShowVersion, L"showVersion");
  REACT_METHOD(VersionInfo, L"versionInfo");
  REACT_METHOD(OpenExternalURL, L"openExternalURL");
  REACT_METHOD(RevealFile, L"revealFile");
  REACT_METHOD(Quit, L"quit");
  REACT_METHOD(SetShortcuts, L"setShortcuts");
  REACT_METHOD(AddListener, L"addListener");
  REACT_METHOD(RemoveListeners, L"removeListeners");
  REACT_EVENT(MenuAction, L"menuAction");

  void Initialize(winrt::Microsoft::ReactNative::ReactContext const& context) noexcept;
  void OpenWindow(std::wstring const& route) noexcept;
  void CloseWindow(std::optional<std::wstring> const& route) noexcept;
  void FocusWindow(std::wstring const& route) noexcept;
  void SetWindowContentSize(
      std::wstring const& route,
      double width,
      double height,
      winrt::Microsoft::ReactNative::ReactPromise<bool> const& promise) noexcept;
  void SetMenuBarStatus(std::wstring const& title, bool running) noexcept;
  void SetMenuBarActions(winrt::Microsoft::ReactNative::JSValueArray const& actions) noexcept;
  void SetTrayStatus(std::wstring const& title, bool running) noexcept;
  void SetTrayActions(winrt::Microsoft::ReactNative::JSValueArray const& actions) noexcept;
  void OpenFileEditor(std::wstring const& target) noexcept;
  void OpenRouteNote(std::wstring const& target) noexcept;
  void PrepareFileEditor() noexcept;
  void PrepareDirectApiWindows() noexcept;
  void OpenFilePicker(std::string const& purpose, winrt::Microsoft::ReactNative::ReactPromise<std::optional<std::string>> const& promise) noexcept;
  void SaveFilePicker(std::wstring const& suggested_name, winrt::Microsoft::ReactNative::ReactPromise<std::optional<std::string>> const& promise) noexcept;
  void ShowConfirmation(
      std::wstring const& title,
      std::wstring const& message,
      std::wstring const& confirm_label,
      std::wstring const& cancel_label,
      bool destructive,
      winrt::Microsoft::ReactNative::ReactPromise<bool> const& promise) noexcept;
  void ShowReadOnlyText(
      std::wstring const& title,
      std::wstring const& text,
      std::wstring const& close_label,
      std::wstring const& language,
      std::wstring const& html,
      winrt::Microsoft::ReactNative::ReactPromise<void> const& promise) noexcept;
  void ShowActionMenu(
      std::wstring const& title,
      std::vector<std::wstring> const& items,
      winrt::Microsoft::ReactNative::JSValueObject const& anchor,
      winrt::Microsoft::ReactNative::ReactPromise<std::optional<double>> const& promise) noexcept;
  // The same menu with rows that are listed but cannot be picked.  A separate
  // method rather than an extra argument: REACT_METHOD passes each JavaScript
  // argument straight into the C++ parameter of the same position, so the
  // existing three-argument call keeps working unchanged.
  void ShowMenuWithUnavailableRows(
      std::wstring const& title,
      std::vector<std::wstring> const& items,
      winrt::Microsoft::ReactNative::JSValueObject const& anchor,
      winrt::Microsoft::ReactNative::JSValueArray const& disabledIndices,
      winrt::Microsoft::ReactNative::ReactPromise<std::optional<double>> const& promise) noexcept;
  void ShowDisabledActionMenu(
      std::wstring const& title,
      std::vector<std::wstring> const& items,
      winrt::Microsoft::ReactNative::JSValueObject const& anchor,
      winrt::Microsoft::ReactNative::JSValueArray const& disabledIndices,
      winrt::Microsoft::ReactNative::ReactPromise<std::optional<double>> const& promise) noexcept;
  void ShowGroupedActionMenu(
      std::wstring const& title,
      winrt::Microsoft::ReactNative::JSValueArray const& groups,
      winrt::Microsoft::ReactNative::JSValueObject const& anchor,
      winrt::Microsoft::ReactNative::ReactPromise<std::optional<winrt::Microsoft::ReactNative::JSValueObject>> const& promise) noexcept;
  void ChooseModelsToAdd(
      std::vector<std::string> const& models,
      std::wstring const& provider_name,
      std::wstring const& key_name,
      winrt::Microsoft::ReactNative::ReactPromise<std::optional<std::vector<std::string>>> const& promise) noexcept;
  void SetLocalization(winrt::Microsoft::ReactNative::JSValueObject const& strings) noexcept;
  void EditSecret(
      std::string const& domain,
      std::string const& field,
      std::optional<std::string> const& target,
      std::wstring const& title,
      bool allow_clear,
      winrt::Microsoft::ReactNative::ReactPromise<std::optional<winrt::Microsoft::ReactNative::JSValueObject>> const& promise) noexcept;
  void ReadSecret(
      std::string const& domain,
      std::string const& field,
      std::optional<std::string> const& target,
      winrt::Microsoft::ReactNative::ReactPromise<std::optional<winrt::Microsoft::ReactNative::JSValueObject>> const& promise) noexcept;
  void StageSecret(
      std::string const& domain,
      std::string const& field,
      std::optional<std::string> const& target,
      std::string const& value,
      winrt::Microsoft::ReactNative::ReactPromise<std::optional<winrt::Microsoft::ReactNative::JSValueObject>> const& promise) noexcept;
  void ShowGroupManager(
      winrt::Microsoft::ReactNative::JSValueObject const& options,
      winrt::Microsoft::ReactNative::ReactPromise<std::optional<winrt::Microsoft::ReactNative::JSValueObject>> const& promise) noexcept;
  void ClearSecret(
      std::string const& domain,
      std::string const& field,
      std::optional<std::string> const& target,
      winrt::Microsoft::ReactNative::ReactPromise<std::optional<winrt::Microsoft::ReactNative::JSValueObject>> const& promise) noexcept;
  void CopySecret(
      std::string const& domain,
      std::string const& field,
      std::string const& target,
      winrt::Microsoft::ReactNative::ReactPromise<bool> const& promise) noexcept;
  void RelayLogin(
      winrt::Microsoft::ReactNative::JSValueObject const& options,
      winrt::Microsoft::ReactNative::ReactPromise<std::optional<winrt::Microsoft::ReactNative::JSValueObject>> const& promise) noexcept;
  void RestoreRelaySession(
      winrt::Microsoft::ReactNative::JSValueObject const& options,
      winrt::Microsoft::ReactNative::ReactPromise<std::optional<winrt::Microsoft::ReactNative::JSValueObject>> const& promise) noexcept;
  void ClearRelayCredentials(
      std::string const& account_id,
      winrt::Microsoft::ReactNative::ReactPromise<void> const& promise) noexcept;
  void ClearRelayPassword(
      std::string const& account_id,
      winrt::Microsoft::ReactNative::ReactPromise<void> const& promise) noexcept;
  std::string SystemLocale() noexcept;
  void SetLaunchAtLogin(bool enabled, winrt::Microsoft::ReactNative::ReactPromise<bool> promise) noexcept;
  void ShowVersion() noexcept;
  void VersionInfo(winrt::Microsoft::ReactNative::ReactPromise<winrt::Microsoft::ReactNative::JSValueObject> const& promise) noexcept;
  void OpenExternalURL(std::wstring const& url) noexcept;
  void RevealFile(std::wstring const& path) noexcept;
  void Quit() noexcept;
  void SetShortcuts(winrt::Microsoft::ReactNative::JSValueObject const& shortcuts) noexcept;
  void AddListener(std::string const&) noexcept {}
  void RemoveListeners(double) noexcept {}

 private:
  winrt::Microsoft::ReactNative::ReactContext context_{nullptr};
  std::shared_ptr<WinUI3NativeLeaf> leaf_{WinUI3NativeLeaf::Shared()};
  std::function<void(std::string const&)> MenuAction;
};

}
