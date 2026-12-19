#include "pch.h"
#include "WinUI3NativeLeaf.h"
#include "CoreIPCBridge.h"

#include <windows.h>
#include <dwmapi.h>
#include <shlobj.h>
#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <cwctype>
#include <filesystem>
#include <iterator>
#include <fstream>
#include <functional>
#include <map>
#include <mutex>
#include <optional>
#include <set>
#include <thread>
#include <winreg.h>
#include <winver.h>
#include <winrt/Windows.ApplicationModel.h>
#include <winrt/Windows.ApplicationModel.DataTransfer.h>
#include <winrt/Windows.UI.h>
#include <winrt/Windows.UI.Text.h>
#include <winrt/Windows.System.h>
#include <winrt/Windows.Data.Json.h>
#include <winrt/Microsoft.UI.Composition.h>
#include <winrt/Microsoft.UI.Content.h>
#include <winrt/Microsoft.UI.Interop.h>
#include <winrt/Microsoft.UI.Windowing.h>
#include <winrt/Microsoft.UI.Xaml.Automation.h>
#include <winrt/Microsoft.UI.Xaml.Controls.Primitives.h>
#include <winrt/Microsoft.UI.Xaml.Input.h>
#include <winrt/Microsoft.Web.WebView2.Core.h>

namespace {
constexpr UINT kTrayMessage = WM_APP + 31;
constexpr UINT kQuitMessage = WM_APP + 32;
constexpr UINT kReactChildCloseMessage = WM_APP + 33;
constexpr UINT kReactChildRestoreParentMessage = WM_APP + 34;
// The root is re-arranged one message later than the change that moved the
// client: a caption change fires WM_NCCALCSIZE and WM_SIZE synchronously
// inside SetWindowPos, and arranging the composition root from inside that
// dispatch is what the XAML layer faulted on.
constexpr UINT kRelayoutRootMessage = WM_APP + 35;
constexpr UINT kTrayMenuFirstCommand = 41000;
constexpr double kUIFontSize = 13.0;
// A hint's own step, mirroring the shared UI's `UI_TIP_FONT_SIZE` (12): an
// explanation reads a half step below the control it belongs to, in the flyout
// the group manager's question mark opens.
constexpr double kTipFontSize = 12.0;

// Plaintext relay keys this app already read, keyed by "account:resource".
// The sheet is rebuilt every time it opens and Core's lease is read-once and
// process-local, so the host remembers what a sheet read: the next sheet shows
// those keys at once instead of an empty value while its own read runs.  The
// memo is bounded and a key whose read is empty is forgotten.
std::mutex &RelayKeyMemoLock() {
  static std::mutex lock;
  return lock;
}

std::map<std::wstring, std::wstring> &RelayKeyMemo() {
  static std::map<std::wstring, std::wstring> memo;
  return memo;
}

std::wstring RelayKeyMemoEntry(std::wstring const& account_id, std::wstring const& resource_id) {
  return account_id + L"\x1f" + resource_id;
}

void RememberRelayKey(std::wstring const& account_id, std::wstring const& resource_id, std::wstring const& value) {
  if (account_id.empty() || resource_id.empty()) return;
  std::lock_guard<std::mutex> guard(RelayKeyMemoLock());
  auto& memo = RelayKeyMemo();
  const std::wstring entry = RelayKeyMemoEntry(account_id, resource_id);
  if (value.empty()) {
    memo.erase(entry);
    return;
  }
  memo[entry] = value;
  while (memo.size() > 1024) memo.erase(memo.begin());
}

std::wstring RememberedRelayKey(std::wstring const& account_id, std::wstring const& resource_id) {
  std::lock_guard<std::mutex> guard(RelayKeyMemoLock());
  auto const& memo = RelayKeyMemo();
  auto found = memo.find(RelayKeyMemoEntry(account_id, resource_id));
  return found == memo.end() ? std::wstring{} : found->second;
}

namespace web = winrt::Microsoft::Web::WebView2::Core;

// The host is a Win32 React Native composition window, not a WinUI 3
// Application: `Microsoft.UI.Xaml.Window` construction fails there with
// RPC_E_WRONG_THREAD, so every native sheet used to disappear.  A dialog is
// instead an AppWindow whose client area hosts a XAML island through a
// DesktopChildSiteBridge -- the same composition path RNW's own windows use.
// The wrapper mirrors the small part of the XAML Window surface these sheets
// call, and copies share one window like a WinRT object does.
class XamlDialog {
 public:
  XamlDialog() : state_(std::make_shared<State>()) {
    std::weak_ptr<State> weak = state_;
    state_->destroying_token = state_->window.Destroying(
        [weak](winrt::Microsoft::UI::Windowing::AppWindow const&, winrt::Windows::Foundation::IInspectable const&) {
          if (auto current = weak.lock()) current->NotifyClosed();
        });
    state_->window.Hide();
  }

  XamlDialog(std::nullptr_t) noexcept {}

  explicit operator bool() const noexcept { return state_ && state_->window; }

  XamlDialog& operator=(std::nullptr_t) noexcept {
    state_.reset();
    return *this;
  }

  void Title(std::wstring_view title) const {
    if (state_ && state_->window) state_->window.Title(winrt::hstring(title));
  }

  void Content(winrt::Microsoft::UI::Xaml::UIElement const& content) const {
    if (!state_ || !state_->window) return;
    try {
      if (!state_->compositor) state_->compositor = winrt::Microsoft::UI::Composition::Compositor();
      if (!state_->island) state_->island = winrt::Microsoft::UI::Xaml::XamlIsland{};
      state_->island.Content(content);
      if (!state_->bridge) {
        state_->bridge = winrt::Microsoft::UI::Content::DesktopChildSiteBridge::Create(
            state_->compositor, state_->window.Id());
        state_->bridge.ResizePolicy(winrt::Microsoft::UI::Content::ContentSizePolicy::ResizeContentToParentWindow);
        state_->bridge.Connect(state_->island.ContentIsland());
        state_->bridge.Show();
      }
    } catch (...) {
    }
  }

  template <typename Callback>
  void Closed(Callback&& callback) const {
    if (!state_) return;
    auto handler = std::forward<Callback>(callback);
    state_->closed = [handler = std::move(handler)]() mutable { handler(nullptr, nullptr); };
  }

  template <typename Callback>
  winrt::event_token Activated(Callback&& callback) const {
    if (!state_) return {};
    auto handler = std::forward<Callback>(callback);
    state_->activated = [handler = std::move(handler)]() mutable { handler(nullptr, nullptr); };
    return winrt::event_token{1};
  }

  void Activated(winrt::event_token&) const {
    if (state_) state_->activated = nullptr;
  }

  void Activated(winrt::event_token const&) const {
    if (state_) state_->activated = nullptr;
  }

  void Activate() const {
    if (!state_ || !state_->window) return;
    state_->window.Show();
    auto const hwnd = Handle();
    ShowWindow(hwnd, SW_SHOWNORMAL);
    SetWindowPos(hwnd, HWND_TOP, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW);
    // The hidden AppWindow reports the primary monitor's DPI; now that it is
    // shown on the owner's monitor the island can be told the real scale.
    if (state_->bridge) {
      auto const dpi = GetDpiForWindow(hwnd);
      if (dpi != 0) {
        state_->bridge.OverrideScale(static_cast<float>(dpi) / static_cast<float>(USER_DEFAULT_SCREEN_DPI));
      }
    }
    SetForegroundWindow(hwnd);
    if (state_->activated) {
      auto activated = std::move(state_->activated);
      state_->activated = nullptr;
      activated();
    }
  }

  void Close() const {
    if (!state_ || !state_->window) return;
    try {
      state_->window.Destroy();
    } catch (...) {
    }
  }

  HWND Handle() const noexcept {
    if (!state_ || !state_->window) return nullptr;
    return winrt::Microsoft::UI::GetWindowFromWindowId(state_->window.Id());
  }

 private:
  struct State {
    winrt::Microsoft::UI::Windowing::AppWindow window{nullptr};
    winrt::Microsoft::UI::Composition::Compositor compositor{nullptr};
    winrt::Microsoft::UI::Xaml::XamlIsland island{nullptr};
    winrt::Microsoft::UI::Content::DesktopChildSiteBridge bridge{nullptr};
    winrt::event_token destroying_token{};
    std::function<void()> closed;
    std::function<void()> activated;
    bool closed_notified = false;

    State() {
      window = winrt::Microsoft::UI::Windowing::AppWindow::Create();
      // Constructing the island is what establishes the XAML runtime on this
      // thread.  Do it before the caller builds the dialog content: without it
      // the first StackPanel/Button construction fails with RPC_E_WRONG_THREAD.
      island = winrt::Microsoft::UI::Xaml::XamlIsland{};
    }

    ~State() {
      try {
        if (window) {
          window.Destroying(destroying_token);
          window.Destroy();
        }
      } catch (...) {
      }
    }

    void NotifyClosed() {
      if (closed_notified) return;
      closed_notified = true;
      if (closed) closed();
    }
  };

  std::shared_ptr<State> state_;
};

struct ReadOnlyCodeViewerState {
  XamlDialog dialog{nullptr};
  winrt::Microsoft::UI::Xaml::Controls::WebView2 webview{nullptr};
  web::CoreWebView2 core{nullptr};
  winrt::event_token activated_token{};
  winrt::event_token navigation_completed_token{};
  winrt::event_token web_message_token{};
  bool started = false;
  bool command_sent = false;
  bool finished = false;
  bool failed = false;
};

struct ContentSize {
  LONG width;
  LONG height;
};

ContentSize RouteMinimumContentSize(std::wstring_view route) {
  // These are the legacy window content sizes in 96-DPI logical pixels. They
  // deliberately live at the native window boundary: React owns the shared
  // page, while Win32 owns frame constraints and DPI conversion.
  // Every settings pane shares one window, so it uses one minimum size wide
  // enough for the sidebar plus the widest pane.
  if (route == L"general-settings" || route == L"providers-models" || route == L"codex-settings" ||
      route == L"claude-settings" || route == L"runtime-settings" || route == L"data-management" ||
      route == L"logs") {
    return {900, 560};
  }
  if (route == L"provider-wizard") return {540, 420};
  if (route == L"file-editor") return {900, 560};
  if (route == L"webdav-settings") return {520, 400};
  if (route == L"codex-api-settings" || route == L"claude-api-settings") return {460, 300};
  if (route == L"route-note") return {420, 260};
  // The hidden menu-bar host has no route surface. Keep its fallback small so
  // it never inherits a settings window's minimum size before a route opens.
  return {320, 160};
}

ContentSize RouteInitialContentSize(std::wstring_view route) {
  if (route == L"general-settings" || route == L"providers-models" || route == L"codex-settings" ||
      route == L"claude-settings" || route == L"runtime-settings" || route == L"data-management" ||
      route == L"logs") {
    // One height for every settings pane, tall enough for the tallest detail
    // pane: the provider detail carries 535 pt of content beside 112 pt of
    // window chrome (82 above, 30 below), so the former 640 opened its own
    // pane seven points short onto a scrollbar.
    return {960, 660};
  }
  if (route == L"provider-wizard") return {620, 460};
  if (route == L"file-editor") return {900, 560};
  // The WebDAV detail form is one column of the settings grid's rows: 600 holds
  // the label column plus the widest control (the WebDAV address) inside both
  // insets, and 470 covers those rows above the pinned footer.
  if (route == L"webdav-settings") return {600, 470};
  if (route == L"codex-api-settings" || route == L"claude-api-settings") return {540, 320};
  if (route == L"route-note") return {520, 320};
  return {320, 160};
}

LONG DipToPhysicalPixels(LONG value, UINT dpi) {
  return MulDiv(value, static_cast<int>(dpi), USER_DEFAULT_SCREEN_DPI);
}

// An integrated title bar has no caption band above the client: the AppWindow
// keeps only the left, right and bottom resize frame.  Content sizes must
// convert with that frame, or every settings window opens and clamps one
// native caption taller than its content.
POINT FrameTrackSizeForContent(HWND window, ContentSize content, UINT dpi_hint = 0, bool integrated_title_bar = false) {
  const UINT window_dpi = dpi_hint != 0
      ? dpi_hint
      : (window == nullptr ? USER_DEFAULT_SCREEN_DPI : GetDpiForWindow(window));
  const UINT dpi = window_dpi == 0 ? USER_DEFAULT_SCREEN_DPI : window_dpi;
  RECT frame{
      0,
      0,
      DipToPhysicalPixels(content.width, dpi),
      DipToPhysicalPixels(content.height, dpi),
  };
  if (window == nullptr) return {frame.right - frame.left, frame.bottom - frame.top};

  const auto style = static_cast<DWORD>(GetWindowLongPtrW(window, GWL_STYLE));
  const auto extended_style = static_cast<DWORD>(GetWindowLongPtrW(window, GWL_EXSTYLE));
  const auto has_menu = GetMenu(window) != nullptr;
  if (!AdjustWindowRectExForDpi(&frame, style, has_menu, extended_style, dpi)) {
    return {frame.right - frame.left, frame.bottom - frame.top};
  }
  if (integrated_title_bar) frame.top = 0;
  return {frame.right - frame.left, frame.bottom - frame.top};
}

LRESULT CALLBACK TrayWindowProc(HWND window, UINT message, WPARAM wparam, LPARAM lparam) {
  auto leaf = reinterpret_cast<YoungRouter::WinUI3NativeLeaf*>(GetPropW(window, L"YoungRouter.NativeLeaf"));
  auto previous = leaf ? reinterpret_cast<WNDPROC>(GetPropW(window, L"YoungRouter.PreviousWindowProc")) : nullptr;
  if (leaf) {
    if (message == WM_GETMINMAXINFO) {
      LRESULT result = previous
          ? CallWindowProcW(previous, window, message, wparam, lparam)
          : DefWindowProcW(window, message, wparam, lparam);
      auto minmax = reinterpret_cast<MINMAXINFO*>(lparam);
      if (minmax != nullptr) {
        const auto minimum = leaf->MinimumTrackSizeForActiveRoute();
        minmax->ptMinTrackSize.x = std::max(minmax->ptMinTrackSize.x, minimum.x);
        minmax->ptMinTrackSize.y = std::max(minmax->ptMinTrackSize.y, minimum.y);
      }
      return result;
    }
    if (auto result = leaf->HandleWindowMessage(message, wparam, lparam)) return *result;
  }
  return previous ? CallWindowProcW(previous, window, message, wparam, lparam) : DefWindowProcW(window, message, wparam, lparam);
}

std::wstring ModulePath() {
  std::vector<wchar_t> path(32768, L'\0');
  DWORD length = GetModuleFileNameW(nullptr, path.data(), static_cast<DWORD>(path.size()));
  return length > 0 && length < path.size() ? std::wstring(path.data(), length) : std::wstring{};
}

std::wstring CodeEditorWebViewDataFolder() {
  PWSTR folder = nullptr;
  if (FAILED(SHGetKnownFolderPath(FOLDERID_LocalAppData, KF_FLAG_CREATE, nullptr, &folder)) || folder == nullptr) {
    return {};
  }
  std::filesystem::path path(folder);
  CoTaskMemFree(folder);
  path /= L"Young Router";
  path /= L"CodeEditorWebView2";
  std::error_code error;
  std::filesystem::create_directories(path, error);
  return error ? std::wstring{} : path.wstring();
}

std::wstring Utf8ToWide(std::string const& value) {
  if (value.empty()) return {};
  int count = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, value.data(), static_cast<int>(value.size()), nullptr, 0);
  if (count <= 0) return {};
  std::wstring result(static_cast<size_t>(count), L'\0');
  MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, value.data(), static_cast<int>(value.size()), result.data(), count);
  return result;
}

// The sheet receives one line per model, so a name may never contain a line
// break of its own; Core rejects control characters in model names.
std::vector<std::wstring> SplitLines(std::wstring const& value) {
  std::vector<std::wstring> lines;
  size_t start = 0;
  while (start <= value.size()) {
    auto end = value.find(L'\n', start);
    if (end == std::wstring::npos) end = value.size();
    if (end > start) lines.push_back(value.substr(start, end - start));
    if (end == value.size()) break;
    start = end + 1;
  }
  return lines;
}

// 密钥值 shows one line: keep the head and the tail that identify the key.
// The value behind it stays whole, and the copy action hands over all of it.
std::wstring EllipsizeMiddle(std::wstring const& value) {
  constexpr size_t kHead = 14;
  constexpr size_t kTail = 10;
  if (value.size() <= kHead + kTail + 1) return value;
  return value.substr(0, kHead) + L"\u2026" + value.substr(value.size() - kTail);
}

std::string WideToUtf8(std::wstring const& value) {
  if (value.empty()) return {};
  int count = WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, value.data(), static_cast<int>(value.size()), nullptr, 0, nullptr, nullptr);
  if (count <= 0) return {};
  std::string result(static_cast<size_t>(count), '\0');
  WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, value.data(), static_cast<int>(value.size()), result.data(), count, nullptr, nullptr);
  return result;
}

std::wstring FoldModelSearchText(std::wstring value) {
  std::transform(value.begin(), value.end(), value.begin(), [](wchar_t character) {
    return static_cast<wchar_t>(std::towlower(character));
  });
  return value;
}

bool RunOwnedModalWindow(
    XamlDialog& dialog,
    HWND owner,
    winrt::Windows::Graphics::SizeInt32 content_size_dips,
    bool& finished) {
  HWND dialog_handle = dialog.Handle();
  if (dialog_handle == nullptr) return false;
  YoungRouter::DisableWindowTransitions(dialog_handle);
  const bool disable_owner = owner != nullptr && IsWindow(owner);
  if (disable_owner) {
    SetWindowLongPtrW(dialog_handle, GWLP_HWNDPARENT, reinterpret_cast<LONG_PTR>(owner));
    EnableWindow(owner, FALSE);
  }

  auto window_id = winrt::Microsoft::UI::GetWindowIdFromWindow(dialog_handle);
  // A hidden AppWindow still reports the primary monitor's DPI; size the sheet
  // with the owner's DPI so it lands at the intended DIP size on the monitor
  // the user is looking at.
  const auto owner_dpi = disable_owner ? GetDpiForWindow(owner) : 0;
  const auto frame = YoungRouter::FrameTrackSizeForContentDips(
      dialog_handle, content_size_dips.Width, content_size_dips.Height, owner_dpi);
  winrt::Microsoft::UI::Windowing::AppWindow::GetFromWindowId(window_id).Resize({frame.x, frame.y});
  if (disable_owner) {
    RECT owner_rect{};
    RECT dialog_rect{};
    if (GetWindowRect(owner, &owner_rect) && GetWindowRect(dialog_handle, &dialog_rect)) {
      auto const width = dialog_rect.right - dialog_rect.left;
      auto const height = dialog_rect.bottom - dialog_rect.top;
      SetWindowPos(
          dialog_handle,
          nullptr,
          owner_rect.left + (owner_rect.right - owner_rect.left - width) / 2,
          owner_rect.top + (owner_rect.bottom - owner_rect.top - height) / 2,
          0,
          0,
          SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE);
    }
  }
  dialog.Activate();
  SetWindowPos(dialog_handle, HWND_TOP, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE);

  MSG message{};
  BOOL message_result = TRUE;
  while (!finished && (message_result = GetMessageW(&message, nullptr, 0, 0)) > 0) {
    TranslateMessage(&message);
    DispatchMessageW(&message);
  }
  if (!finished) {
    try {
      dialog.Close();
    } catch (...) {
    }
  }
  if (disable_owner && IsWindow(owner)) {
    EnableWindow(owner, TRUE);
    SetForegroundWindow(owner);
  }
  if (message_result == 0) PostQuitMessage(static_cast<int>(message.wParam));
  return finished && message_result >= 0;
}

void FailReadOnlyCodeViewer(std::weak_ptr<ReadOnlyCodeViewerState> const& weak_state) noexcept {
  if (auto state = weak_state.lock(); state && !state->finished) {
    state->failed = true;
    try {
      state->dialog.Close();
    } catch (...) {
      state->finished = true;
    }
  }
}

winrt::fire_and_forget SendReadOnlyCodeViewerCommand(
    std::weak_ptr<ReadOnlyCodeViewerState> weak_state,
    winrt::hstring script) {
  auto state = weak_state.lock();
  if (!state || state->finished || !state->webview) co_return;
  try {
    co_await state->webview.ExecuteScriptAsync(script);
  } catch (...) {
    FailReadOnlyCodeViewer(weak_state);
  }
}

winrt::fire_and_forget InitializeReadOnlyCodeViewer(
    std::weak_ptr<ReadOnlyCodeViewerState> weak_state,
    winrt::hstring html,
    winrt::hstring text,
    winrt::hstring language) {
  auto state = weak_state.lock();
  if (!state || state->finished || !state->webview) co_return;
  try {
    const auto data_folder = CodeEditorWebViewDataFolder();
    if (data_folder.empty()) throw winrt::hresult_error(E_FAIL);
    web::CoreWebView2EnvironmentOptions environment_options;
    auto environment = co_await web::CoreWebView2Environment::CreateWithOptionsAsync(
        winrt::hstring{}, winrt::hstring(data_folder), environment_options);
    state = weak_state.lock();
    if (!state || state->finished || !state->webview) co_return;
    auto controller_options = environment.CreateCoreWebView2ControllerOptions();
    co_await state->webview.EnsureCoreWebView2Async(environment, controller_options);
    state = weak_state.lock();
    if (!state || state->finished || !state->webview) co_return;

    state->core = state->webview.CoreWebView2();
    auto payload = winrt::Windows::Data::Json::JsonObject{};
    payload.Insert(L"type", winrt::Windows::Data::Json::JsonValue::CreateStringValue(winrt::hstring(L"replace")));
    payload.Insert(L"documentKey", winrt::Windows::Data::Json::JsonValue::CreateStringValue(winrt::hstring(L"readonly")));
    payload.Insert(L"value", winrt::Windows::Data::Json::JsonValue::CreateStringValue(text));
    payload.Insert(L"baseline", winrt::Windows::Data::Json::JsonValue::CreateStringValue(text));
    payload.Insert(L"language", winrt::Windows::Data::Json::JsonValue::CreateStringValue(language));
    payload.Insert(L"readOnly", winrt::Windows::Data::Json::JsonValue::CreateBooleanValue(true));
    payload.Insert(L"showDiff", winrt::Windows::Data::Json::JsonValue::CreateBooleanValue(false));
    auto script = winrt::hstring(L"window.LiteLLMCodeEditor && window.LiteLLMCodeEditor.receive(") +
        payload.Stringify() + L");";
    state->web_message_token = state->core.WebMessageReceived(
        [weak_state, script = std::move(script)](auto const&, auto const& args) {
          auto current = weak_state.lock();
          if (!current || current->finished || current->command_sent) return;
          try {
            auto message = winrt::Windows::Data::Json::JsonObject::Parse(args.TryGetWebMessageAsString());
            if (message.GetNamedString(L"type", winrt::hstring{}) != L"ready") return;
            current->command_sent = true;
            SendReadOnlyCodeViewerCommand(weak_state, script);
          } catch (...) {
            FailReadOnlyCodeViewer(weak_state);
          }
        });
    state->webview.NavigateToString(html);
  } catch (...) {
    FailReadOnlyCodeViewer(weak_state);
  }
}

// The host is a Win32 React Native composition window, not a WinUI 3
// Application: `Microsoft.UI.Xaml.Window` construction fails there with
// RPC_E_WRONG_THREAD (only XAML islands are supported).  A secret therefore
// gets a plain Win32 modal dialog whose edit control lives entirely outside
// XAML, which also keeps the value off the React bridge.
constexpr int kSecretEditId = 1301;
constexpr int kSecretSetId = 1302;
constexpr int kSecretClearId = 1303;
constexpr WORD kDialogEditClass = 0x0081;
constexpr WORD kDialogButtonClass = 0x0080;

struct SecretDialogState {
  std::optional<YoungRouter::NativeSecretEditResult> result;
  std::wstring initial;
  HWND edit = nullptr;
  HWND set = nullptr;
};

// Builds a DLGTEMPLATE in memory: the secret title and the button labels are
// localized at run time, so the template cannot be a resource.
class DialogTemplateBuilder {
 public:
  DialogTemplateBuilder(DWORD style, std::wstring_view title, short width, short height, WORD item_count) {
    Dword(style);
    Dword(0);
    Word(item_count);
    Short(0);
    Short(0);
    Short(width);
    Short(height);
    Word(0);  // no menu
    Word(0);  // dialog class
    String(title);
  }

  void Font(WORD points, std::wstring_view face) {
    Word(points);
    String(face);
  }

  void Item(
      DWORD style,
      DWORD extended_style,
      short x,
      short y,
      short width,
      short height,
      WORD id,
      WORD builtin_class,
      std::wstring_view text) {
    Align4();
    Dword(style);
    Dword(extended_style);
    Short(x);
    Short(y);
    Short(width);
    Short(height);
    Word(id);
    Word(0xFFFF);
    Word(builtin_class);
    String(text);
    Word(0);  // no creation data
  }

  std::vector<BYTE> const& data() const noexcept { return bytes_; }

 private:
  void Align4() {
    while (bytes_.size() % 4 != 0) bytes_.push_back(0);
  }

  void Word(WORD value) {
    auto const* raw = reinterpret_cast<BYTE const*>(&value);
    bytes_.insert(bytes_.end(), raw, raw + sizeof(value));
  }

  void Short(short value) {
    auto const* raw = reinterpret_cast<BYTE const*>(&value);
    bytes_.insert(bytes_.end(), raw, raw + sizeof(value));
  }

  void Dword(DWORD value) {
    auto const* raw = reinterpret_cast<BYTE const*>(&value);
    bytes_.insert(bytes_.end(), raw, raw + sizeof(value));
  }

  void String(std::wstring_view value) {
    auto const* raw = reinterpret_cast<BYTE const*>(value.data());
    bytes_.insert(bytes_.end(), raw, raw + value.size() * sizeof(wchar_t));
    Word(0);
  }

  std::vector<BYTE> bytes_;
};

INT_PTR CALLBACK SecretDialogProc(HWND dialog, UINT message, WPARAM wparam, LPARAM lparam) {
  auto state = reinterpret_cast<SecretDialogState*>(GetWindowLongPtrW(dialog, GWLP_USERDATA));
  switch (message) {
    case WM_INITDIALOG: {
      state = reinterpret_cast<SecretDialogState*>(lparam);
      SetWindowLongPtrW(dialog, GWLP_USERDATA, reinterpret_cast<LONG_PTR>(state));
      if (state != nullptr) {
        state->edit = GetDlgItem(dialog, kSecretEditId);
        state->set = GetDlgItem(dialog, kSecretSetId);
        if (state->edit != nullptr && !state->initial.empty()) {
          SetWindowTextW(state->edit, state->initial.c_str());
        }
        if (state->set != nullptr) {
          EnableWindow(state->set, state->edit != nullptr && GetWindowTextLengthW(state->edit) > 0);
        }
      }
      RECT owner{};
      RECT frame{};
      GetWindowRect(dialog, &frame);
      auto const parent = GetWindow(dialog, GW_OWNER);
      if (parent != nullptr && GetWindowRect(parent, &owner)) {
        auto const width = frame.right - frame.left;
        auto const height = frame.bottom - frame.top;
        SetWindowPos(
            dialog,
            nullptr,
            owner.left + (owner.right - owner.left - width) / 2,
            owner.top + (owner.bottom - owner.top - height) / 2,
            0,
            0,
            SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE);
      }
      if (state != nullptr && state->edit != nullptr) SetFocus(state->edit);
      return FALSE;
    }
    case WM_COMMAND: {
      auto const id = LOWORD(wparam);
      if (id == kSecretSetId) {
        if (state == nullptr || state->edit == nullptr) return TRUE;
        auto const length = GetWindowTextLengthW(state->edit);
        std::wstring value(static_cast<size_t>(length) + 1, L'\0');
        auto const copied = GetWindowTextW(state->edit, value.data(), static_cast<int>(value.size()));
        value.resize(static_cast<size_t>(std::max(0, copied)));
        if (value.empty()) return TRUE;
        state->result = YoungRouter::NativeSecretEditResult{false, std::move(value)};
        EndDialog(dialog, IDOK);
        return TRUE;
      }
      if (id == kSecretClearId) {
        if (state != nullptr) state->result = YoungRouter::NativeSecretEditResult{true, {}};
        EndDialog(dialog, IDOK);
        return TRUE;
      }
      if (id == IDCANCEL) {
        EndDialog(dialog, IDCANCEL);
        return TRUE;
      }
      if (id == kSecretEditId && HIWORD(wparam) == EN_CHANGE && state != nullptr && state->set != nullptr) {
        EnableWindow(state->set, state->edit != nullptr && GetWindowTextLengthW(state->edit) > 0);
        return TRUE;
      }
      return FALSE;
    }
    case WM_CLOSE:
      EndDialog(dialog, IDCANCEL);
      return TRUE;
    default:
      return FALSE;
  }
}
}  // namespace

namespace YoungRouter {

void DisableWindowTransitions(HWND window) noexcept {
  if (window == nullptr) return;
  const BOOL disabled = TRUE;
  DwmSetWindowAttribute(
      window,
      DWMWA_TRANSITIONS_FORCEDISABLED,
      &disabled,
      static_cast<DWORD>(sizeof(disabled)));
}

// The Win32 host's window class carries an icon of its own, so the title bar
// keeps Windows' generic placeholder even after the exe embeds the app mark.
// Set the window's own icons from the module resource (IDI_ICON1, see
// windows/YoungRouter/resource.h) so the title bar, Alt+Tab and the taskbar
// all draw the app icon instead of the fallback.
constexpr int kWindowIconResource = 1008;

// The settings shell owns the window's top strip: its React header is the
// app identity and the active pane title, so the native caption is removed and
// this many 96-DPI DIPs stay draggable.  The system caption buttons are drawn
// on top of the same strip on the right.
constexpr int kIntegratedTitleBarHeightDip = 38;

bool UsesIntegratedTitleBar(std::wstring_view route) {
  // Keep this list in step with isSettingsShellRoute() in
  // rn/packages/shared/src/routes.ts.  The shell's React header is the one
  // surface that was laid out to replace the caption; every other route keeps
  // the native title bar.
  return route == L"general-settings" || route == L"providers-models" ||
      route == L"runtime-settings" || route == L"codex-settings" ||
      route == L"claude-settings" || route == L"data-management" ||
      route == L"logs";
}

void ApplyWindowIcons(HWND window) noexcept {
  if (window == nullptr) return;
  const HINSTANCE instance = GetModuleHandleW(nullptr);
  const auto small_size = GetSystemMetrics(SM_CXSMICON);
  const auto small_height = GetSystemMetrics(SM_CYSMICON);
  if (const auto icon = static_cast<HICON>(
          LoadImageW(instance, MAKEINTRESOURCEW(kWindowIconResource), IMAGE_ICON, small_size, small_height, LR_SHARED))) {
    SendMessageW(window, WM_SETICON, ICON_SMALL, reinterpret_cast<LPARAM>(icon));
  }
  if (const auto icon = static_cast<HICON>(
          LoadImageW(instance, MAKEINTRESOURCEW(kWindowIconResource), IMAGE_ICON, 0, 0, LR_DEFAULTSIZE | LR_SHARED))) {
    SendMessageW(window, WM_SETICON, ICON_BIG, reinterpret_cast<LPARAM>(icon));
  }
}

void ApplyWindowFrameBackground(HWND window) noexcept {
  if (window == nullptr) return;
  // Extending into the title bar leaves the resize border to the window
  // class background.  The RNW host class ships no brush, so the 13 px frame
  // of a 200% DPI window showed the desktop through it (visible as a strip of
  // whatever window was behind).  COLOR_WINDOW follows light/dark mode.
  SetClassLongPtrW(
      window,
      GCLP_HBRBACKGROUND,
      reinterpret_cast<LONG_PTR>(GetSysColorBrush(COLOR_WINDOW)));
  // The class brush covers the client background, but the frame outside the
  // client is composited by DWM.  Painting the border and caption in the same
  // window color keeps the desktop from showing through the resize margin.
  const COLORREF frame = GetSysColor(COLOR_WINDOW);
  DwmSetWindowAttribute(window, DWMWA_BORDER_COLOR, &frame, sizeof(frame));
  DwmSetWindowAttribute(window, DWMWA_CAPTION_COLOR, &frame, sizeof(frame));
}

POINT FrameTrackSizeForContentDips(HWND window, LONG width, LONG height, UINT dpi_hint) {
  return FrameTrackSizeForContent(
      window,
      {
          std::max<LONG>(1, width),
          std::max<LONG>(1, height),
      },
      dpi_hint);
}

std::shared_ptr<WinUI3NativeLeaf> WinUI3NativeLeaf::Shared() {
  static auto instance = std::make_shared<WinUI3NativeLeaf>();
  return instance;
}

std::shared_ptr<WinUI3NativeLeaf> WinUI3NativeLeaf::Create() {
  return std::make_shared<WinUI3NativeLeaf>();
}

WinUI3NativeLeaf::~WinUI3NativeLeaf() {
  RemoveTray();
  if (window_handle_ != nullptr && previous_window_proc_ != nullptr) {
    SetWindowLongPtrW(window_handle_, GWLP_WNDPROC, reinterpret_cast<LONG_PTR>(previous_window_proc_));
    RemovePropW(window_handle_, L"YoungRouter.PreviousWindowProc");
    RemovePropW(window_handle_, L"YoungRouter.NativeLeaf");
  }
}

void WinUI3NativeLeaf::Initialize(winrt::Microsoft::UI::Xaml::Window const& window) {
  window_handle_ = nullptr;
  window.as<::IWindowNative>()->get_WindowHandle(&window_handle_);
  DisableWindowTransitions(window_handle_);
  ApplyWindowIcons(window_handle_);
  ApplyWindowFrameBackground(window_handle_);
  InstallWindowHook();
  EnsureTray();
}

void WinUI3NativeLeaf::Initialize(HWND window_handle) {
  // GetActiveWindow answers nothing while the host is still starting, and the
  // module initializes after the app has already handed over the real
  // window: a null handle here must not erase it, or every route opens into
  // a window that is never titled, sized, or shown.
  if (window_handle == nullptr && window_handle_ != nullptr) return;
  window_handle_ = window_handle;
  DisableWindowTransitions(window_handle_);
  ApplyWindowIcons(window_handle_);
  ApplyWindowFrameBackground(window_handle_);
  InstallWindowHook();
  EnsureTray();
}

void WinUI3NativeLeaf::SetStatus(std::wstring_view title, bool running) {
  status_title_ = title;
  status_title_is_bootstrap_ = false;
  service_running_ = running;
  EnsureTray();
  if (tray_visible_) {
    wcsncpy_s(tray_.szTip, status_title_.c_str(), _TRUNCATE);
    Shell_NotifyIconW(NIM_MODIFY, &tray_);
  }
}

void WinUI3NativeLeaf::SetActions(std::vector<NativeMenuAction> const& actions) {
  actions_.clear();
  actions_.reserve(actions.size());
  for (auto const& action : actions) {
    // Codex / Claude share one settings entry and Recovery is a Logs tab.
    // Ignore retired actions while a shared bundle is being updated.
    if (action.id != L"open-claude-settings" && action.id != L"open-recovery" &&
        action.id != L"service-start" && action.id != L"service-stop" &&
        action.id != L"service-restart" && action.id != L"service-reload" &&
        action.id != L"service-health") {
      actions_.push_back(action);
    }
  }
}

void WinUI3NativeLeaf::SetLocalization(std::map<std::string, std::wstring> strings) {
  for (auto& [key, value] : strings) {
    if (!value.empty()) strings_.insert_or_assign(std::move(key), std::move(value));
  }
  if (status_title_is_bootstrap_) {
    auto status = Localized("serviceStatus", L"Status: {status}");
    auto starting = Localized("serviceStarting", L"Starting");
    const auto marker = status.find(L"{status}");
    if (marker != std::wstring::npos) status.replace(marker, 8, starting);
    status_title_ = std::move(status);
  }
  if (window_handle_ != nullptr && !active_route_.empty()) {
    SetWindowTextW(window_handle_, RouteTitle(active_route_).c_str());
  } else if (window_handle_ != nullptr && child_host_) {
    // A child host is titled by its route before any React view exists, so the
    // AppWindow carries the English fallback until the strings arrive.  The
    // route it was started with is the one it was last opened on; only the
    // empty-route case reaches here, so that record is what gets re-read.
    SetWindowTextW(window_handle_, RouteTitle(active_route_).c_str());
  }
  if (tray_visible_) {
    auto tooltip = status_title_.empty() ? Localized("appTitle", L"Young Router") : status_title_;
    wcsncpy_s(tray_.szTip, tooltip.c_str(), _TRUNCATE);
    Shell_NotifyIconW(NIM_MODIFY, &tray_);
  }
}

void WinUI3NativeLeaf::SetActionHandler(std::function<void(std::string const&)> handler) {
  std::vector<std::string> pending;
  {
    std::lock_guard guard(action_mutex_);
    action_handler_ = std::move(handler);
    if (action_handler_) pending.swap(pending_actions_);
  }
  for (auto const& action : pending) DispatchAction(action);
}

void WinUI3NativeLeaf::DispatchAction(std::string const& action) {
  std::function<void(std::string const&)> handler;
  {
    std::lock_guard guard(action_mutex_);
    handler = action_handler_;
    if (!handler) {
      pending_actions_.push_back(action);
      return;
    }
  }
  handler(action);
}

std::optional<LRESULT> WinUI3NativeLeaf::HandleWindowMessage(UINT message, WPARAM wparam, LPARAM lparam) {
  if (integrated_title_bar_ && message == WM_NCHITTEST && window_handle_ != nullptr && !IsZoomed(window_handle_)) {
    RECT frame{};
    if (GetWindowRect(window_handle_, &frame)) {
      const auto dpi = static_cast<UINT>(GetDpiForWindow(window_handle_));
      const LONG resize_border = std::max<LONG>(4, MulDiv(6, dpi == 0 ? USER_DEFAULT_SCREEN_DPI : dpi, 96));
      const LONG x = static_cast<LONG>(static_cast<short>(LOWORD(lparam)));
      const LONG y = static_cast<LONG>(static_cast<short>(HIWORD(lparam)));
      const bool left = x < frame.left + resize_border;
      const bool right = x >= frame.right - resize_border;
      const bool top = y < frame.top + resize_border;
      const bool bottom = y >= frame.bottom - resize_border;
      if (left || right || top || bottom) {
        if (top && left) return HTTOPLEFT;
        if (top && right) return HTTOPRIGHT;
        if (bottom && left) return HTBOTTOMLEFT;
        if (bottom && right) return HTBOTTOMRIGHT;
        if (left) return HTLEFT;
        if (right) return HTRIGHT;
        if (top) return HTTOP;
        return HTBOTTOM;
      }
    }
  }
  // A resized, maximized, or DPI-changed window moves the caption buttons, so
  // the draggable strip has to be described again in the new client frame.
  // Return nullopt for messages the host still owns.
  if (message == WM_SIZE || message == WM_DPICHANGED) UpdateTitleBarDragRegions();
  if (message == kRelayoutRootMessage) {
    if (root_relayout_) root_relayout_();
    return 0;
  }
  if (message == kReactChildCloseMessage && child_host_) {
    quitting_ = true;
    PostQuitMessage(0);
    return 0;
  }
  if (message == kReactChildRestoreParentMessage && !child_host_) {
    EnableWindow(window_handle_, TRUE);
    SetForegroundWindow(window_handle_);
    SetFocus(window_handle_);
    return 0;
  }
  if (message == WM_CLOSE && !quitting_) {
    if (!active_route_.empty()) {
      // A settings window's close is a hide, and a hide has nothing to wait
      // for: the window goes away now, and the pane finishes committing the
      // field it had focused behind it.  Ordering the window out first and then
      // asking React meant a large field (the runtime pane's JSON document) held
      // the caption button for as long as its commit took.
      if (!child_host_) ShowWindow(window_handle_, SW_HIDE);
      DispatchAction("request-close-" + WideToUtf8(active_route_));
    }
    return 0;
  }
  if (message == kQuitMessage) {
    quitting_ = true;
    if (window_handle_ != nullptr) PostMessageW(window_handle_, WM_CLOSE, 0, 0);
    // The window may be hidden; end the thread's message loop explicitly so
    // Exit never depends on a hidden window's close path.
    PostQuitMessage(0);
    return 0;
  }
  if (message == kTrayMessage && wparam == tray_.uID) {
    if (lparam == WM_LBUTTONUP || lparam == WM_LBUTTONDBLCLK) {
      DispatchDefaultTrayAction();
    } else if (lparam == WM_RBUTTONUP || lparam == WM_CONTEXTMENU) {
      ShowTrayMenu();
    }
    return 0;
  } else if (message == WM_COMMAND && LOWORD(wparam) >= kTrayMenuFirstCommand &&
             LOWORD(wparam) < kTrayMenuFirstCommand + actions_.size()) {
    DispatchTrayAction(static_cast<size_t>(LOWORD(wparam) - kTrayMenuFirstCommand));
    return 0;
  }
  return std::nullopt;
}

void WinUI3NativeLeaf::ApplyIntegratedTitleBar(bool enabled) {
  if (window_handle_ == nullptr) return;
  if (integrated_title_bar_ == enabled) {
    if (enabled) UpdateTitleBarDragRegions();
    return;
  }
  try {
    auto app_window = winrt::Microsoft::UI::Windowing::AppWindow::GetFromWindowId(
        winrt::Microsoft::UI::GetWindowIdFromWindow(window_handle_));
    auto title_bar = app_window.TitleBar();
    // The AppWindow owns the client calculation: extending into the title bar
    // drops only the caption band and keeps the left, right and bottom resize
    // frame outside the client, so no content sits under the invisible border.
    integrated_title_bar_ = enabled;
    title_bar.ExtendsContentIntoTitleBar(enabled);
    if (enabled) {
      // The React shell paints the strip behind the caption buttons; only the
      // buttons' own hover and pressed states may draw a background.
      title_bar.ButtonBackgroundColor(winrt::Windows::UI::Colors::Transparent());
      title_bar.ButtonInactiveBackgroundColor(winrt::Windows::UI::Colors::Transparent());
    }
    SetWindowPos(
        window_handle_, nullptr, 0, 0, 0, 0,
        SWP_FRAMECHANGED | SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE);
    if (enabled) UpdateTitleBarDragRegions();
  } catch (...) {
    // A host that cannot project an AppWindow keeps its native caption instead
    // of losing every way to move the window.
    integrated_title_bar_ = false;
  }
  // Changing the caption changes the client size without changing the window
  // size, and RNW only re-arranges its root on an AppWindow size change: the
  // root kept the captioned client's height, leaving an empty band below the
  // status bar until the user resized the window.  Queue it instead of arranging
  // here, so the layout never runs inside the window-proc dispatch that the
  // frame change just started.
  RelayoutRootView();
}

void WinUI3NativeLeaf::RelayoutRootView() {
  if (window_handle_ != nullptr) PostMessageW(window_handle_, kRelayoutRootMessage, 0, 0);
}

void WinUI3NativeLeaf::UpdateTitleBarDragRegions() {
  if (window_handle_ == nullptr || !integrated_title_bar_) return;
  try {
    auto app_window = winrt::Microsoft::UI::Windowing::AppWindow::GetFromWindowId(
        winrt::Microsoft::UI::GetWindowIdFromWindow(window_handle_));
    auto title_bar = app_window.TitleBar();
    RECT client{};
    if (!GetClientRect(window_handle_, &client)) return;
    const auto dpi = static_cast<int>(GetDpiForWindow(window_handle_));
    const auto height = std::max<LONG>(
        1, MulDiv(kIntegratedTitleBarHeightDip, dpi, 96));
    const auto width = std::max<LONG>(0, (client.right - client.left) - title_bar.RightInset());
    std::vector<winrt::Windows::Graphics::RectInt32> regions;
    if (width > 0 && client.bottom > 0) {
      regions.push_back({0, 0, width, std::min<LONG>(height, client.bottom)});
    }
    title_bar.SetDragRectangles(regions);
  } catch (...) {
  }
}

void WinUI3NativeLeaf::OpenRoute(std::wstring_view route) {
  auto const previous_route = active_route_;
  active_route_ = route;
  // Only the shared settings shell draws its own title-bar strip.  The
  // provider wizard, the raw file editor, and the
  // hidden home surface keep the native caption they were designed around.
  ApplyIntegratedTitleBar(UsesIntegratedTitleBar(route));
  if (route == L"home") {
    // "home" leaves the settings shell for the tray, mirroring the macOS
    // host: hide the single window instead of showing an empty shell pane.
    if (window_handle_ != nullptr) ShowWindow(window_handle_, SW_HIDE);
    return;
  }
  if (window_handle_ != nullptr) {
    SetWindowTextW(window_handle_, RouteTitle(route).c_str());
    if (!window_sized_) {
      // The host's one window takes the initial size of the route that opened
      // it, and only then: the geometry after that belongs to the user, so a
      // pane switch or a menu action must not snap a resized or maximized
      // window back (macOS only applies geometry when it creates a window).
      const auto frame = FrameTrackSizeForContent(
          window_handle_, RouteInitialContentSize(route), 0, integrated_title_bar_);
      SetWindowPos(
          window_handle_, nullptr, 0, 0, frame.x, frame.y,
          SWP_NOMOVE | SWP_NOACTIVATE | SWP_NOZORDER);
      window_sized_ = true;
    }
    if (IsIconic(window_handle_)) {
      ShowWindow(window_handle_, SW_RESTORE);
    } else if (!IsWindowVisible(window_handle_)) {
      // A tray launch can arrive after the shared window was ordered out.
      // SW_SHOWNORMAL is required here; SetForegroundWindow alone does not
      // make a hidden Win32 window visible or restore its taskbar presence.
      ShowWindow(window_handle_, SW_SHOWNORMAL);
    }
    SetForegroundWindow(window_handle_);
  }
  // Windows hosts one React root for every route: opening a window only sets
  // the native title and geometry, so the shared route has to be told which
  // surface to mount.  Dispatch once per actual change, after the window is
  // active, so a focus call on the route already shown cannot loop.
  if (previous_route != route) {
    DispatchAction("open-" + WideToUtf8(std::wstring(route)));
  }
}

void WinUI3NativeLeaf::CloseRoute(std::wstring_view route) {
  if (active_route_ == route) {
    active_route_.clear();
    // Idempotent: WM_CLOSE already hid the parent window, and a child window
    // still needs its own process to end.
    if (window_handle_ != nullptr) ShowWindow(window_handle_, SW_HIDE);
    if (child_host_) CloseReactChildWindow();
  }
}

POINT WinUI3NativeLeaf::MinimumTrackSizeForActiveRoute() const {
  return FrameTrackSizeForContent(
      window_handle_, RouteMinimumContentSize(active_route_), 0, integrated_title_bar_);
}

bool WinUI3NativeLeaf::SetWindowContentSize(std::wstring_view route, double width, double height) {
  constexpr double kMinimumContentExtent = 128.0;
  constexpr double kMaximumContentExtent = 8192.0;
  if (window_handle_ == nullptr || active_route_ != route || !std::isfinite(width) || !std::isfinite(height) ||
      width < kMinimumContentExtent || height < kMinimumContentExtent ||
      width > kMaximumContentExtent || height > kMaximumContentExtent) {
    return false;
  }

  const auto frame = FrameTrackSizeForContent(
      window_handle_,
      {static_cast<LONG>(std::lround(width)), static_cast<LONG>(std::lround(height))},
      0,
      integrated_title_bar_);
  return SetWindowPos(
      window_handle_,
      nullptr,
      0,
      0,
      frame.x,
      frame.y,
      SWP_NOMOVE | SWP_NOACTIVATE | SWP_NOZORDER) != FALSE;
}

std::optional<std::wstring> WinUI3NativeLeaf::ShowDecisionWindow(
    std::wstring_view title,
    std::wstring_view message,
    std::vector<DecisionAnswer> const& answers) const {
  namespace xaml = winrt::Microsoft::UI::Xaml;
  namespace controls = winrt::Microsoft::UI::Xaml::Controls;
  if (title.empty() || answers.empty() || answers.size() > 3) return std::nullopt;
  auto cancel_answer = std::find_if(answers.begin(), answers.end(), [](auto const& answer) { return answer.cancel; });
  if (cancel_answer == answers.end()) return std::nullopt;
  auto primary_answer = std::find_if(answers.begin(), answers.end(), [](auto const& answer) { return answer.primary; });
  if (primary_answer == answers.end()) primary_answer = std::prev(answers.end());

  // The question's own width decides the window, the way a macOS alert does: as
  // narrow as its text allows, never wider than the maximum, so a two-word
  // confirmation is a small dialog and not a 440 pt box.
  constexpr double kDialogMinWidth = 300;
  constexpr double kDialogMaxWidth = 420;
  constexpr double kDialogMargin = 20;
  XamlDialog dialog;
  dialog.Title(winrt::hstring(title));

  controls::StackPanel root;
  root.Spacing(16);
  root.Margin(xaml::Thickness{kDialogMargin, kDialogMargin, kDialogMargin, kDialogMargin});

  // The dialog opens on its whole message: the body wraps at the dialog's own
  // width and the window grows to the text it carries instead of clipping a
  // key's model list in a fixed box.
  double message_height = 0;
  double text_width = kDialogMinWidth - kDialogMargin * 2;
  const bool has_message = !message.empty();
  if (has_message) {
    controls::TextBlock body;
    body.FontSize(kUIFontSize);
    body.Text(winrt::hstring(message));
    body.TextWrapping(xaml::TextWrapping::Wrap);
    root.Children().Append(body);
    try {
      // The unwrapped width first, so a short message keeps a narrow dialog.
      body.Measure(winrt::Windows::Foundation::Size{1.0e7f, 1.0e7f});
      text_width = std::clamp(
          static_cast<double>(body.DesiredSize().Width),
          kDialogMinWidth - kDialogMargin * 2,
          kDialogMaxWidth - kDialogMargin * 2);
      body.Measure(winrt::Windows::Foundation::Size{static_cast<float>(text_width), 1.0e7f});
      message_height = static_cast<double>(body.DesiredSize().Height);
    } catch (...) {
    }
    if (!(message_height > 0)) message_height = 60;
  }
  const double dialog_width = text_width + kDialogMargin * 2;
  const double dialog_height = std::min(460.0, kDialogMargin * 2 + message_height + (has_message ? 16 : 0) + 34);

  controls::StackPanel actions;
  actions.Orientation(controls::Orientation::Horizontal);
  actions.HorizontalAlignment(xaml::HorizontalAlignment::Right);
  actions.Spacing(8);
  // The answer runs along the trailing edge with the caller's last answer (the
  // primary one) outermost, which is where the macOS panel draws it.
  std::wstring answer;
  controls::Button primary_button{nullptr};
  for (auto const& entry : answers) {
    controls::Button button;
    button.FontSize(kUIFontSize);
    button.Content(winrt::box_value(winrt::hstring(entry.label.empty() ? Localized("ok", L"OK") : entry.label)));
    if (entry.destructive) {
      // A destructive answer draws with the system's own critical ink, the way
      // the macOS panel draws it red.
      winrt::Windows::UI::Color critical{255, 196, 43, 28};
      try {
        auto resources = xaml::Application::Current().Resources();
        auto brush = resources.Lookup(winrt::box_value(winrt::hstring(L"SystemFillColorCriticalBrush")))
                         .try_as<xaml::Media::SolidColorBrush>();
        button.Foreground(brush ? brush : xaml::Media::SolidColorBrush(critical));
      } catch (...) {
        button.Foreground(xaml::Media::SolidColorBrush(critical));
      }
    }
    const std::wstring id = entry.id;
    button.Click([&dialog, &answer, id](auto const&, auto const&) {
      answer = id;
      dialog.Close();
    });
    if (entry.primary) primary_button = button;
    actions.Children().Append(button);
  }
  root.Children().Append(actions);
  dialog.Content(root);

  bool finished = false;
  dialog.Closed([&finished](auto const&, auto const&) { finished = true; });
  // Return answers the primary and Escape is the question's own way out, exactly
  // as the macOS panel answers: without them the only keyboard answer was
  // whichever control happened to hold focus.
  const std::wstring primary_id = primary_answer->id;
  const std::wstring cancel_id = cancel_answer->id;
  root.KeyDown([&dialog, &answer, primary_id, cancel_id](
                   auto const&, winrt::Microsoft::UI::Xaml::Input::KeyRoutedEventArgs const& args) {
    const auto key = args.Key();
    if (key == winrt::Windows::System::VirtualKey::Escape) {
      args.Handled(true);
      answer = cancel_id;
      dialog.Close();
      return;
    }
    if (key == winrt::Windows::System::VirtualKey::Enter) {
      args.Handled(true);
      answer = primary_id;
      dialog.Close();
    }
  });
  if (primary_button) primary_button.Focus(xaml::FocusState::Programmatic);
  if (!RunOwnedModalWindow(
          dialog,
          window_handle_,
          {static_cast<int32_t>(std::lround(dialog_width)), static_cast<int32_t>(std::lround(dialog_height))},
          finished))
    return std::nullopt;
  // A window closed by its own button (or its title bar) answers nothing: the
  // caller reads that as cancelled.
  if (answer.empty()) return std::nullopt;
  return answer;
}

int WinUI3NativeLeaf::DecideRememberChoice(
    std::wstring_view title,
    std::wstring_view message,
    std::wstring_view session_label,
    std::wstring_view remember_label,
    std::wstring_view auto_group_label) const {
  DecisionAnswer session;
  session.id = L"session";
  session.label = std::wstring(session_label);
  session.cancel = true;
  DecisionAnswer remember;
  remember.id = L"remember";
  remember.label = std::wstring(remember_label);
  remember.primary = true;
  DecisionAnswer auto_group;
  auto_group.id = L"remember_auto";
  auto_group.label = std::wstring(auto_group_label);
  auto answer = ShowDecisionWindow(title, message, {session, remember, auto_group});
  // A window that went away without an answer is the session-only answer,
  // exactly as Escape is.
  if (!answer.has_value()) return 0;
  if (*answer == L"remember_auto") return 2;
  if (*answer == L"remember") return 1;
  return 0;
}

bool WinUI3NativeLeaf::Confirm(
    std::wstring_view title,
    std::wstring_view message,
    std::wstring_view confirm_label,
    std::wstring_view cancel_label,
    bool destructive) {
  DecisionAnswer cancel_answer;
  cancel_answer.id = L"cancel";
  // The dismissing answer keeps the caller's own words when the question means
  // more by 取消 than "no answer" (a move that would be cancelled, not a
  // question left unanswered), and falls back to the host's localized 取消
  // when the caller names nothing.
  cancel_answer.label = cancel_label.empty() ? Localized("cancel", L"Cancel") : std::wstring(cancel_label);
  cancel_answer.cancel = true;
  DecisionAnswer confirm_answer;
  confirm_answer.id = L"confirm";
  confirm_answer.label = confirm_label.empty() ? Localized("ok", L"OK") : std::wstring(confirm_label);
  confirm_answer.primary = true;
  confirm_answer.destructive = destructive;
  auto answer = ShowDecisionWindow(title, message, {cancel_answer, confirm_answer});
  return answer.has_value() && *answer == L"confirm";
}

void WinUI3NativeLeaf::ShowReadOnlyText(
    std::wstring_view title,
    std::wstring_view text,
    std::wstring_view close_label,
    std::wstring_view language,
    std::wstring_view html) {
  if (html.empty() || html.size() > 4 * 1024 * 1024 ||
      text.size() > 2 * 1024 * 1024 ||
      (language != L"json" && language != L"toml" && language != L"text")) return;
  namespace xaml = winrt::Microsoft::UI::Xaml;
  namespace controls = winrt::Microsoft::UI::Xaml::Controls;

  auto state = std::make_shared<ReadOnlyCodeViewerState>();
  XamlDialog dialog;
  state->dialog = dialog;
  dialog.Title(winrt::hstring(title));

  controls::Grid root;
  root.RowDefinitions().Append(controls::RowDefinition());
  controls::RowDefinition action_row;
  action_row.Height(xaml::GridLengthHelper::Auto());
  root.RowDefinitions().Append(action_row);

  controls::WebView2 viewer;
  state->webview = viewer;
  viewer.Margin(xaml::Thickness{16, 16, 16, 12});
  winrt::Microsoft::UI::Xaml::Automation::AutomationProperties::SetName(
      viewer, Localized("logOriginal", L"Original log record"));
  state->navigation_completed_token = viewer.NavigationCompleted(
      [weak_state = std::weak_ptr<ReadOnlyCodeViewerState>(state)](auto const&, auto const& args) {
        if (!args.IsSuccess()) FailReadOnlyCodeViewer(weak_state);
      });
  root.Children().Append(viewer);

  controls::StackPanel actions;
  actions.Orientation(controls::Orientation::Horizontal);
  actions.HorizontalAlignment(xaml::HorizontalAlignment::Right);
  actions.Margin(xaml::Thickness{16, 0, 16, 16});
  actions.SetValue(controls::Grid::RowProperty(), winrt::box_value(1));
  controls::Button close;
  close.FontSize(kUIFontSize);
  close.Content(winrt::box_value(winrt::hstring(close_label)));
  actions.Children().Append(close);
  root.Children().Append(actions);
  dialog.Content(root);

  auto weak_state = std::weak_ptr<ReadOnlyCodeViewerState>(state);
  close.Click([weak_state](auto const&, auto const&) {
    if (auto current = weak_state.lock(); current && !current->finished) current->dialog.Close();
  });
  dialog.Closed([weak_state](auto const&, auto const&) {
    if (auto current = weak_state.lock()) current->finished = true;
  });
  const auto viewer_html = winrt::hstring(html);
  const auto viewer_text = winrt::hstring(text);
  const auto viewer_language = winrt::hstring(language);
  state->activated_token = dialog.Activated(
      [weak_state, viewer_html, viewer_text, viewer_language](auto const&, auto const&) {
        auto current = weak_state.lock();
        if (!current || current->finished || current->started) return;
        current->started = true;
        InitializeReadOnlyCodeViewer(weak_state, viewer_html, viewer_text, viewer_language);
      });

  RunOwnedModalWindow(dialog, window_handle_, {760, 520}, state->finished);
  try {
    if (state->core && state->web_message_token.value != 0) {
      state->core.WebMessageReceived(state->web_message_token);
    }
  } catch (...) {
  }
  try {
    if (state->webview && state->navigation_completed_token.value != 0) {
      state->webview.NavigationCompleted(state->navigation_completed_token);
    }
  } catch (...) {
  }
  try {
    if (state->dialog && state->activated_token.value != 0) {
      state->dialog.Activated(state->activated_token);
    }
  } catch (...) {
  }
  try {
    if (state->core) state->core.Stop();
  } catch (...) {
  }
  state->core = nullptr;
  state->webview = nullptr;
  state->dialog = nullptr;
}

std::optional<std::pair<size_t, size_t>> WinUI3NativeLeaf::ShowGroupedActionMenu(
    std::wstring_view title,
    std::vector<NativeMenuGroup> const& groups,
    NativeMenuAnchor anchor) {
  if (!window_handle_ || title.empty() || groups.empty() || groups.size() > 32) return std::nullopt;
  if (!std::isfinite(anchor.x) || !std::isfinite(anchor.y) || !std::isfinite(anchor.width) || !std::isfinite(anchor.height) ||
      anchor.x < 0 || anchor.y < 0 || anchor.width <= 0 || anchor.height <= 0 ||
      anchor.width > 8192 || anchor.height > 8192) return std::nullopt;
  RECT client{};
  if (!GetClientRect(window_handle_, &client) || anchor.x + anchor.width > client.right + 1 ||
      anchor.y + anchor.height > client.bottom + 1) return std::nullopt;
  HMENU menu = CreatePopupMenu();
  if (!menu) return std::nullopt;
  for (size_t group_index = 0; group_index < groups.size(); ++group_index) {
    auto const& group = groups[group_index];
    if (group.title.empty() || group.title.size() > 240 || group.items.empty() || group.items.size() > 64) {
      DestroyMenu(menu);
      return std::nullopt;
    }
    // The provider is the group's own caption: a disabled row keeps the list
    // one menu deep, with its models directly underneath.
    AppendMenuW(menu, MF_STRING | MF_DISABLED, 0, group.title.c_str());
    for (size_t item_index = 0; item_index < group.items.size(); ++item_index) {
      auto const& item = group.items[item_index];
      if (item.empty() || item.size() > 240) {
        DestroyMenu(menu);
        return std::nullopt;
      }
      AppendMenuW(menu, MF_STRING, static_cast<UINT_PTR>(group_index * 1'000 + item_index + 1), item.c_str());
    }
  }
  // React Native reports window-local DIPs from the top-left. Convert to
  // physical client pixels and anchor below the button, independent of the
  // current mouse position.
  const UINT dpi = std::max<UINT>(GetDpiForWindow(window_handle_), USER_DEFAULT_SCREEN_DPI);
  POINT point{
      MulDiv(static_cast<int>(std::lround(anchor.x)), static_cast<int>(dpi), USER_DEFAULT_SCREEN_DPI),
      MulDiv(static_cast<int>(std::lround(anchor.y + anchor.height)), static_cast<int>(dpi), USER_DEFAULT_SCREEN_DPI),
  };
  ClientToScreen(window_handle_, &point);
  const UINT selected = TrackPopupMenu(menu, TPM_RETURNCMD | TPM_RIGHTBUTTON, point.x, point.y, 0, window_handle_, nullptr);
  DestroyMenu(menu);
  if (selected == 0) return std::nullopt;
  const size_t tag = static_cast<size_t>(selected - 1);
  return std::make_pair(tag / 1'000, tag % 1'000);
}

std::optional<size_t> WinUI3NativeLeaf::ShowActionMenu(
    std::wstring_view title,
    std::vector<std::wstring> const& items,
    NativeMenuAnchor anchor,
    std::vector<size_t> const& disabledIndices) {
  if (!window_handle_ || title.empty() || items.empty() || items.size() > 32) return std::nullopt;
  if (!std::isfinite(anchor.x) || !std::isfinite(anchor.y) || !std::isfinite(anchor.width) || !std::isfinite(anchor.height) ||
      anchor.x < 0 || anchor.y < 0 || anchor.width <= 0 || anchor.height <= 0 ||
      anchor.width > 8192 || anchor.height > 8192) return std::nullopt;
  RECT client{};
  if (!GetClientRect(window_handle_, &client) || anchor.x + anchor.width > client.right + 1 || anchor.y + anchor.height > client.bottom + 1) return std::nullopt;
  HMENU menu = CreatePopupMenu();
  if (!menu) return std::nullopt;
  for (size_t index = 0; index < items.size(); ++index) {
    if (items[index].empty() || items[index].size() > 240) {
      DestroyMenu(menu);
      return std::nullopt;
    }
    // A row the caller marked unavailable stays in the list, greyed: it names
    // a relay the user knows, and a menu that hid it left nothing to aim at
    // when the session it needs has simply lapsed.
    const bool unavailable =
        std::find(disabledIndices.begin(), disabledIndices.end(), index) != disabledIndices.end();
    AppendMenuW(menu, MF_STRING | (unavailable ? MF_GRAYED : MF_ENABLED),
        static_cast<UINT_PTR>(index + 1), items[index].c_str());
  }
  // React Native reports window-local DIPs from the top-left. Convert to
  // physical client pixels and anchor below the button, independent of the
  // current mouse position.
  const UINT dpi = std::max<UINT>(GetDpiForWindow(window_handle_), USER_DEFAULT_SCREEN_DPI);
  POINT point{
      MulDiv(static_cast<int>(std::lround(anchor.x)), static_cast<int>(dpi), USER_DEFAULT_SCREEN_DPI),
      MulDiv(static_cast<int>(std::lround(anchor.y + anchor.height)), static_cast<int>(dpi), USER_DEFAULT_SCREEN_DPI),
  };
  ClientToScreen(window_handle_, &point);
  const UINT selected = TrackPopupMenu(menu, TPM_RETURNCMD | TPM_RIGHTBUTTON, point.x, point.y, 0, window_handle_, nullptr);
  DestroyMenu(menu);
  return selected > 0 && selected <= items.size() ? std::optional<size_t>(selected - 1) : std::nullopt;
}

std::optional<std::vector<std::wstring>> WinUI3NativeLeaf::ChooseModelsToAdd(
    std::vector<std::wstring> models,
    std::wstring provider_name,
    std::wstring key_name) {
  namespace xaml = winrt::Microsoft::UI::Xaml;
  namespace controls = winrt::Microsoft::UI::Xaml::Controls;

  auto format_template = [](std::wstring text, std::wstring_view key, std::wstring_view value) {
    size_t position = 0;
    while ((position = text.find(key, position)) != std::wstring::npos) {
      text.replace(position, key.size(), value);
      position += value.size();
    }
    return text;
  };
  struct ChooserState {
    std::vector<std::wstring> models;
    std::vector<bool> selected;
    std::wstring query;
    controls::ListView list{nullptr};
    controls::TextBlock summary{nullptr};
    controls::Button all{nullptr};
    controls::Button invert{nullptr};
    controls::Button add{nullptr};
    controls::TextBlock empty_state{nullptr};
    XamlDialog dialog{nullptr};
    bool finished = false;
    bool accepted = false;
  };
  auto state = std::make_shared<ChooserState>();
  state->models = std::move(models);
  state->selected.assign(state->models.size(), false);

  XamlDialog dialog;
  state->dialog = dialog;
  dialog.Title(Localized("modelChooserTitle", L"Choose Models to Add"));

  controls::StackPanel root;
  root.Spacing(8);
  root.Margin(xaml::Thickness{20, 16, 20, 16});

  controls::TextBlock title;
  title.Text(Localized("modelChooserHeading", L"Choose models to add"));
  title.FontSize(kUIFontSize);
  // The heading step matches the macOS panel's (`nativeHeadingFont`): one
  // semibold step inside a native window, whichever host draws it.
  title.FontWeight(winrt::Windows::UI::Text::FontWeights::SemiBold());
  root.Children().Append(title);

  controls::TextBlock subtitle;
  subtitle.FontSize(kUIFontSize);
  subtitle.Text(Localized("modelChooserProvider", L"Provider") + L": " + provider_name +
                L"    " + Localized("modelChooserKey", L"Key") + L": " + key_name);
  subtitle.TextTrimming(winrt::Microsoft::UI::Xaml::TextTrimming::CharacterEllipsis);
  root.Children().Append(subtitle);

  controls::TextBox search;
  search.FontSize(kUIFontSize);
  search.PlaceholderText(Localized("modelChooserSearch", L"Search models"));
  root.Children().Append(search);

  controls::Grid controls_row;
  controls_row.ColumnDefinitions().Append(controls::ColumnDefinition());
  controls::ColumnDefinition summary_column;
  summary_column.Width(xaml::GridLengthHelper::Auto());
  controls_row.ColumnDefinitions().Append(summary_column);
  controls::StackPanel selection_buttons;
  selection_buttons.Orientation(controls::Orientation::Horizontal);
  selection_buttons.Spacing(8);
  controls::Button all;
  all.FontSize(kUIFontSize);
  all.Content(winrt::box_value(Localized("modelChooserAll", L"All")));
  winrt::Microsoft::UI::Xaml::Automation::AutomationProperties::SetHelpText(
      all, Localized("modelChooserSelectAllVisible", L"Select all visible models"));
  controls::Button invert;
  invert.FontSize(kUIFontSize);
  invert.Content(winrt::box_value(Localized("modelChooserInvert", L"Invert")));
  winrt::Microsoft::UI::Xaml::Automation::AutomationProperties::SetHelpText(
      invert, Localized("modelChooserInvertVisible", L"Invert visible model selection"));
  state->all = all;
  state->invert = invert;
  selection_buttons.Children().Append(all);
  selection_buttons.Children().Append(invert);
  controls_row.Children().Append(selection_buttons);
  controls::TextBlock summary;
  summary.FontSize(kUIFontSize);
  state->summary = summary;
  summary.VerticalAlignment(xaml::VerticalAlignment::Center);
  summary.HorizontalAlignment(xaml::HorizontalAlignment::Right);
  summary.SetValue(controls::Grid::ColumnProperty(), winrt::box_value(1));
  controls_row.Children().Append(summary);
  root.Children().Append(controls_row);

  controls::ListView list;
  state->list = list;
  list.SelectionMode(controls::ListViewSelectionMode::None);
  list.MinHeight(220);
  list.MaxHeight(480);
  list.Height(420);
  list.HorizontalAlignment(xaml::HorizontalAlignment::Stretch);
  list.VerticalAlignment(xaml::VerticalAlignment::Stretch);
  controls::Grid list_host;
  list_host.MinHeight(220);
  list_host.MaxHeight(480);
  list_host.Height(420);
  list_host.Children().Append(list);
  controls::TextBlock empty_state;
  empty_state.FontSize(kUIFontSize);
  empty_state.HorizontalAlignment(xaml::HorizontalAlignment::Center);
  empty_state.VerticalAlignment(xaml::VerticalAlignment::Center);
  empty_state.TextAlignment(xaml::TextAlignment::Center);
  empty_state.TextWrapping(xaml::TextWrapping::Wrap);
  empty_state.IsHitTestVisible(false);
  empty_state.Visibility(xaml::Visibility::Collapsed);
  state->empty_state = empty_state;
  list_host.Children().Append(empty_state);
  root.Children().Append(list_host);

  controls::StackPanel actions;
  actions.Orientation(controls::Orientation::Horizontal);
  actions.HorizontalAlignment(xaml::HorizontalAlignment::Right);
  actions.Spacing(8);
  controls::Button cancel;
  cancel.FontSize(kUIFontSize);
  cancel.Content(winrt::box_value(winrt::hstring(Localized("cancel", L"Cancel"))));
  controls::Button add;
  add.FontSize(kUIFontSize);
  add.Content(winrt::box_value(Localized("modelChooserAddSelected", L"Add Selected")));
  add.IsEnabled(false);
  state->add = add;
  actions.Children().Append(cancel);
  actions.Children().Append(add);
  root.Children().Append(actions);
  dialog.Content(root);

  auto weak_state = std::weak_ptr<ChooserState>(state);
  auto const count_template = Localized("modelChooserCount", L"{count} models");
  auto const filtered_count_template = Localized("modelChooserCountFiltered", L"{visible} of {total} models");
  auto const selected_count_template = Localized("modelChooserCountSelected", L"{count} selected");
  auto const empty_label = Localized("modelChooserEmpty", L"No models available");
  auto const no_matches_label = Localized("modelChooserNoMatches", L"No matching models");
  auto refresh = [weak_state, format_template, count_template, filtered_count_template, selected_count_template, empty_label, no_matches_label] {
    auto state = weak_state.lock();
    if (!state) return;
    state->list.Items().Clear();
    auto query = FoldModelSearchText(state->query);
    size_t visible = 0;
    size_t selected = 0;
    for (size_t index = 0; index < state->models.size(); ++index) {
      if (state->selected[index]) ++selected;
      if (!query.empty() && FoldModelSearchText(state->models[index]).find(query) == std::wstring::npos) continue;
      controls::CheckBox item;
      item.FontSize(kUIFontSize);
      item.Content(winrt::box_value(state->models[index]));
      item.IsChecked(static_cast<bool>(state->selected[index]));
      item.HorizontalAlignment(xaml::HorizontalAlignment::Stretch);
      item.Click([weak_state, index, format_template, count_template, filtered_count_template, selected_count_template](auto const& sender, auto const&) {
        if (auto current = weak_state.lock(); current && index < current->selected.size()) {
          auto checked = sender.as<controls::CheckBox>().IsChecked();
          current->selected[index] = checked && checked.Value();
          current->add.IsEnabled(std::any_of(current->selected.begin(), current->selected.end(), [](bool value) { return value; }));
          size_t visible_count = 0;
          auto query_text = FoldModelSearchText(current->query);
          for (auto const& model : current->models) {
            if (query_text.empty() || FoldModelSearchText(model).find(query_text) != std::wstring::npos) ++visible_count;
          }
          size_t selected_count = static_cast<size_t>(std::count(current->selected.begin(), current->selected.end(), true));
          std::wstring label = query_text.empty()
              ? format_template(count_template, L"{count}", std::to_wstring(current->models.size()))
              : format_template(
                    format_template(filtered_count_template, L"{visible}", std::to_wstring(visible_count)),
                    L"{total}", std::to_wstring(current->models.size()));
          if (selected_count > 0) {
            label += L"  |  " + format_template(selected_count_template, L"{count}", std::to_wstring(selected_count));
          }
          current->summary.Text(label);
        }
      });
      state->list.Items().Append(item);
      ++visible;
    }
    state->all.IsEnabled(visible > 0);
    state->invert.IsEnabled(visible > 0);
    state->add.IsEnabled(selected > 0);
    const auto& empty_message = state->models.empty() ? empty_label : no_matches_label;
    state->empty_state.Text(empty_message);
    state->empty_state.Visibility(
        visible == 0 ? xaml::Visibility::Visible : xaml::Visibility::Collapsed);
    std::wstring label = query.empty()
        ? format_template(count_template, L"{count}", std::to_wstring(state->models.size()))
        : format_template(
              format_template(filtered_count_template, L"{visible}", std::to_wstring(visible)),
              L"{total}", std::to_wstring(state->models.size()));
    if (selected > 0) {
      label += L"  |  " + format_template(selected_count_template, L"{count}", std::to_wstring(selected));
    }
    state->summary.Text(label);
  };

  search.TextChanged([weak_state, refresh](auto const& sender, auto const&) {
    auto state = weak_state.lock();
    if (!state) return;
    state->query = std::wstring(sender.as<controls::TextBox>().Text());
    refresh();
  });
  all.Click([weak_state, refresh](auto const&, auto const&) {
    auto state = weak_state.lock();
    if (!state) return;
    auto query = FoldModelSearchText(state->query);
    for (size_t index = 0; index < state->models.size(); ++index) {
      if (query.empty() || FoldModelSearchText(state->models[index]).find(query) != std::wstring::npos) state->selected[index] = true;
    }
    refresh();
  });
  invert.Click([weak_state, refresh](auto const&, auto const&) {
    auto state = weak_state.lock();
    if (!state) return;
    auto query = FoldModelSearchText(state->query);
    for (size_t index = 0; index < state->models.size(); ++index) {
      if (query.empty() || FoldModelSearchText(state->models[index]).find(query) != std::wstring::npos) state->selected[index] = !state->selected[index];
    }
    refresh();
  });
  cancel.Click([dialog](auto const&, auto const&) { dialog.Close(); });
  add.Click([weak_state](auto const&, auto const&) {
    if (auto state = weak_state.lock()) {
      state->accepted = true;
      state->dialog.Close();
    }
  });
  dialog.Closed([weak_state](auto const&, auto const&) {
    if (auto state = weak_state.lock()) state->finished = true;
  });
  refresh();

  if (!RunOwnedModalWindow(dialog, window_handle_, {560, 650}, state->finished) || !state->accepted) {
    return std::nullopt;
  }
  std::vector<std::wstring> selected;
  for (size_t index = 0; index < state->models.size(); ++index) {
    if (state->selected[index]) selected.push_back(state->models[index]);
  }
  return selected;
}

std::optional<NativeSecretEditResult> WinUI3NativeLeaf::EditSecret(
    std::wstring_view title,
    bool allow_clear,
    bool present,
    std::wstring_view initial) {
  auto const show_clear = allow_clear && present;
  DialogTemplateBuilder builder(DS_MODALFRAME | DS_SETFONT | WS_POPUP | WS_CAPTION | WS_SYSMENU, title, 300, 80,
      static_cast<WORD>(show_clear ? 4 : 3));
  builder.Font(9, L"Segoe UI");
  // The proxy key is the one credential this window shows in the clear so it
  // can be copied into a client, exactly as the previous inline field did.
  builder.Item(
      WS_CHILD | WS_VISIBLE | WS_TABSTOP | ES_AUTOHSCROLL,
      WS_EX_CLIENTEDGE,
      10, 10, 280, 14,
      kSecretEditId,
      kDialogEditClass,
      L"");
  auto const cancel_label = Localized("cancel", L"Cancel");
  auto const clear_label = Localized("clear", L"Clear");
  auto const set_label = Localized("set", L"Set");
  builder.Item(
      WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_PUSHBUTTON,
      0,
      228, 34, 62, 16,
      IDCANCEL,
      kDialogButtonClass,
      cancel_label);
  if (show_clear) {
    builder.Item(
        WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_PUSHBUTTON,
        0,
        160, 34, 62, 16,
        kSecretClearId,
        kDialogButtonClass,
        clear_label);
  }
  builder.Item(
      WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_DEFPUSHBUTTON,
      0,
      92, 34, 62, 16,
      kSecretSetId,
      kDialogButtonClass,
      set_label);

  auto const instance = GetModuleHandleW(nullptr);
  SecretDialogState state;
  state.initial = std::wstring(initial);
  auto const shown = DialogBoxIndirectParamW(
      instance,
      reinterpret_cast<LPCDLGTEMPLATEW>(const_cast<BYTE*>(builder.data().data())),
      window_handle_,
      SecretDialogProc,
      reinterpret_cast<LPARAM>(&state));
  if (shown == -1 || !state.result) return std::nullopt;
  return state.result;
}

std::optional<GroupManagerResult> WinUI3NativeLeaf::ShowGroupManager(
    std::wstring title,
    std::wstring account_label,
    std::wstring account_id,
    std::vector<GroupManagerGroup> groups,
    std::vector<GroupManagerKey> keys,
    GroupManagerLabels labels,
    bool auto_grouping) {
  namespace xaml = winrt::Microsoft::UI::Xaml;
  namespace controls = winrt::Microsoft::UI::Xaml::Controls;

  struct SheetRow {
    std::wstring id;
    std::wstring name;
    std::wstring group_id;
    std::wstring group_label;
    std::wstring multiplier;
    // The station's credential-presence sentinel and the models it reports for
    // the key; the plaintext value stays behind Core's capability.
    std::wstring hint;
    std::vector<std::wstring> models;
    std::wstring original_name;
    std::wstring original_group_id;
    bool original_enabled = true;
    bool enabled = true;
    bool deleted = false;
    bool draft = false;
    // A row 自动分组's own preview derived for a group that has no key yet.  It
    // is a draft because saving the switch is what creates it, but it is *not* a
    // pending edit: it is the layout the checked switch already states, so the
    // list draws it like any other row.  Only a row the user added with ＋ is a
    // pending create, and only that one is dimmed.
    bool preview = false;
  };

  auto rows = std::make_shared<std::vector<SheetRow>>();
  for (auto const& key : keys) {
    SheetRow row;
    row.id = key.id;
    row.name = key.name;
    row.group_id = key.group_id;
    row.group_label = key.group_label;
    row.multiplier = key.multiplier;
    row.hint = key.hint;
    row.models = SplitLines(key.models);
    row.original_name = key.name;
    row.original_group_id = key.group_id;
    rows->push_back(std::move(row));
  }  auto syncing = std::make_shared<bool>(false);
  auto applied = std::make_shared<bool>(false);

  auto theme_brush = [](wchar_t const* resource, winrt::Windows::UI::Color fallback) {
    try {
      auto resources = winrt::Microsoft::UI::Xaml::Application::Current().Resources();
      auto value = resources.Lookup(winrt::box_value(winrt::hstring(resource)));
      if (auto brush = value.try_as<winrt::Microsoft::UI::Xaml::Media::SolidColorBrush>()) return brush;
    } catch (...) {
    }
    return winrt::Microsoft::UI::Xaml::Media::SolidColorBrush(fallback);
  };
  auto group_index_for = [&groups](std::wstring const& id) -> int32_t {
    for (size_t index = 0; index < groups.size(); ++index) {
      if (groups[index].id == id) return static_cast<int32_t>(index);
    }
    return -1;
  };

  XamlDialog dialog;
  dialog.Title(winrt::hstring(title));
  controls::StackPanel root;
  root.Spacing(8);
  root.Margin(xaml::Thickness{20, 16, 20, 16});

  controls::TextBlock account;
  account.FontSize(kUIFontSize);
  account.Text(winrt::hstring(account_label));
  account.TextTrimming(winrt::Microsoft::UI::Xaml::TextTrimming::CharacterEllipsis);
  root.Children().Append(account);

  // Master-detail body: the key list with the ＋ / － toolbar on the left, the
  // selected key on the right, and Close / Apply in the footer.
  controls::Grid layout;
  controls::ColumnDefinition left_column;
  left_column.Width(xaml::GridLengthHelper::FromPixels(360));
  controls::ColumnDefinition right_column;
  // The detail column states the key's facts at half the key list's width, so
  // the sheet carries no empty right half.
  right_column.Width(xaml::GridLengthHelper::FromPixels(190));
  layout.ColumnDefinitions().Append(left_column);
  layout.ColumnDefinitions().Append(right_column);
  controls::RowDefinition body_row;
  controls::RowDefinition footer_row;
  footer_row.Height(xaml::GridLengthHelper::Auto());
  layout.RowDefinitions().Append(body_row);
  layout.RowDefinitions().Append(footer_row);

  controls::Grid left;
  controls::RowDefinition list_header_row;
  list_header_row.Height(xaml::GridLengthHelper::Auto());
  left.RowDefinitions().Append(list_header_row);
  left.RowDefinitions().Append(controls::RowDefinition());
  controls::Grid list_header;
  controls::ColumnDefinition list_title_column;
  controls::ColumnDefinition remove_column;
  remove_column.Width(xaml::GridLengthHelper::Auto());
  controls::ColumnDefinition add_column;
  add_column.Width(xaml::GridLengthHelper::Auto());
  list_header.ColumnDefinitions().Append(list_title_column);
  list_header.ColumnDefinitions().Append(remove_column);
  list_header.ColumnDefinitions().Append(add_column);
  controls::TextBlock list_title;
  list_title.FontSize(kUIFontSize);
  list_title.FontWeight(winrt::Windows::UI::Text::FontWeights::SemiBold());
  list_title.Text(winrt::hstring(labels.list_label));
  list_title.VerticalAlignment(xaml::VerticalAlignment::Center);
  controls::Grid::SetColumn(list_title, 0);
  list_header.Children().Append(list_title);
  // ± ride the list header as the app's compact icon buttons do: one square
  // small control each, four points apart.
  controls::Button add_button;
  add_button.FontSize(kUIFontSize);
  add_button.Content(winrt::box_value(winrt::hstring(L"+")));
  add_button.MinWidth(22);
  add_button.Width(22);
  add_button.Margin(xaml::Thickness{4, 0, 0, 0});
  // ＋ sits left of － at the key list's top-right, like the macOS sheet.
  controls::Grid::SetColumn(add_button, 1);
  list_header.Children().Append(add_button);
  controls::Button remove_button;
  remove_button.FontSize(kUIFontSize);
  remove_button.Content(winrt::box_value(winrt::hstring(L"\u2212")));
  remove_button.MinWidth(22);
  remove_button.Width(22);
  remove_button.Margin(xaml::Thickness{4, 0, 0, 0});
  controls::Grid::SetColumn(remove_button, 2);
  list_header.Children().Append(remove_button);
  left.Children().Append(list_header);

  controls::Border list_frame;
  list_frame.BorderThickness(xaml::Thickness{1, 1, 1, 1});
  list_frame.BorderBrush(theme_brush(
      L"ControlStrokeColorDefaultBrush", winrt::Windows::UI::Color{255, 140, 140, 140}));
  list_frame.Background(theme_brush(
      L"ControlFillColorDefaultBrush", winrt::Windows::UI::Color{255, 255, 255, 255}));
  // Column labels head the list so 名称 / 分组 / 倍率 stay readable while
  // 自动分组 disables the detail pane.  The group and multiplier columns keep
  // fixed widths in the header and in every row so both stay aligned.
  constexpr double kNameColumnWidth = 160;
  constexpr double kGroupColumnWidth = 110;
  constexpr double kMultiplierColumnWidth = 74;
  controls::Grid list_body;
  controls::RowDefinition list_columns_row;
  list_columns_row.Height(xaml::GridLengthHelper::Auto());
  list_body.RowDefinitions().Append(list_columns_row);
  list_body.RowDefinitions().Append(controls::RowDefinition());
  controls::Grid list_columns;
  controls::ColumnDefinition columns_name;
  controls::ColumnDefinition columns_group;
  controls::ColumnDefinition columns_multiplier;
  columns_name.Width(xaml::GridLengthHelper::FromPixels(kNameColumnWidth));
  columns_group.Width(xaml::GridLengthHelper::FromPixels(kGroupColumnWidth));
  columns_multiplier.Width(xaml::GridLengthHelper::FromPixels(kMultiplierColumnWidth));
  list_columns.ColumnDefinitions().Append(columns_name);
  list_columns.ColumnDefinitions().Append(columns_group);
  list_columns.ColumnDefinitions().Append(columns_multiplier);
  auto append_column_label = [&](int32_t column, std::wstring const& text) {
    controls::TextBlock label;
    label.FontSize(kUIFontSize);
    label.VerticalAlignment(xaml::VerticalAlignment::Center);
    label.Text(winrt::hstring(text));
    label.TextTrimming(winrt::Microsoft::UI::Xaml::TextTrimming::CharacterEllipsis);
    label.Margin(column == 0 ? xaml::Thickness{8, 4, 8, 4} : xaml::Thickness{0, 4, 8, 4});
    label.Foreground(theme_brush(
        L"TextFillColorSecondaryBrush", winrt::Windows::UI::Color{255, 110, 110, 115}));
    controls::Grid::SetColumn(label, column);
    list_columns.Children().Append(label);
  };
  append_column_label(0, labels.name_label);
  append_column_label(1, labels.group_label);
  append_column_label(2, labels.multiplier_label);
  list_body.Children().Append(list_columns);
  controls::ListView list;
  // Extended is the list's own multi-selection: Ctrl-click toggles one row,
  // Shift-click extends the range, and Ctrl+A selects the account.  The detail
  // pane keeps the one-row editor for a single selection and turns 启用, 分组
  // and − into batch edits for several rows.
  list.SelectionMode(controls::ListViewSelectionMode::Extended);
  list.IsItemClickEnabled(true);
  list.Height(300);
  list.Padding(xaml::Thickness{0, 0, 0, 0});
  list.BorderThickness(xaml::Thickness{0, 0, 0, 0});
  list.Background(theme_brush(
      L"ControlFillColorDefaultBrush", winrt::Windows::UI::Color{255, 255, 255, 255}));
  // The key list is a data list: its scrollbar is the only thing saying the
  // station has more keys below the fold, so it stays on screen instead of
  // fading out while the list is idle.
  controls::ScrollViewer::SetVerticalScrollBarVisibility(list, controls::ScrollBarVisibility::Visible);
  controls::ScrollViewer::SetHorizontalScrollBarVisibility(list, controls::ScrollBarVisibility::Disabled);
  controls::Grid::SetRow(list, 1);
  list_body.Children().Append(list);
  list_frame.Child(list_body);
  controls::Grid::SetRow(list_frame, 1);
  left.Children().Append(list_frame);
  controls::Grid::SetColumn(left, 0);
  layout.Children().Append(left);

  // The detail column reports one fact per row, so the selected key is never
  // a half-filled form: the group's rate, the station's key with its copy
  // action, and the models the key provides.  The captions share one width,
  // which fits every localized label.
  constexpr double kDetailCaptionWidth = 90;
  controls::StackPanel detail;
  detail.Spacing(6);
  auto detail_row = [&detail, &theme_brush](std::wstring_view caption) -> controls::Grid {
    controls::Grid row;
    controls::ColumnDefinition caption_column;
    caption_column.Width(xaml::GridLengthHelper::FromPixels(kDetailCaptionWidth));
    row.ColumnDefinitions().Append(caption_column);
    row.ColumnDefinitions().Append(controls::ColumnDefinition());
    controls::TextBlock caption_text;
    caption_text.FontSize(kUIFontSize);
    caption_text.Text(winrt::hstring(caption));
    caption_text.TextTrimming(winrt::Microsoft::UI::Xaml::TextTrimming::CharacterEllipsis);
    caption_text.VerticalAlignment(xaml::VerticalAlignment::Center);
    caption_text.Foreground(theme_brush(
        L"TextFillColorSecondaryBrush", winrt::Windows::UI::Color{255, 110, 110, 115}));
    controls::Grid::SetColumn(caption_text, 0);
    row.Children().Append(caption_text);
    detail.Children().Append(row);
    return row;
  };
  auto detail_value = [&theme_brush](controls::Grid const& row) -> controls::TextBlock {
    controls::TextBlock value;
    value.FontSize(kUIFontSize);
    value.TextTrimming(winrt::Microsoft::UI::Xaml::TextTrimming::CharacterEllipsis);
    value.VerticalAlignment(xaml::VerticalAlignment::Center);
    value.Foreground(theme_brush(L"TextFillColorPrimaryBrush", winrt::Windows::UI::Color{255, 30, 30, 30}));
    controls::Grid::SetColumn(value, 1);
    row.Children().Append(value);
    return value;
  };
  // 模型列表 sits in the detail column under the key's own facts: one aligned
  // line per model, sized for the longest list any key carries so switching
  // groups never resizes the window.  Longer lists scroll.
  constexpr double kModelRowHeight = 17;
  controls::TextBlock models_title;
  models_title.FontSize(kUIFontSize);
  models_title.FontWeight(winrt::Windows::UI::Text::FontWeights::SemiBold());
  models_title.Text(winrt::hstring(labels.models_label));
  controls::ScrollViewer models_scroll;
  controls::ScrollViewer::SetVerticalScrollBarVisibility(models_scroll, controls::ScrollBarVisibility::Visible);
  controls::ScrollViewer::SetHorizontalScrollBarVisibility(models_scroll, controls::ScrollBarVisibility::Disabled);
  models_scroll.BorderThickness(xaml::Thickness{0, 0, 0, 0});
  models_scroll.Background(nullptr);
  controls::StackPanel models_stack;
  models_scroll.Content(models_stack);
  auto rebuild_models = [&models_stack, &theme_brush, &labels](std::vector<std::wstring> const& models) {
    models_stack.Children().Clear();
    if (models.empty()) {
      controls::TextBlock empty;
      empty.FontSize(kUIFontSize);
      empty.Text(winrt::hstring(labels.empty_label));
      empty.Foreground(theme_brush(
          L"TextFillColorSecondaryBrush", winrt::Windows::UI::Color{255, 110, 110, 115}));
      models_stack.Children().Append(empty);
      return;
    }
    for (auto const& name : models) {
      controls::TextBlock field;
      field.FontSize(kUIFontSize);
      field.Text(winrt::hstring(name));
      field.TextWrapping(xaml::TextWrapping::Wrap);
      field.Foreground(theme_brush(L"TextFillColorPrimaryBrush", winrt::Windows::UI::Color{255, 30, 30, 30}));
      // The name wraps, so it is never cut: there is nothing a hover could add.
      models_stack.Children().Append(field);
    }
  };

  controls::CheckBox enabled_box;
  enabled_box.FontSize(kUIFontSize);
  enabled_box.Content(winrt::box_value(winrt::hstring(labels.enabled_label)));
  detail.Children().Append(enabled_box);
  controls::Grid name_row = detail_row(labels.name_label);
  controls::TextBox name_box;
  name_box.FontSize(kUIFontSize);
  controls::Grid::SetColumn(name_box, 1);
  name_row.Children().Append(name_box);
  controls::Grid group_row = detail_row(labels.group_label);
  controls::ComboBox group_picker;
  group_picker.FontSize(kUIFontSize);
  for (auto const& entry : groups) group_picker.Items().Append(winrt::box_value(winrt::hstring(entry.label)));
  controls::Grid::SetColumn(group_picker, 1);
  group_row.Children().Append(group_picker);
  controls::Grid multiplier_row = detail_row(labels.multiplier_label);
  controls::TextBlock multiplier_value = detail_value(multiplier_row);
  controls::Grid value_row = detail_row(labels.value_label);
  controls::Grid value_field;
  controls::ColumnDefinition value_column;
  controls::ColumnDefinition copy_column;
  copy_column.Width(xaml::GridLengthHelper::Auto());
  value_field.ColumnDefinitions().Append(value_column);
  value_field.ColumnDefinitions().Append(copy_column);
  controls::TextBlock value_text = detail_value(value_field);
  // 密钥值 keeps one line and shows the head, an ellipsis, and the tail of the
  // key; selecting a shortened line would hand over a broken key, so the copy
  // action stays the one way to take the whole value.
  // The value shares its row with the copy action, so it takes the leading
  // column of the inner grid instead of the row's value column.
  controls::Grid::SetColumn(value_text, 0);
  controls::Button copy_button;
  copy_button.FontSize(kUIFontSize);
  copy_button.MinWidth(22);
  copy_button.Width(22);
  copy_button.Margin(xaml::Thickness{6, 0, 0, 0});
  // The copy is an icon button beside the value, the way every icon action in
  // the app reads: its words ride its automation name instead of taking a text
  // button's width, because a button states no hover tip.
  auto copy_glyph = controls::FontIcon{};
  copy_glyph.FontFamily(winrt::Microsoft::UI::Xaml::Media::FontFamily(L"Segoe MDL2 Assets"));
  copy_glyph.FontSize(kUIFontSize);
  copy_glyph.Glyph(L"\xE8C8");
  copy_button.Content(copy_glyph);
  winrt::Microsoft::UI::Xaml::Automation::AutomationProperties::SetName(copy_button, winrt::hstring(labels.copy_label));
  controls::Grid::SetColumn(copy_button, 1);
  value_field.Children().Append(copy_button);
  controls::Grid::SetColumn(value_field, 1);
  value_row.Children().Append(value_field);
  detail.Children().Append(models_title);
  detail.Children().Append(models_scroll);
  controls::Grid::SetColumn(detail, 1);
  layout.Children().Append(detail);

  controls::Grid footer;
  controls::ColumnDefinition footer_toggle;
  controls::ColumnDefinition footer_help;
  controls::ColumnDefinition footer_status_column;
  controls::ColumnDefinition footer_actions;
  footer_actions.Width(xaml::GridLengthHelper::Auto());
  footer.ColumnDefinitions().Append(footer_toggle);
  footer.ColumnDefinitions().Append(footer_help);
  footer.ColumnDefinitions().Append(footer_status_column);
  footer.ColumnDefinitions().Append(footer_actions);
  controls::CheckBox toggle;
  toggle.FontSize(kUIFontSize);
  toggle.Content(winrt::box_value(winrt::hstring(labels.auto_grouping_label)));
  toggle.IsChecked(auto_grouping);
  toggle.VerticalAlignment(xaml::VerticalAlignment::Center);
  auto toggle_on = [&toggle]() {
    auto checked = toggle.IsChecked();
    return checked && checked.Value();
  };
  controls::Grid::SetColumn(toggle, 0);
  footer.Children().Append(toggle);
  // The switch owns the station's whole key layout, so the question mark beside
  // it states what it does before it is turned on.  It takes the info glyph the
  // rest of the app uses, and its words ride its automation name — the mark
  // opens the explanation itself, so there is no hover to spend on it.
  controls::Button toggle_help;
  toggle_help.FontSize(kUIFontSize);
  auto help_glyph = controls::FontIcon{};
  help_glyph.FontFamily(winrt::Microsoft::UI::Xaml::Media::FontFamily(L"Segoe MDL2 Assets"));
  help_glyph.FontSize(kUIFontSize);
  help_glyph.Glyph(L"\xE897");
  toggle_help.Content(help_glyph);
  toggle_help.Padding(xaml::ThicknessHelper::FromLengths(0, 0, 0, 0));
  toggle_help.Background(theme_brush(L"SubtleFillColorTransparentBrush", winrt::Windows::UI::Color{0, 0, 0, 0}));
  toggle_help.BorderThickness(xaml::ThicknessHelper::FromLengths(0, 0, 0, 0));
  toggle_help.VerticalAlignment(xaml::VerticalAlignment::Center);
  toggle_help.Width(16);
  toggle_help.Height(16);
  winrt::Microsoft::UI::Xaml::Automation::AutomationProperties::SetName(toggle_help, winrt::hstring(labels.auto_grouping_label));
  // The mark opens a hint, never a question: a flyout beside the switch reads
  // as the explanation the shared UI's help tip draws, while a dialog would ask
  // the user to answer a sentence.  Its text keeps the shared tip's own body
  // (208 pt wide, 8 pt of horizontal padding each side).
  controls::Flyout toggle_flyout;
  toggle_flyout.Placement(winrt::Microsoft::UI::Xaml::Controls::Primitives::FlyoutPlacementMode::Top);
  controls::TextBlock flyout_text;
  flyout_text.FontSize(kTipFontSize);
  flyout_text.TextWrapping(winrt::Microsoft::UI::Xaml::TextWrapping::Wrap);
  flyout_text.MaxWidth(192);
  flyout_text.Text(winrt::hstring(labels.auto_grouping_help));
  flyout_text.Foreground(theme_brush(
      L"TextFillColorSecondaryBrush", winrt::Windows::UI::Color{255, 110, 110, 115}));
  toggle_flyout.Content(flyout_text);
  toggle_help.Click([toggle_help, toggle_flyout](auto const&, auto const&) {
    toggle_flyout.ShowAt(toggle_help);
  });
  controls::Grid::SetColumn(toggle_help, 1);
  footer.Children().Append(toggle_help);
  // The window's one status line: its save result, or a failed copy.  It takes
  // the free space, so a message never moves the buttons.
  controls::TextBlock footer_status;
  footer_status.FontSize(kUIFontSize);
  footer_status.TextTrimming(winrt::Microsoft::UI::Xaml::TextTrimming::CharacterEllipsis);
  footer_status.Foreground(theme_brush(
      L"TextFillColorSecondaryBrush", winrt::Windows::UI::Color{255, 110, 110, 115}));
  footer_status.VerticalAlignment(xaml::VerticalAlignment::Center);
  controls::Grid::SetColumn(footer_status, 1);
  footer.Children().Append(footer_status);
  controls::StackPanel actions;
  actions.Orientation(controls::Orientation::Horizontal);
  actions.HorizontalAlignment(xaml::HorizontalAlignment::Right);
  actions.Spacing(8);
  controls::Button close;
  close.FontSize(kUIFontSize);
  close.Content(winrt::box_value(winrt::hstring(labels.close_label)));
  controls::Button apply;
  apply.FontSize(kUIFontSize);
  apply.Content(winrt::box_value(winrt::hstring(labels.apply_label)));
  apply.IsEnabled(false);
  actions.Children().Append(close);
  actions.Children().Append(apply);
  controls::Grid::SetColumn(actions, 2);
  footer.Children().Append(actions);
  controls::Grid::SetRow(footer, 1);
  controls::Grid::SetColumnSpan(footer, 2);
  layout.Children().Append(footer);

  root.Children().Append(layout);
  dialog.Content(root);

  auto selected_index = [&list]() -> int32_t { return list.SelectedIndex(); };
  // The list's selected rows, in row order.  Extended selection gives the
  // platform's own Ctrl-click / Shift-click / Ctrl+A, so every batch edit reads
  // the whole set instead of only the row the detail pane happens to show.
  auto selected_indexes = [&list, &rows]() -> std::vector<int32_t> {
    std::vector<int32_t> indexes;
    try {
      auto items = list.Items();
      auto selected = list.SelectedItems();
      for (uint32_t i = 0; i < selected.Size(); ++i) {
        uint32_t index = 0;
        if (items.IndexOf(selected.GetAt(i), index) && index < rows->size()) {
          indexes.push_back(static_cast<int32_t>(index));
        }
      }
    } catch (...) {
    }
    std::sort(indexes.begin(), indexes.end());
    indexes.erase(std::unique(indexes.begin(), indexes.end()), indexes.end());
    return indexes;
  };
  // Put a selection back after a rebuild.  The list has already had its items
  // replaced at that point, so the indexes are the new rows' own.
  auto select_rows = [&list, &rows](std::vector<int32_t> const& indexes) {
    try {
      auto items = list.Items();
      for (int32_t index : indexes) {
        if (index < 0 || static_cast<uint32_t>(index) >= items.Size() || static_cast<size_t>(index) >= rows->size()) continue;
        list.SelectedItems().Append(items.GetAt(static_cast<uint32_t>(index)));
      }
    } catch (...) {
    }
  };

  // Save and Close stays disabled until the draft would change the account:
  // the auto-grouping switch, a staged create, or an edit the user made.  With
  // the preview up, a rename or a retirement the switch's own layout produced is
  // not a change the user made, so it never enables the save.
  auto staged_deletes = std::make_shared<size_t>(0);
  // The rows as they stood before the switch staged the automatic layout, so
  // turning it back off restores exactly what the sheet opened on.
  auto auto_grouping_baseline = std::make_shared<std::optional<std::vector<SheetRow>>>();
  auto has_staged_changes = [&rows, &toggle_on, auto_grouping_baseline, initial_auto_grouping = auto_grouping, staged_deletes]() {
    if (toggle_on() != initial_auto_grouping) return true;
    if (*staged_deletes > 0) return true;
    for (auto const& row : *rows) {
      if (row.preview) {
        // The switch's own derived row is the layout it already states, so it
        // is not a change the user made and must not enable 保存并关闭.
        continue;
      }
      if (row.draft) {
        if (!row.name.empty()) return true;
        continue;
      }
      if (*auto_grouping_baseline && toggle_on()) {
        if (row.enabled != row.original_enabled) return true;
        continue;
      }
      if (row.name != row.original_name || row.group_id != row.original_group_id || row.enabled != row.original_enabled) return true;
    }
    return false;
  };
  auto refresh_apply = [&apply, &has_staged_changes]() { apply.IsEnabled(has_staged_changes()); };
  // Group names the account still offers, keyed by group id, so the list's
  // group column names the group while its 倍率 column carries the rate.
  auto current_group_text = [&groups](SheetRow const& row, GroupManagerLabels const& labels) -> std::wstring {
    if (row.group_id.empty()) return labels.ungrouped_label;
    for (auto const& entry : groups) {
      if (entry.id == row.group_id) return entry.name;
    }
    return row.group_label.empty() ? labels.ungrouped_label : row.group_label;
  };
  // The key's rate while it belongs to a group the store still offers.  An
  // ungrouped key has no rate to report, and the group column already names
  // it, so the cell stays empty instead of repeating 未分组.
  auto multiplier_text = [&groups](SheetRow const& row, GroupManagerLabels const&) -> std::wstring {
    if (row.group_id.empty()) return std::wstring{};
    for (auto const& entry : groups) {
      if (entry.id == row.group_id) return row.multiplier;
    }
    return std::wstring{};
  };
  // The 倍率 column reports the rate the row costs right now, on the same
  // terms whether or not 自动分组 owns the layout; 倍率 carries a rate and
  // nothing else, so a staged create or delete dims the row instead.
  auto presentation = [&multiplier_text](SheetRow const& row, GroupManagerLabels const& labels) -> std::wstring {
    return multiplier_text(row, labels);
  };
  // A row the draft will create or delete; the list shows it dimmed.
  //
  // 自动分组's own preview rows are not staged: the checked switch *is* the
  // statement that each group holds one key named after it, so a row it derived
  // is the layout the sheet is showing rather than an edit waiting to happen.
  // Dimming those was what made a checked switch read as a list of pending
  // changes.
  auto is_staged = [](SheetRow const& row) { return row.deleted || (row.draft && !row.preview); };

  // The station's presence sentinel is the only key material the descriptor
  // carries, and a draft key has no key on the station yet.
  auto can_copy = [](SheetRow const& row) { return !row.hint.empty() && !row.draft && !row.id.empty(); };
  // Plaintext keys the sheet already revealed while it is open, keyed by key
  // id.  Core's lease is read-once, so a re-selection reuses what the sheet
  // already read instead of asking for another one, and the values are dropped
  // with the window.
  auto revealed_values = std::make_shared<std::map<std::wstring, std::wstring>>();
  // A key this app already read is on screen when the sheet opens: the
  // remembered value is what the row shows until the sheet reads the current
  // one, so the value row is never empty for a known key.
  for (auto const& row : *rows) {
    if (row.draft || row.hint.empty()) continue;
    const std::wstring remembered = RememberedRelayKey(account_id, row.id);
    if (!remembered.empty()) (*revealed_values)[row.id] = remembered;
  }
  // One transient status line: every message restarts the same timer, and only
  // the newest one clears it.  The XAML objects are captured by value so a
  // reply that arrives after the sheet closes cannot touch freed stack state.
  auto status_timer = std::make_shared<xaml::DispatcherTimer>();
  status_timer->Interval(std::chrono::milliseconds(4000));
  status_timer->Tick([status_timer, footer_status](auto const&, auto const&) {
    status_timer->Stop();
    footer_status.Text(L"");
  });
  auto show_copy_status = [footer_status, status_timer](std::wstring const& message) {
    footer_status.Text(winrt::hstring(message));
    status_timer->Stop();
    if (!message.empty()) status_timer->Start();
  };
  copy_button.Click([rows, list, selected_indexes, account_id, copy_button, show_copy_status, can_copy, revealed_values,
                     failed_label = labels.failed_label](auto const&, auto const&) {
    // The value and the copy belong to one key: a batch selection has no one
    // key to put on the clipboard.
    const auto indexes = selected_indexes();
    if (indexes.size() != 1) return;
    const int32_t selected = indexes.front();
    if (selected < 0 || static_cast<size_t>(selected) >= rows->size()) return;
    auto row = std::make_shared<SheetRow>((*rows)[static_cast<size_t>(selected)]);
    if (!can_copy(*row)) return;
    // A key the sheet already revealed copies from what it holds, so the
    // read-once lease is not spent twice on the same key.
    auto revealed = revealed_values->find(row->id);
    if (revealed != revealed_values->end()) {
      try {
        using namespace winrt::Windows::ApplicationModel::DataTransfer;
        DataPackage package;
        package.SetText(winrt::hstring(revealed->second));
        Clipboard::SetContent(package);
        Clipboard::Flush();
        // A copy that worked says nothing.
      } catch (...) {
        show_copy_status(failed_label);
      }
      return;
    }
    copy_button.IsEnabled(false);
    show_copy_status(L"");
    auto target = std::make_shared<std::wstring>(account_id + L":" + row->id);
    auto dispatcher = winrt::Microsoft::UI::Dispatching::DispatcherQueue::GetForCurrentThread();
    if (!dispatcher) {
      copy_button.IsEnabled(true);
      return;
    }
    // Core owns the plaintext; read it off the UI thread through the same
    // capability the provider workspace uses, then copy it back on the UI
    // thread because WinUI's clipboard requires it.  The read retries a lease
    // that lost a revision race, exactly like the value row's own read.
    std::thread([target, row, dispatcher, copy_button, show_copy_status, can_copy, failed_label, account_id] {
      std::optional<std::wstring> value;
      for (int attempt = 0; attempt < 3 && !value; ++attempt) {
        if (auto raw = CoreIPCBridge::Shared().ReadPlainTextSecret("relay_accounts", "api_key", winrt::to_string(*target))) {
          value = Utf8ToWide(*raw);
        }
        if (value && value->empty()) value.reset();
        if (!value && attempt < 2) std::this_thread::sleep_for(std::chrono::milliseconds(250));
      }
      bool copied = false;
      if (value) {
        try {
          using namespace winrt::Windows::ApplicationModel::DataTransfer;
          DataPackage package;
          package.SetText(winrt::hstring(*value));
          Clipboard::SetContent(package);
          Clipboard::Flush();
          copied = true;
        } catch (...) {
        }
        if (copied) RememberRelayKey(account_id, row->id, *value);
        value->clear();
      }
      dispatcher.TryEnqueue([row, copy_button, show_copy_status, can_copy,
                             message = copied ? std::wstring{} : failed_label] {
        copy_button.IsEnabled(can_copy(*row));
        // A copy that worked says nothing: only a failure takes the line.
        show_copy_status(message);
      });
    }).detach();
  });

  // Show the selected key in plaintext: the value is read through Core's native
  // capability and stays in this window.  A draft key has no key on the station
  // yet, and a row with no credential states that instead of a stand-in label
  // that reads like the value.
  //
  // The sheet reads every row's key, the selected row first: Core answers a key
  // it already holds at once, and a cold account costs one station read for the
  // whole pass, so a row carries its key when it is selected instead of staying
  // empty while its own read runs.
  auto reveal_queue = std::make_shared<std::vector<std::wstring>>();
  auto reveal_in_flight = std::make_shared<std::set<std::wstring>>();
  auto reveal_pass_running = std::make_shared<bool>(false);
  auto drain_reveal_queue = std::make_shared<std::function<void()>>();
  *drain_reveal_queue = [reveal_queue, reveal_in_flight, reveal_pass_running, drain_reveal_queue,
                         account_id, rows, selected_indexes, value_text, revealed_values,
                         failed_label = labels.failed_label, show_copy_status]() {
    if (*reveal_pass_running || reveal_queue->empty()) return;
    const std::wstring key_id = reveal_queue->front();
    reveal_queue->erase(reveal_queue->begin());
    reveal_in_flight->insert(key_id);
    *reveal_pass_running = true;
    auto dispatcher = winrt::Microsoft::UI::Dispatching::DispatcherQueue::GetForCurrentThread();
    if (!dispatcher) {
      *reveal_pass_running = false;
      return;
    }
    auto target = std::make_shared<std::wstring>(account_id + L":" + key_id);
    // The key behind one relay resource, through Core's one-time plaintext
    // lease. A Core revision that moves between the lease and the read fails
    // that pair rather than the key, so a lost race is retried on a fresh lease
    // instead of leaving the row without its value.  One read runs at a time:
    // this is background work for rows the user may not look at.
    std::thread([target, key_id, dispatcher, value_text, revealed_values, reveal_queue, reveal_in_flight,
                 reveal_pass_running, drain_reveal_queue, rows, selected_indexes, account_id,
                 failed_label, show_copy_status] {
      std::optional<std::wstring> value;
      for (int attempt = 0; attempt < 3 && !value; ++attempt) {
        if (auto raw = CoreIPCBridge::Shared().ReadPlainTextSecret("relay_accounts", "api_key", winrt::to_string(*target))) {
          value = Utf8ToWide(*raw);
        }
        if (value && value->empty()) value.reset();
        if (!value && attempt < 2) std::this_thread::sleep_for(std::chrono::milliseconds(250));
      }
      auto revealed_value = value ? std::make_shared<std::wstring>(*value) : std::shared_ptr<std::wstring>();
      if (value) value->clear();
      dispatcher.TryEnqueue([key_id, revealed_value, value_text, revealed_values, reveal_queue, reveal_in_flight,
                             reveal_pass_running, drain_reveal_queue, rows, selected_indexes, account_id,
                             failed_label, show_copy_status] {
        reveal_in_flight->erase(key_id);
        *reveal_pass_running = false;
        // The value row belongs to a one-key selection: a read that lands
        // while a batch is selected must not print one key's value under it.
        const auto selection = selected_indexes();
        const bool is_selected = selection.size() == 1 &&
            static_cast<size_t>(selection.front()) < rows->size() &&
            (*rows)[static_cast<size_t>(selection.front())].id == key_id;
        if (revealed_value) {
          (*revealed_values)[key_id] = *revealed_value;
          RememberRelayKey(account_id, key_id, *revealed_value);
          // The row being looked at shows what this pass read.
          if (is_selected) value_text.Text(winrt::hstring(EllipsizeMiddle(*revealed_value)));
        } else if (is_selected) {
          show_copy_status(failed_label);
        }
        (*drain_reveal_queue)();
      });
    }).detach();
  };
  auto fill_row_keys = [rows, revealed_values, reveal_queue, reveal_in_flight, drain_reveal_queue,
                        can_copy, selected_index]() {
    const int32_t selected = selected_index();
    std::wstring selected_id;
    if (selected >= 0 && static_cast<size_t>(selected) < rows->size()) {
      selected_id = (*rows)[static_cast<size_t>(selected)].id;
    }
    std::vector<std::wstring> pending;
    for (auto const& row : *rows) {
      if (!can_copy(row)) continue;
      if (revealed_values->count(row.id) > 0) continue;
      if (reveal_in_flight->count(row.id) > 0) continue;
      if (std::find(reveal_queue->begin(), reveal_queue->end(), row.id) != reveal_queue->end()) continue;
      pending.push_back(row.id);
    }
    if (pending.empty()) return;
    if (!selected_id.empty()) {
      auto found = std::find(pending.begin(), pending.end(), selected_id);
      if (found != pending.end()) {
        const std::wstring first = *found;
        pending.erase(found);
        pending.insert(pending.begin(), first);
      }
    }
    reveal_queue->insert(reveal_queue->end(), pending.begin(), pending.end());
    (*drain_reveal_queue)();
  };
  auto reveal_value = [value_text, revealed_values, can_copy, empty_label = labels.empty_label,
                       fill_row_keys](SheetRow const& row) {
    const std::wstring key_id = row.id;
    if (!can_copy(row)) {
      // 密钥值 carries the key itself: a row whose station has no key says
      // 未提供, and a row the sheet cannot read states nothing.
      value_text.Text(winrt::hstring(row.hint.empty() ? empty_label : std::wstring{}));
      return;
    }
    auto revealed = revealed_values->find(key_id);
    if (revealed != revealed_values->end()) {
      value_text.Text(winrt::hstring(EllipsizeMiddle(revealed->second)));
      return;
    }
    // The key is read by the pass, which starts with this row: the sheet shows
    // what it can read rather than a stand-in label.
    value_text.Text(L"");
    fill_row_keys();
  };

  auto load_detail = [&]() {
    const auto indexes = selected_indexes();
    const bool has_row = !indexes.empty();
    const bool single = indexes.size() == 1;
    const int32_t selected = has_row ? indexes.front() : -1;
    const bool editable = !toggle_on() && has_row;
    // The list header keeps only the +/- it can perform: no group to place a
    // key in, or no selected key, hides the control instead of greying it out.
    const bool can_add_key = !groups.empty() && !toggle_on();
    add_button.IsEnabled(can_add_key);
    add_button.Visibility(can_add_key ? xaml::Visibility::Visible : xaml::Visibility::Collapsed);
    remove_button.IsEnabled(editable);
    remove_button.Visibility(editable ? xaml::Visibility::Visible : xaml::Visibility::Collapsed);
    enabled_box.IsEnabled(editable);
    // A name is one key's identity: several selected keys cannot share one.
    // 分组 and 启用 are the edits that do apply to a whole selection.
    name_box.IsEnabled(editable && single);
    group_picker.IsEnabled(editable && !groups.empty());
    *syncing = true;
    if (!has_row) {
      enabled_box.IsThreeState(false);
      enabled_box.IsChecked(false);
      name_box.Text(L"");
      group_picker.SelectedIndex(-1);
      multiplier_value.Text(winrt::hstring(labels.empty_label));
      // Nothing is selected, so no read may write into the value row.
      value_text.Text(winrt::hstring(labels.empty_label));
      rebuild_models({});
      copy_button.IsEnabled(false);
      show_copy_status(L"");
    } else if (!single) {
      bool all_enabled = true;
      bool all_disabled = true;
      for (int32_t index : indexes) {
        if ((*rows)[static_cast<size_t>(index)].enabled) all_disabled = false;
        else all_enabled = false;
      }
      const bool mixed = !all_enabled && !all_disabled;
      enabled_box.IsThreeState(mixed);
      if (mixed) enabled_box.IsChecked(nullptr);
      else enabled_box.IsChecked(all_enabled);
      // Several keys do not have one name, one value or one model list to show:
      // blank fields that cannot be edited state that the selection is a batch,
      // while the controls above still act on every row.
      name_box.Text(L"");
      multiplier_value.Text(winrt::hstring(labels.empty_label));
      value_text.Text(winrt::hstring(labels.empty_label));
      rebuild_models({});
      copy_button.IsEnabled(false);
      show_copy_status(L"");
      std::wstring common_group;
      bool same_group = true;
      for (size_t index = 0; index < indexes.size(); ++index) {
        auto const& group_id = (*rows)[static_cast<size_t>(indexes[index])].group_id;
        if (index == 0) common_group = group_id;
        else if (group_id != common_group) same_group = false;
      }
      group_picker.SelectedIndex(same_group ? group_index_for(common_group) : -1);
    } else {
      auto const& row = (*rows)[static_cast<size_t>(selected)];
      enabled_box.IsThreeState(false);
      enabled_box.IsChecked(row.enabled);
      name_box.Text(winrt::hstring(row.name));
      group_picker.SelectedIndex(group_index_for(row.group_id));
      multiplier_value.Text(winrt::hstring(row.multiplier.empty() ? labels.empty_label : row.multiplier));
      // Core reports only whether a credential exists; the value row shows the
      // real key, which the sheet reads through Core's native capability.
      reveal_value(row);
      // 模型列表 belongs to the group its answer was read for: a key the draft
      // moved to another group has no list for that group yet.
      rebuild_models(row.group_id == row.original_group_id ? row.models : std::vector<std::wstring>{});
      copy_button.IsEnabled(can_copy(row));
    }
    *syncing = false;
  };

  auto rebuild = [&]() {
    const auto selection = selected_indexes();
    *syncing = true;
    list.Items().Clear();
    for (size_t index = 0; index < rows->size(); ++index) {
      auto const& row = (*rows)[index];
      controls::Grid grid;
      grid.MinHeight(22);
      grid.Background(index % 2 == 1
          ? theme_brush(L"SubtleFillColorTransparentBrush", winrt::Windows::UI::Color{20, 128, 128, 128})
          : theme_brush(L"ControlFillColorDefaultBrush", winrt::Windows::UI::Color{255, 255, 255, 255}));
      controls::ColumnDefinition row_name;
      controls::ColumnDefinition row_group;
      controls::ColumnDefinition row_detail;
      row_group.Width(xaml::GridLengthHelper::FromPixels(kGroupColumnWidth));
      row_detail.Width(xaml::GridLengthHelper::FromPixels(kMultiplierColumnWidth));
      grid.ColumnDefinitions().Append(row_name);
      grid.ColumnDefinitions().Append(row_group);
      grid.ColumnDefinitions().Append(row_detail);
      controls::TextBlock name;
      name.FontSize(kUIFontSize);
      name.Margin(xaml::Thickness{8, 0, 8, 0});
      name.VerticalAlignment(xaml::VerticalAlignment::Center);
      name.Text(winrt::hstring(row.name));
      name.TextTrimming(winrt::Microsoft::UI::Xaml::TextTrimming::CharacterEllipsis);
      // The list reports the store as it stands: a column keeps its own value,
      // and a row the draft will create or delete is dimmed instead of carrying
      // status text in 倍率.
      name.Foreground(is_staged(row)
          ? theme_brush(L"TextFillColorSecondaryBrush", winrt::Windows::UI::Color{255, 110, 110, 115})
          : theme_brush(L"TextFillColorPrimaryBrush", winrt::Windows::UI::Color{255, 30, 30, 30}));
      controls::Grid::SetColumn(name, 0);
      grid.Children().Append(name);
      controls::TextBlock group;
      group.FontSize(kUIFontSize);
      group.Margin(xaml::Thickness{0, 0, 8, 0});
      group.VerticalAlignment(xaml::VerticalAlignment::Center);
      group.Text(winrt::hstring(current_group_text(row, labels)));
      group.TextTrimming(winrt::Microsoft::UI::Xaml::TextTrimming::CharacterEllipsis);
      group.Foreground(is_staged(row)
          ? theme_brush(L"TextFillColorSecondaryBrush", winrt::Windows::UI::Color{255, 110, 110, 115})
          : theme_brush(L"TextFillColorPrimaryBrush", winrt::Windows::UI::Color{255, 30, 30, 30}));
      controls::Grid::SetColumn(group, 1);
      grid.Children().Append(group);
      controls::TextBlock detail_text;
      detail_text.FontSize(kUIFontSize);
      detail_text.Margin(xaml::Thickness{0, 0, 8, 0});
      detail_text.VerticalAlignment(xaml::VerticalAlignment::Center);
      auto const detail_presentation = presentation(row, labels);
      detail_text.FontSize(kUIFontSize);
      detail_text.Margin(xaml::Thickness{0, 0, 8, 0});
      detail_text.VerticalAlignment(xaml::VerticalAlignment::Center);
      detail_text.Text(winrt::hstring(detail_presentation));
      detail_text.Foreground(is_staged(row)
          ? theme_brush(L"TextFillColorSecondaryBrush", winrt::Windows::UI::Color{255, 110, 110, 115})
          : theme_brush(L"TextFillColorPrimaryBrush", winrt::Windows::UI::Color{255, 30, 30, 30}));
      controls::Grid::SetColumn(detail_text, 2);
      grid.Children().Append(detail_text);
      list.Items().Append(grid);
    }
    list.SelectedIndex(-1);
    select_rows(selection);
    *syncing = false;
    load_detail();
    refresh_apply();
  };

  auto commit_name = [&]() {
    const auto indexes = selected_indexes();
    if (indexes.size() != 1) return;
    const int32_t selected = indexes.front();
    if (selected < 0 || static_cast<size_t>(selected) >= rows->size()) return;
    std::wstring value(name_box.Text());
    const auto first = value.find_first_not_of(L" \t");
    const auto last = value.find_last_not_of(L" \t");
    value = first == std::wstring::npos ? std::wstring{} : value.substr(first, last - first + 1);
    if (value.empty()) {
      *syncing = true;
      name_box.Text(winrt::hstring((*rows)[static_cast<size_t>(selected)].name));
      *syncing = false;
      return;
    }
    if (value == (*rows)[static_cast<size_t>(selected)].name) return;
    (*rows)[static_cast<size_t>(selected)].name = value;
    rebuild();
  };

  list.SelectionChanged([&](auto const&, auto const&) {
    if (*syncing) return;
    load_detail();
  });
  add_button.Click([&](auto const&, auto const&) {
    if (groups.empty()) return;
    std::wstring base = labels.new_key_name.empty() ? std::wstring(L"New key") : labels.new_key_name;
    std::wstring name = base;
    int suffix = 2;
    auto taken = [&rows](std::wstring const& candidate) {
      for (auto const& row : *rows) {
        if (row.name == candidate) return true;
      }
      return false;
    };
    while (taken(name)) {
      name = base + L" " + std::to_wstring(suffix);
      ++suffix;
    }
    SheetRow row;
    row.id = L"draft";
    row.name = name;
    row.group_id = groups.front().id;
    row.group_label = groups.front().name;
    row.multiplier = groups.front().rate;
    row.original_group_id = row.group_id;
    row.draft = true;
    row.preview = false;
    rows->push_back(std::move(row));
    rebuild();
    list.SelectedIndex(static_cast<int32_t>(rows->size()) - 1);
    name_box.Focus(winrt::Microsoft::UI::Xaml::FocusState::Programmatic);
  });
  remove_button.Click([&](auto const&, auto const&) {
    const auto indexes = selected_indexes();
    if (indexes.empty()) return;
    const std::set<std::wstring> selected_ids = [&]() {
      std::set<std::wstring> ids;
      for (int32_t index : indexes) ids.insert((*rows)[static_cast<size_t>(index)].id);
      return ids;
    }();
    // A draft − made leaves the list; a key the station owns is staged for
    // deletion (or restored), and doing that for every selected key is what
    // makes a multi-row selection useful.
    rows->erase(std::remove_if(rows->begin(), rows->end(), [&](SheetRow const& row) {
      return row.draft && selected_ids.count(row.id) > 0;
    }), rows->end());
    std::vector<SheetRow*> owned_rows;
    for (auto& row : *rows) {
      if (!row.draft && selected_ids.count(row.id) > 0) owned_rows.push_back(&row);
    }
    const bool restore = !owned_rows.empty() &&
        std::all_of(owned_rows.begin(), owned_rows.end(), [](SheetRow const* row) { return row->deleted; });
    for (auto* row : owned_rows) row->deleted = !restore;
    *staged_deletes = 0;
    for (auto const& row : *rows) {
      if (!row.draft && row.deleted) ++*staged_deletes;
    }
    std::vector<int32_t> selection;
    for (size_t index = 0; index < rows->size(); ++index) {
      if (selected_ids.count((*rows)[index].id) > 0) selection.push_back(static_cast<int32_t>(index));
    }
    if (selection.empty()) {
      int32_t fallback = indexes.front();
      if (fallback >= static_cast<int32_t>(rows->size())) fallback = static_cast<int32_t>(rows->size()) - 1;
      if (fallback >= 0) selection.push_back(fallback);
    }
    rebuild();
    *syncing = true;
    list.SelectedIndex(-1);
    select_rows(selection);
    *syncing = false;
    load_detail();
    refresh_apply();
  });
  enabled_box.Click([&](auto const& sender, auto const&) {
    if (*syncing) return;
    const auto indexes = selected_indexes();
    if (indexes.empty()) return;
    auto checked = sender.as<controls::CheckBox>().IsChecked();
    const bool enabled = checked && checked.Value();
    for (int32_t index : indexes) (*rows)[static_cast<size_t>(index)].enabled = enabled;
    rebuild();
  });
  group_picker.SelectionChanged([&](auto const&, auto const&) {
    if (*syncing) return;
    const auto indexes = selected_indexes();
    const auto group_index = group_picker.SelectedIndex();
    if (indexes.empty()) return;
    if (group_index < 0 || static_cast<size_t>(group_index) >= groups.size()) return;
    for (int32_t index : indexes) {
      auto& row = (*rows)[static_cast<size_t>(index)];
      row.group_id = groups[static_cast<size_t>(group_index)].id;
      row.group_label = groups[static_cast<size_t>(group_index)].name;
      // Re-grouping changes what the key costs, so 倍率 follows the choice.
      row.multiplier = groups[static_cast<size_t>(group_index)].rate;
    }
    rebuild();
  });
  name_box.LostFocus([&](auto const&, auto const&) {
    if (*syncing) return;
    commit_name();
  });
  name_box.KeyDown([&](auto const&, winrt::Microsoft::UI::Xaml::Input::KeyRoutedEventArgs const& args) {
    if (args.Key() != winrt::Windows::System::VirtualKey::Enter) return;
    commit_name();
  });
  // Stage the automatic layout in the sheet itself: one key per group, named
  // exactly after its group.  The names the user reads *are* the feature, so a
  // checked switch that still listed the old key names looked like it had done
  // nothing at all.  The rule is Core's own alignment, applied to the rows on
  // screen; a draft is the user's own edit and a row the user already staged for
  // deletion stays deleted, and neither of those groups is given a replacement
  // here (Core waits for Apply rather than creating a second key beside one it
  // is retiring).
  //
  // Every group the account offers is listed, because that is what the switch
  // means.  A row the layout cannot keep — its group is gone from the station —
  // is dropped from the list instead of sitting there as a struck-through line
  // the user cannot act on, and a group that owns no key yet gets the draft row
  // that carries it.  Nothing is ever handed to Core as a *deletion* on the
  // strength of the preview: the switch is saved, and Core's own alignment is
  // what retires the extra keys.
  auto stage_auto_grouping = [&rows, &groups, staged_deletes, auto_grouping_baseline](bool enabled) {
    if (!enabled) {
      if (*auto_grouping_baseline) {
        *rows = **auto_grouping_baseline;
        auto_grouping_baseline->reset();
      }
    } else {
      // The picker also offers 未分组 while the switch is off, because manual
      // assignment needs it — but it is the *absence* of a group, not one the
      // station offers, so it is never part of the layout.  Reading it as a
      // group made a switch checked inside the sheet invent a 未分组 key with no
      // rate, no value, and no models: a line for a group that does not exist,
      // in a list that states one key per group the station offers.
      std::vector<GroupManagerGroup> layout_groups;
      for (auto const& group : groups) {
        if (group.id.empty()) continue;
        layout_groups.push_back(group);
      }
      // An empty layout has nothing to state: an account with no current group
      // list would look entirely ungrouped, and the list would empty itself
      // under a checked switch.  Core's own alignment waits for a refresh that
      // reports groups instead, so the keys stay exactly as they were.
      if (!layout_groups.empty()) {
        // Staging is a *derivation*, not an accumulation: it is applied to the
        // account's own rows every time, so applying it twice cannot pile up a
        // second set of preview rows.  The baseline is what the sheet opened
        // on, and it is kept until the switch goes off.
        if (!*auto_grouping_baseline) *auto_grouping_baseline = *rows;
        std::set<std::wstring> kept_groups;
        std::set<std::wstring> present_groups;
        for (auto const& row : *rows) {
          if (!row.draft && !row.preview && !row.group_id.empty()) present_groups.insert(row.group_id);
        }
        std::vector<SheetRow> staged;
        staged.reserve(rows->size() + layout_groups.size());
        for (auto const& row : *rows) {
          // A preview row is this derivation's own output, never part of the
          // account: re-deriving from a staged list therefore reproduces the
          // same layout instead of piling a second copy of it on top.
          if (row.preview) continue;
          if (row.draft || row.deleted) {
            staged.push_back(row);
            continue;
          }
          // 未分组 is the manual-assignment sentinel: it is the absence of a
          // group, so a key naming none has no place in a layout that states
          // one key per group.  Core's own alignment retires it, and the row it
          // used to leave behind read as a group.
          if (row.group_id.empty()) continue;
          auto group = std::find_if(layout_groups.begin(), layout_groups.end(), [&row](GroupManagerGroup const& entry) {
            return entry.id == row.group_id;
          });
          if (group == layout_groups.end() || kept_groups.count(row.group_id) > 0) {
            // No group to name it after, or a later key in a group that already
            // owns one: the row is what the layout replaces, so it is not
            // listed.
            continue;
          }
          kept_groups.insert(row.group_id);
          SheetRow candidate = row;
          candidate.name = group->name.empty() ? group->label : group->name;
          candidate.enabled = true;
          staged.push_back(candidate);
        }
        // A group no key names gets one, so every group ends with exactly one
        // key of its own name.
        for (auto const& group : layout_groups) {
          if (kept_groups.count(group.id) > 0 || present_groups.count(group.id) > 0) continue;
          SheetRow candidate;
          candidate.id = L"draft-" + group.id;
          candidate.name = group.name.empty() ? group.label : group.name;
          candidate.group_id = group.id;
          candidate.group_label = candidate.name;
          candidate.multiplier = group.rate;
          candidate.original_name = candidate.name;
          candidate.original_group_id = group.id;
          candidate.draft = true;
          candidate.preview = true;
          staged.push_back(candidate);
        }
        *rows = std::move(staged);
      }
    }
    *staged_deletes = 0;
    for (auto const& row : *rows) {
      if (!row.draft && row.deleted) ++*staged_deletes;
    }
  };
  toggle.Click([&](auto const&, auto const&) {
    stage_auto_grouping(toggle_on());
    rebuild();
    load_detail();
    refresh_apply();
  });
  close.Click([&](auto const&, auto const&) {
    // Close drops the staged draft, so a sheet that would lose edits asks first.
    if (has_staged_changes() && !Confirm(labels.discard_title, labels.discard_body, labels.discard_confirm, {}, /*destructive=*/true)) return;
    *applied = false;
    dialog.Close();
  });
  apply.Click([&](auto const&, auto const&) {
    if (!has_staged_changes()) return;
    commit_name();
    *applied = true;
    dialog.Close();
  });

  std::optional<GroupManagerResult> outcome;
  bool finished = false;
  dialog.Closed([&](auto const&, auto const&) {
    finished = true;
    if (!*applied || !has_staged_changes()) return;
    GroupManagerResult result;
    auto checked = toggle.IsChecked();
    result.auto_grouping = checked && checked.Value();
    // While the preview is up the list on screen is the layout that switch
    // owns, not the account: the only thing it can be reporting that the
    // account does not already have is the key each group without one needs,
    // and Core's own alignment is what renames and retires the rest once the
    // switch is saved.  So the drafts are the whole of what the preview
    // creates, and a rename or a retirement the preview produced never travels
    // as a write the user did not make.
    const bool previewing = *auto_grouping_baseline && result.auto_grouping;
    for (auto const& row : *rows) {
      if (row.draft) {
        if (!row.name.empty()) result.creates.emplace_back(row.name, row.group_id);
        continue;
      }
      if (row.deleted) {
        if (!previewing) result.deletes.push_back(row.id);
        continue;
      }
      if (previewing) {
        if (row.enabled != row.original_enabled) {
          result.updates.push_back(GroupManagerUpdate{row.id, row.name, row.group_id, row.enabled});
        }
        continue;
      }
      if (row.name != row.original_name || row.group_id != row.original_group_id || row.enabled != row.original_enabled) {
        result.updates.push_back(GroupManagerUpdate{row.id, row.name, row.group_id, row.enabled});
      }
    }
    outcome = std::move(result);
  });

  // A sheet that opens on a checked 自动分组 states the layout that switch means,
  // exactly as clicking it would: the list has to be one key per group the moment
  // it is on screen, or a checked switch would be showing the account's raw key
  // list — ungrouped rows and keys in groups the station no longer offers — under
  // a switch that says otherwise.
  if (toggle_on()) stage_auto_grouping(true);
  rebuild();
  // The selection drives the detail column, so the sheet opens on the first
  // key instead of a blank form.
  if (!rows->empty()) list.SelectedIndex(0);
  load_detail();
  refresh_apply();
  // The list is sized for the longest model list any key carries (bounded to
  // what the sheet shows at once), so switching groups scrolls instead of
  // resizing the window under the pointer.
  size_t longest_models = 0;
  for (auto const& row : *rows) longest_models = std::max(longest_models, row.models.size());
  const double models_height = static_cast<double>(std::max<size_t>(3, std::min<size_t>(12, longest_models))) * kModelRowHeight;
  models_scroll.Height(models_height);
  const double detail_height = 256.0 + models_height;
  const double window_height = 560 + std::max(0.0, detail_height - 300.0);
  if (!RunOwnedModalWindow(
          dialog,
          window_handle_,
          {590, static_cast<int32_t>(std::lround(window_height))},
          finished))
    return std::nullopt;
  return outcome;
}

bool WinUI3NativeLeaf::SetLaunchAtLogin(bool enabled) {
  std::wstring executable = ModulePath();
  if (executable.empty()) return false;
  HKEY key = nullptr;
  if (RegCreateKeyExW(HKEY_CURRENT_USER, L"Software\\Microsoft\\Windows\\CurrentVersion\\Run", 0, nullptr, 0,
      KEY_QUERY_VALUE | KEY_SET_VALUE, nullptr, &key, nullptr) != ERROR_SUCCESS) return false;
  DWORD type = 0;
  DWORD size = 0;
  LONG existing = RegQueryValueExW(key, L"YoungRouter", nullptr, &type, nullptr, &size);
  LONG result = ERROR_SUCCESS;
  if (enabled) {
    std::wstring command = L"\"" + executable + L"\"";
    result = RegSetValueExW(key, L"YoungRouter", 0, REG_SZ,
        reinterpret_cast<BYTE const*>(command.c_str()), static_cast<DWORD>((command.size() + 1) * sizeof(wchar_t)));
  } else if (existing == ERROR_SUCCESS) {
    result = RegDeleteValueW(key, L"YoungRouter");
  } else if (existing != ERROR_FILE_NOT_FOUND) {
    result = existing;
  }
  RegCloseKey(key);
  return result == ERROR_SUCCESS;
}

void WinUI3NativeLeaf::ShowVersion() const {
  // The version acknowledgement is the app's own decision window with one
  // answer, exactly as macOS draws it: a MessageBox would be a second dialog
  // family for the same acknowledgement.
  DecisionAnswer ok;
  ok.id = L"ok";
  ok.label = Localized("ok", L"OK");
  ok.primary = true;
  ok.cancel = true;
  ShowDecisionWindow(Localized("appTitle", L"Young Router"), VersionText(), {ok});
}

WinUI3NativeLeaf::VersionInfoResult WinUI3NativeLeaf::VersionInfo() const {
  VersionInfoResult result;
  try {
    auto version = winrt::Windows::ApplicationModel::Package::Current().Id().Version();
    wchar_t packaged[64]{};
    swprintf_s(packaged, L"%u.%u.%u", version.Major, version.Minor, version.Build);
    result.app = packaged;
  } catch (...) {
    DWORD size = GetFileVersionInfoSizeW(ModulePath().c_str(), nullptr);
    if (size > 0) {
      std::vector<BYTE> data(size);
      VS_FIXEDFILEINFO* info = nullptr;
      UINT info_size = 0;
      if (GetFileVersionInfoW(ModulePath().c_str(), 0, size, data.data()) &&
          VerQueryValueW(data.data(), L"\\", reinterpret_cast<void**>(&info), &info_size) && info != nullptr) {
        wchar_t buffer[64]{};
        swprintf_s(buffer, L"%u.%u.%u",
            HIWORD(info->dwFileVersionMS), LOWORD(info->dwFileVersionMS), HIWORD(info->dwFileVersionLS));
        result.app = buffer;
      }
    }
  }
  try {
    // The About pane shows the LiteLLM runtime version recorded beside the
    // bundled Core runtime.
    std::filesystem::path path(ModulePath());
    path = path.parent_path() / L"Core" / L"runtime" / L"LITELLM_VERSION";
    std::wifstream stream(path);
    std::wstring line;
    if (stream && std::getline(stream, line)) {
      while (!line.empty() && (line.back() == L'\r' || line.back() == L' ')) line.pop_back();
      result.litellm = line;
    }
  } catch (...) {
  }
  return result;
}

void WinUI3NativeLeaf::OpenExternalURL(std::wstring_view url) {
  if (url.empty() || url.size() > 8192) return;
  try {
    winrt::Windows::Foundation::Uri parsed{std::wstring(url)};
    auto scheme = std::wstring(parsed.SchemeName());
    std::transform(scheme.begin(), scheme.end(), scheme.begin(), ::towlower);
    if (scheme != L"http" && scheme != L"https") return;
  } catch (...) {
    return;
  }
  std::wstring command(url);
  ShellExecuteW(nullptr, L"open", command.c_str(), nullptr, nullptr, SW_SHOWNORMAL);
}

void WinUI3NativeLeaf::RevealFile(std::wstring_view path) {
  if (path.empty() || path.size() > 4096) return;
  std::wstring target(path);
  if (target.find_first_of(L"\r\n") != std::wstring::npos) return;
  // Only an absolute drive-letter or UNC path is revealable; the settings pane
  // never hands over a relative path, and a relative one would resolve against
  // the app's working directory.
  const bool absolute =
      (target.size() >= 3 && target[1] == L':' && (target[2] == L'\\' || target[2] == L'/')) ||
      (target.size() >= 2 && target[0] == L'\\' && target[1] == L'\\');
  if (!absolute) return;
  try {
    std::error_code error;
    const bool exists = std::filesystem::exists(std::filesystem::path(target), error) && !error;
    std::wstring arguments;
    if (exists) {
      arguments = L"/select,\"" + target + L"\"";
    } else {
      // The pane lists files the user may not have created yet; open the
      // nearest existing parent directory instead of doing nothing.
      std::filesystem::path directory = std::filesystem::path(target).parent_path();
      while (!directory.empty()) {
        error.clear();
        if (std::filesystem::exists(directory, error) && !error) break;
        if (error) return;
        const std::filesystem::path parent = directory.parent_path();
        if (parent == directory) return;
        directory = parent;
      }
      if (directory.empty()) return;
      arguments = L"\"" + directory.wstring() + L"\"";
    }
    ShellExecuteW(nullptr, L"open", L"explorer.exe", arguments.c_str(), nullptr, SW_SHOWNORMAL);
  } catch (...) {
  }
}

void WinUI3NativeLeaf::Quit() {
  if (quit_in_progress_ || quitting_) return;
  quit_in_progress_ = true;
  auto window = window_handle_;
  if (window == nullptr) return;
  // Answer the click first. Stopping Core can wait on a process that is
  // already gone; the window must still close when the user asks it to.
  PostMessageW(window, kQuitMessage, 0, 0);
  std::thread([] {
    try {
      CoreIPCBridge::Shared().Stop();
    } catch (...) {
    }
  }).detach();
}

void WinUI3NativeLeaf::EnsureTray() {
  if (tray_visible_ || window_handle_ == nullptr) return;
  tray_.cbSize = sizeof(NOTIFYICONDATAW);
  tray_.hWnd = window_handle_;
  tray_.uID = 1;
  tray_.uFlags = NIF_ICON | NIF_TIP | NIF_MESSAGE;
  tray_.uCallbackMessage = kTrayMessage;
  tray_.hIcon = static_cast<HICON>(LoadImageW(
      GetModuleHandleW(nullptr),
      MAKEINTRESOURCEW(kWindowIconResource),
      IMAGE_ICON,
      GetSystemMetrics(SM_CXSMICON),
      GetSystemMetrics(SM_CYSMICON),
      LR_SHARED));
  if (tray_.hIcon == nullptr) tray_.hIcon = LoadIconW(nullptr, IDI_APPLICATION);
  wcsncpy_s(tray_.szTip, status_title_.empty() ? L"Young Router" : status_title_.c_str(), _TRUNCATE);
  tray_visible_ = Shell_NotifyIconW(NIM_ADD, &tray_) == TRUE;
}

void WinUI3NativeLeaf::DispatchDefaultTrayAction() {
  // A left click opens the same pane on both hosts: 供应商与模型.  Taking the
  // first `open-` action in list order opened 常规 instead, because the shared
  // UI lists the General pane first.
  auto route = std::find_if(actions_.begin(), actions_.end(), [](auto const& action) {
    return action.enabled && action.id == L"open-providers-models";
  });
  if (route == actions_.end()) {
    route = std::find_if(actions_.begin(), actions_.end(), [](auto const& action) {
      return action.enabled && action.id.rfind(L"open-", 0) == 0;
    });
  }
  if (route == actions_.end()) return;
  DispatchTrayAction(static_cast<size_t>(route - actions_.begin()));
}

void WinUI3NativeLeaf::DispatchTrayAction(size_t index) {
  if (index >= actions_.size()) return;
  auto const& item = actions_[index];
  if (!item.enabled) return;
  if (item.id == L"toggle-autostart") {
    DispatchAction(WideToUtf8(item.id));
    return;
  }
  if (item.id == L"show-version") {
    ShowVersion();
    return;
  }
  if (item.id == L"quit") {
    Quit();
    return;
  }
  DispatchAction(WideToUtf8(item.id));
}

void WinUI3NativeLeaf::ShowTrayMenu() {
  if (window_handle_ == nullptr || actions_.empty()) return;
  HMENU menu = CreatePopupMenu();
  if (!menu) return;
  if (!status_title_.empty()) {
    AppendMenuW(menu, MF_STRING | MF_GRAYED, 0, status_title_.c_str());
    AppendMenuW(menu, MF_SEPARATOR, 0, nullptr);
  }
  bool needs_separator = false;
  auto add_separator = [&menu, &needs_separator]() {
    if (needs_separator) AppendMenuW(menu, MF_SEPARATOR, 0, nullptr);
    needs_separator = false;
  };
  // The tray carries the app's own actions and nothing else: the language
  // preference lives in General, and a second copy of the same three choices
  // here was a second place to change one setting.
  for (size_t index = 0; index < actions_.size(); ++index) {
    auto const& action = actions_[index];
    UINT flags = MF_STRING | (action.enabled ? MF_ENABLED : MF_GRAYED);
    if (action.checked) flags |= MF_CHECKED;
    if (action.id == L"open-general-settings" || action.id == L"open-providers-models" ||
        action.id == L"webdav-status" || action.id == L"open-data-management" ||
        action.id == L"open-logs" || action.id == L"show-version") {
      add_separator();
    }
    AppendMenuW(menu, flags,
        kTrayMenuFirstCommand + static_cast<UINT>(index), action.title.c_str());
    if (action.id == L"toggle-autostart" ||
        action.id == L"open-data-management" || action.id == L"open-logs") {
      needs_separator = true;
    }
  }
  POINT tray_point{};
  GetCursorPos(&tray_point);
  SetForegroundWindow(window_handle_);
  TrackPopupMenu(menu, TPM_RIGHTBUTTON | TPM_BOTTOMALIGN, tray_point.x, tray_point.y, 0, window_handle_, nullptr);
  DestroyMenu(menu);
}

void WinUI3NativeLeaf::InstallWindowHook() {
  if (window_handle_ == nullptr || previous_window_proc_ != nullptr) return;
  SetPropW(window_handle_, L"YoungRouter.NativeLeaf", reinterpret_cast<HANDLE>(this));
  previous_window_proc_ = reinterpret_cast<WNDPROC>(SetWindowLongPtrW(window_handle_, GWLP_WNDPROC, reinterpret_cast<LONG_PTR>(TrayWindowProc)));
  if (previous_window_proc_ != nullptr) SetPropW(window_handle_, L"YoungRouter.PreviousWindowProc", reinterpret_cast<HANDLE>(previous_window_proc_));
}

std::wstring WinUI3NativeLeaf::VersionText() const {
  try {
    auto version = winrt::Windows::ApplicationModel::Package::Current().Id().Version();
    wchar_t packaged[256]{};
    swprintf_s(packaged, L"%s %u.%u.%u.%u", Localized("version", L"Version").c_str(),
        version.Major, version.Minor, version.Build, version.Revision);
    return packaged;
  } catch (...) {
  }
  wchar_t buffer[256]{};
  DWORD size = GetFileVersionInfoSizeW(ModulePath().c_str(), nullptr);
  if (size > 0) {
    std::vector<BYTE> data(size);
    VS_FIXEDFILEINFO* info = nullptr;
    UINT info_size = 0;
    if (GetFileVersionInfoW(ModulePath().c_str(), 0, size, data.data()) &&
        VerQueryValueW(data.data(), L"\\", reinterpret_cast<void**>(&info), &info_size) && info != nullptr) {
      swprintf_s(buffer, L"%s %u.%u.%u.%u", Localized("version", L"Version").c_str(),
          HIWORD(info->dwFileVersionMS), LOWORD(info->dwFileVersionMS),
          HIWORD(info->dwFileVersionLS), LOWORD(info->dwFileVersionLS));
      return buffer;
    }
  }
  return Localized("appTitle", L"Young Router");
}

std::wstring WinUI3NativeLeaf::Localized(std::string const& key, std::wstring_view fallback) const {
  auto found = strings_.find(key);
  return found == strings_.end() || found->second.empty() ? std::wstring(fallback) : found->second;
}

std::wstring WinUI3NativeLeaf::RouteTitleFor(std::wstring_view route) const {
  return RouteTitle(route);
}

std::wstring WinUI3NativeLeaf::LocalizedFor(std::string const& key, std::wstring_view fallback) const {
  return Localized(key, fallback);
}

std::wstring WinUI3NativeLeaf::RouteTitle(std::wstring_view route) const {
  // A child window has no sidebar to name it, so its own route is its title.
  if (route == L"provider-wizard") return Localized("routeProviderWizard", L"Add Provider");
  if (route == L"file-editor") return Localized("routeFileEditor", L"Edit File");
  if (route == L"webdav-settings") return Localized("routeWebDavSettings", L"WebDAV Sync Settings");
  if (route == L"codex-api-settings" || route == L"claude-api-settings")
    return Localized("routeDirectApiSettings", L"Edit API");
  if (route == L"route-note") return Localized("routeRouteNote", L"Route Note");
  // Settings panes share one window, so its title is the app name while the
  // sidebar selection names the active pane (System Settings style).
  return Localized("appTitle", L"Young Router");
}

void WinUI3NativeLeaf::RemoveTray() {
  if (!tray_visible_) return;
  Shell_NotifyIconW(NIM_DELETE, &tray_);
  tray_visible_ = false;
}

}
