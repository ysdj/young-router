#include "pch.h"
#include "CoreIPCBridge.h"

#include <Windows.h>
#include <winhttp.h>
#include <algorithm>
#include <cctype>
#include <chrono>
#include <cmath>
#include <cwctype>
#include <filesystem>
#include <fstream>
#include <memory>
#include <sstream>
#include <stdexcept>
#include <vector>
#include <winrt/Windows.Data.Json.h>

namespace YoungRouter {
namespace {

// Mirrors the Core's ``MAX_MESSAGE_BYTES`` (``src/young_router/core/protocol.py``).
// One raw-editor read answers with the document plus its baseline, so the
// frame budget covers two of the Core's own editor documents; the managed
// Codex catalog alone is past 2 MB.
constexpr size_t kMaxIpcMessageBytes = 16 * 1024 * 1024;

std::wstring Utf8ToWide(std::string const& value) {
  if (value.empty()) return {};
  int size = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, value.data(), static_cast<int>(value.size()), nullptr, 0);
  if (size <= 0) throw std::runtime_error("invalid text");
  std::wstring result(static_cast<size_t>(size), L'\0');
  MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, value.data(), static_cast<int>(value.size()), result.data(), size);
  return result;
}

std::string WideToUtf8(std::wstring const& value) {
  if (value.empty()) return {};
  int size = WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, value.data(), static_cast<int>(value.size()), nullptr, 0, nullptr, nullptr);
  if (size <= 0) throw std::runtime_error("invalid text");
  std::string result(static_cast<size_t>(size), '\0');
  WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, value.data(), static_cast<int>(value.size()), result.data(), size, nullptr, nullptr);
  return result;
}

std::wstring Quote(std::wstring const& value) {
  std::wstring escaped = value;
  size_t offset = 0;
  while ((offset = escaped.find(L'"', offset)) != std::wstring::npos) {
    escaped.insert(offset, 1, L'\\');
    offset += 2;
  }
  return L"\"" + escaped + L"\"";
}

std::wstring Environment(std::wstring const& name) {
  DWORD size = GetEnvironmentVariableW(name.c_str(), nullptr, 0);
  if (size == 0) return {};
  std::wstring value(size, L'\0');
  GetEnvironmentVariableW(name.c_str(), value.data(), size);
  value.resize(wcslen(value.c_str()));
  return value;
}

std::wstring PrivateRuntimeDirectory() {
  wchar_t root[MAX_PATH]{};
  if (GetTempPathW(MAX_PATH, root) == 0) throw std::runtime_error("core unavailable");
  wchar_t temporary[MAX_PATH]{};
  if (GetTempFileNameW(root, L"llm", 0, temporary) == 0) throw std::runtime_error("core unavailable");
  DeleteFileW(temporary);
  if (!CreateDirectoryW(temporary, nullptr)) throw std::runtime_error("core unavailable");
  return temporary;
}

// Core keeps its private revision/service metadata in this file. Without it a
// host-driven replacement (a failed session renewal, or a crash recovery)
// restarts Core's shared revision at zero while every open window still holds
// the older, larger revision, so those windows drop every later snapshot and
// report conflicts the user never caused.
std::wstring CoreMetadataPath() {
  std::wstring root = Environment(L"YOUNG_ROUTER_HOME");
  if (root.empty()) root = Environment(L"LITELLM_RUNTIME_ROOT");
  if (root.empty()) {
    std::wstring home = Environment(L"USERPROFILE");
    if (home.empty()) {
      home = Environment(L"HOMEDRIVE") + Environment(L"HOMEPATH");
    }
    if (home.empty()) return {};
    root = home + L"\\.young-router";
  }
  return root + L"\\.litellm-runtime\\core-state.json";
}

std::string ReadSmallFile(std::wstring const& path) {
  std::ifstream stream(path, std::ios::binary);
  if (!stream) return {};
  std::ostringstream output;
  output << stream.rdbuf();
  std::string value = output.str();
  return value.size() <= 65536 ? value : std::string{};
}

void RemoveRuntimeDirectory(std::wstring const& directory) {
  if (directory.empty()) return;
  DeleteFileW((directory + L"\\endpoint.json").c_str());
  RemoveDirectoryW(directory.c_str());
}

void StopCoreProcess(HANDLE process, std::wstring const& directory) {
  if (process) {
    DWORD const grace_result = WaitForSingleObject(process, 8000);
    if (grace_result != WAIT_OBJECT_0) {
      TerminateProcess(process, 0);
      WaitForSingleObject(process, INFINITE);
    }
    CloseHandle(process);
  }
  RemoveRuntimeDirectory(directory);
}

std::wstring ExecutableDirectory() {
  std::vector<wchar_t> path(32768, L'\0');
  DWORD length = GetModuleFileNameW(nullptr, path.data(), static_cast<DWORD>(path.size()));
  if (length == 0 || length >= path.size()) throw std::runtime_error("core unavailable");
  std::wstring value(path.data(), length);
  auto separator = value.find_last_of(L"\\/");
  if (separator == std::wstring::npos) throw std::runtime_error("core unavailable");
  value.resize(separator);
  return value;
}

bool IsExecutableFile(std::wstring const& path) {
  DWORD attributes = GetFileAttributesW(path.c_str());
  return attributes != INVALID_FILE_ATTRIBUTES && !(attributes & FILE_ATTRIBUTE_DIRECTORY);
}

bool CreateJunction(std::wstring const& target, std::wstring const& source) {
  if (GetFileAttributesW(target.c_str()) != INVALID_FILE_ATTRIBUTES) return true;
  std::wstring command = L"cmd.exe /d /c mklink /J " + Quote(target) + L" " + Quote(source);
  std::vector<wchar_t> mutable_command(command.begin(), command.end());
  mutable_command.push_back(L'\0');
  STARTUPINFOW startup{};
  startup.cb = sizeof(startup);
  PROCESS_INFORMATION process{};
  if (!CreateProcessW(nullptr, mutable_command.data(), nullptr, nullptr, FALSE, CREATE_NO_WINDOW,
      nullptr, nullptr, &startup, &process)) return false;
  CloseHandle(process.hThread);
  WaitForSingleObject(process.hProcess, 5000);
  DWORD exit_code = 1;
  GetExitCodeProcess(process.hProcess, &exit_code);
  CloseHandle(process.hProcess);
  return exit_code == 0 && GetFileAttributesW(target.c_str()) != INVALID_FILE_ATTRIBUTES;
}

std::wstring PackagePythonRuntime(std::wstring const& core_directory, std::wstring const& python) {
  // A full-trust process in an MSIX package cannot reliably launch a child
  // executable directly from WindowsApps. Keep the large Core tree packaged,
  // but launch the small Python loader from a writable per-user cache.
  if (python.find(L"\\WindowsApps\\") == std::wstring::npos) return python;

  wchar_t root[MAX_PATH]{ };
  DWORD length = GetTempPathW(static_cast<DWORD>(std::size(root)), root);
  if (length == 0 || length >= std::size(root)) return python;
  std::wstring cache(root, length);
  cache += L"YoungRouter\\python-runtime-v4";
  if (!CreateDirectoryW((std::wstring(root, length) + L"YoungRouter").c_str(), nullptr) &&
      GetLastError() != ERROR_ALREADY_EXISTS) {
    return python;
  }
  if (IsExecutableFile(cache + L"\\python.exe") &&
      IsExecutableFile(cache + L"\\.ready") &&
      IsExecutableFile(cache + L"\\Lib\\site-packages\\litellm\\__init__.py")) {
    return cache + L"\\python.exe";
  }
  // An interrupted copy can leave a partial Lib tree that cannot be repaired
  // by copying over the read-only package files. Build the cache in a fresh
  // directory, then publish it only after every runtime file is present.
  std::wstring failed = cache + L".failed";
  std::error_code error;
  std::filesystem::remove_all(failed, error);
  error.clear();
  std::filesystem::rename(cache, failed, error);
  if (error) {
    CreateDirectoryW(failed.c_str(), nullptr);
    for (auto const* entry : {L"python.exe", L"python3.dll", L"python312.dll", L"vcruntime140.dll",
                              L"vcruntime140_1.dll", L"DLLs", L"Lib", L"libs", L"tcl"}) {
      std::filesystem::rename(cache + L"\\" + entry, failed + L"\\" + entry, error);
      error.clear();
    }
  }
  if (!CreateDirectoryW(cache.c_str(), nullptr) && GetLastError() != ERROR_ALREADY_EXISTS) {
    std::filesystem::remove_all(failed, error);
    return python;
  }

  std::wstring source = core_directory + L"\\runtime\\bin\\";
  for (auto const* name : {L"python.exe", L"python3.dll", L"python312.dll", L"vcruntime140.dll", L"vcruntime140_1.dll"}) {
    if (!CopyFileW((source + name).c_str(), (cache + L"\\" + name).c_str(), FALSE)) return python;
  }
  std::wstring robocopy = L"C:\\Windows\\System32\\robocopy.exe";
  for (auto const* directory : {L"DLLs", L"Lib"}) {
    std::wstring command = Quote(robocopy) + L" " + Quote(source + directory) + L" " +
        Quote(cache + L"\\" + directory) + L" /E /MT:8 /NFL /NDL /NJH /NJS /NP /R:0 /W:0";
    std::vector<wchar_t> mutable_command(command.begin(), command.end());
    mutable_command.push_back(L'\0');
    STARTUPINFOW startup{};
    startup.cb = sizeof(startup);
    PROCESS_INFORMATION process{};
    if (!CreateProcessW(nullptr, mutable_command.data(), nullptr, nullptr, FALSE, CREATE_NO_WINDOW,
        nullptr, nullptr, &startup, &process)) return python;
    CloseHandle(process.hThread);
    WaitForSingleObject(process.hProcess, INFINITE);
    DWORD exit_code = 1;
    GetExitCodeProcess(process.hProcess, &exit_code);
    CloseHandle(process.hProcess);
    if (exit_code > 7) {
      std::filesystem::remove_all(failed, error);
      return python;
    }
  }
  for (auto const* directory : {L"libs", L"tcl"}) {
    if (!CreateJunction(cache + L"\\" + directory, source + directory)) {
      std::filesystem::remove_all(failed, error);
      return python;
    }
  }
  HANDLE ready = CreateFileW((cache + L"\\.ready").c_str(), GENERIC_WRITE, 0, nullptr,
      CREATE_ALWAYS, FILE_ATTRIBUTE_NORMAL, nullptr);
  if (ready == INVALID_HANDLE_VALUE) {
    std::filesystem::remove_all(failed, error);
    return python;
  }
  CloseHandle(ready);
  std::filesystem::remove_all(failed, error);
  return cache + L"\\python.exe";
}

bool IsEnvironmentName(std::wstring_view entry, std::wstring_view name) {
  if (entry.size() <= name.size() || entry[name.size()] != L'=') return false;
  for (size_t index = 0; index < name.size(); ++index) {
    if (std::towupper(entry[index]) != std::towupper(name[index])) return false;
  }
  return true;
}

std::vector<wchar_t> ChildEnvironment(std::wstring const& core_directory, std::wstring const& python_home, HANDLE parent_handle) {
  LPWCH source = GetEnvironmentStringsW();
  if (!source) throw std::runtime_error("core unavailable");
  std::vector<std::wstring> entries;
  for (LPCWCH current = source; *current != L'\0'; current += wcslen(current) + 1) {
    std::wstring entry(current);
    if (!IsEnvironmentName(entry, L"PYTHONPATH") && !IsEnvironmentName(entry, L"LITELLM_BIN") &&
        !IsEnvironmentName(entry, L"YOUNG_ROUTER_PARENT_HANDLE")) {
      entries.push_back(std::move(entry));
    }
  }
  FreeEnvironmentStringsW(source);
  entries.push_back(L"PYTHONHOME=" + python_home);
  entries.push_back(L"PYTHONPATH=" + core_directory);
  entries.push_back(L"LITELLM_BIN=" + core_directory + L"\\runtime\\bin\\litellm.cmd");
  wchar_t handle_value[32]{};
  swprintf_s(handle_value, L"%llx", reinterpret_cast<unsigned long long>(parent_handle));
  entries.push_back(L"YOUNG_ROUTER_PARENT_HANDLE=" + std::wstring(handle_value));
  std::sort(entries.begin(), entries.end(), [](std::wstring const& left, std::wstring const& right) {
    return _wcsicmp(left.c_str(), right.c_str()) < 0;
  });
  std::vector<wchar_t> result;
  for (auto const& entry : entries) {
    result.insert(result.end(), entry.begin(), entry.end());
    result.push_back(L'\0');
  }
  result.push_back(L'\0');
  return result;
}

bool HasRequiredCoreFiles(std::wstring const& core_directory) {
  namespace fs = std::filesystem;
  std::error_code error;
  std::vector<fs::path> required{
      fs::path(core_directory) / L"young_router" / L"core" / L"__main__.py",
      fs::path(core_directory) / L"young_router" / L"config" / L"api.py",
      fs::path(core_directory) / L"young_router" / L"webdav" / L"core.py",
      fs::path(core_directory) / L"young_router" / L"core" / L"codex_config.py",
      fs::path(core_directory) / L"young_router" / L"core" / L"runtime_settings_io.py",
      fs::path(core_directory) / L"sitecustomize.py",
      fs::path(core_directory) / L"runtime" / L"bin" / L"litellm.cmd",
  };
  for (auto const& path : required) {
    error.clear();
    if (!fs::is_regular_file(path, error) || error) return false;
  }
  return true;
}

// A WebDAV sync reads and writes a remote file, so it can take minutes like a
// model probe.  Applying the 30 s default to it reported "core unavailable"
// while Core was still finishing the sync it had already started.
bool IsWebdavRemoteOperation(winrt::Windows::Data::Json::JsonObject const& request) {
  try {
    if (WideToUtf8(request.GetNamedString(L"method", L"").c_str()) != "dispatch") return false;
    auto action = request.GetNamedObject(L"params").GetNamedObject(L"action");
    if (WideToUtf8(action.GetNamedString(L"domain", L"").c_str()) != std::string("webdav")) return false;
    const std::string type = WideToUtf8(action.GetNamedString(L"type", L"").c_str());
    return type == "push" || type == "webdav_push" || type == "pull" ||
           type == "webdav_pull" || type == "sync" || type == "webdav_sync";
  } catch (...) {
    return false;
  }
}

// A model-list read can query a provider's `/v1/models` or refresh a relay
// station's resource roster. Either can outlive the ordinary 30 s Core request
// budget while waiting on the remote service.
bool IsModelListingReadOperation(winrt::Windows::Data::Json::JsonObject const& request) {
  try {
    if (WideToUtf8(request.GetNamedString(L"method", L"").c_str()) != "dispatch") return false;
    auto action = request.GetNamedObject(L"params").GetNamedObject(L"action");
    const std::string domain = WideToUtf8(action.GetNamedString(L"domain", L"").c_str());
    std::string type = WideToUtf8(action.GetNamedString(L"type", L"").c_str());
    if (type.empty()) type = WideToUtf8(action.GetNamedString(L"action", L"").c_str());
    const auto first = type.find_first_not_of(" \\t\\r\\n");
    type = first == std::string::npos
        ? std::string{}
        : type.substr(first, type.find_last_not_of(" \\t\\r\\n") - first + 1);
    std::transform(type.begin(), type.end(), type.begin(), [](unsigned char character) {
      return static_cast<char>(std::tolower(character));
    });
    std::replace(type.begin(), type.end(), '.', '_');
    std::replace(type.begin(), type.end(), '-', '_');
    std::replace(type.begin(), type.end(), '/', '_');
    if (domain == "providers_models") {
      return type == "providers_fetch_models" || type == "provider_fetch_models" ||
             type == "fetch_models" || type == "provider_fetch_relay_resource_models" ||
             type == "workbuddy_models" || type == "our_free_model_models";
    }
    if (domain == "relay_accounts") {
      return type == "resources_refresh" || type == "relay_resources_refresh" ||
             type == "account_resources_refresh";
    }
    return false;
  } catch (...) {
    return false;
  }
}

// A usage read is a network read against a third-party relay: a busy station
// answers one page in anywhere from one second to over a minute, so the 30 s
// default abandoned the read and the pane then reported a relay it had just
// chosen as if nothing were selected.
bool IsOnlineUsageReadOperation(winrt::Windows::Data::Json::JsonObject const& request) {
  try {
    if (WideToUtf8(request.GetNamedString(L"method", L"").c_str()) != "dispatch") return false;
    auto action = request.GetNamedObject(L"params").GetNamedObject(L"action");
    if (WideToUtf8(action.GetNamedString(L"domain", L"").c_str()) != std::string("logs")) return false;
    const std::string type = WideToUtf8(action.GetNamedString(L"type", L"").c_str());
    return type == "logs.refresh_online_usage" || type == "logs.refresh" || type == "logs.reload" ||
           type == "logs.load_more" || type == "logs.previous_page" || type == "logs.first_page" ||
           type == "logs.last_page" || type == "logs.goto_page" || type == "logs.set_page_rows" ||
           type == "logs.set_time_range";
  } catch (...) {
    return false;
  }
}

// A managed-proxy lifecycle dispatch replaces the proxy, which the drain budget
// lets run for minutes.  The 30 s default expired mid-restart and tore Core
// down, leaving every window stating "starting" with nothing to correct it.
bool IsServiceLifecycleOperation(winrt::Windows::Data::Json::JsonObject const& request) {
  try {
    if (WideToUtf8(request.GetNamedString(L"method", L"").c_str()) != "dispatch") return false;
    auto action = request.GetNamedObject(L"params").GetNamedObject(L"action");
    if (action.HasKey(L"domain")) return false;
    std::string type = WideToUtf8(action.GetNamedString(L"type", L"").c_str());
    std::transform(type.begin(), type.end(), type.begin(), [](unsigned char character) {
      return static_cast<char>(std::tolower(character));
    });
    return type == "service.start" || type == "service.stop" ||
           type == "service.restart" || type == "service.reclaim_port" ||
           type == "service.reload";
  } catch (...) {
    return false;
  }
}

std::string ReadSubscriptionId(std::string const& response) {
  auto outer = winrt::Windows::Data::Json::JsonObject::Parse(Utf8ToWide(response));
  if (outer.GetNamedNumber(L"protocol_version", 0) != 1 || !outer.GetNamedBoolean(L"ok", false)) {
    throw std::runtime_error("invalid Core subscription");
  }
  auto subscription = outer.GetNamedObject(L"result").GetNamedString(L"subscription_id");
  if (subscription.empty()) throw std::runtime_error("invalid Core subscription");
  return WideToUtf8(subscription.c_str());
}

constexpr char kSubscriptionSnapshotRequest[] =
    R"({"protocol_version":1,"request_id":"native-subscription-snapshot","method":"snapshot","params":{}})";

std::string ReadSubscriptionSnapshot(std::string const& response) {
  using namespace winrt::Windows::Data::Json;
  auto outer = JsonObject::Parse(Utf8ToWide(response));
  if (outer.GetNamedNumber(L"protocol_version", 0) != 1 || !outer.GetNamedBoolean(L"ok", false) ||
      outer.GetNamedString(L"request_id", L"") != L"native-subscription-snapshot") {
    throw std::runtime_error("invalid Core snapshot");
  }
  auto snapshot = outer.GetNamedObject(L"result").GetNamedObject(L"snapshot");
  const auto revision = snapshot.GetNamedNumber(L"revision", -1);
  if (snapshot.GetNamedNumber(L"protocol_version", 0) != 1 || revision < 0 || revision != std::floor(revision)) {
    throw std::runtime_error("invalid Core snapshot");
  }
  JsonObject event;
  event.SetNamedValue(L"protocol_version", JsonValue::CreateNumberValue(1));
  event.SetNamedValue(L"event", JsonValue::CreateStringValue(L"snapshot"));
  event.SetNamedValue(L"revision", JsonValue::CreateNumberValue(revision));
  event.SetNamedValue(L"snapshot", snapshot);
  return WideToUtf8(event.Stringify().c_str());
}

std::string ReadPolledEvent(std::string const& response) {
  using namespace winrt::Windows::Data::Json;
  auto outer = JsonObject::Parse(Utf8ToWide(response));
  if (outer.GetNamedNumber(L"protocol_version", 0) != 1) throw std::runtime_error("invalid Core event");
  auto value = outer.GetNamedValue(L"event");
  // GetNamedObject throws for a present JSON null, which is a quiet heartbeat.
  if (value.ValueType() == JsonValueType::Null) return {};
  return WideToUtf8(value.GetObject().Stringify().c_str());
}

struct WinHttpHandleCloser {
  void operator()(HINTERNET handle) const noexcept {
    if (handle) WinHttpCloseHandle(handle);
  }
};

using WinHttpHandle = std::unique_ptr<std::remove_pointer_t<HINTERNET>, WinHttpHandleCloser>;

}  // namespace

// What requests to one Core share: a WinHTTP session and a connection to its
// control endpoint.  Both were opened per request before this existed, so every
// settings control paid a fresh TCP handshake and threw away the keep-alive
// connection Core already answers with (``_CoreRequestHandler`` serves
// HTTP/1.1 for exactly that reason).
struct CoreIPCBridge::Transport {
  // Declared session first so it is destroyed last: WinHTTP requires a
  // connection handle to be closed before the session it came from.
  WinHttpHandle session;
  WinHttpHandle connection;
  std::wstring address;
  unsigned short port = 0;
};

CoreIPCBridge& CoreIPCBridge::Shared() {
  static CoreIPCBridge instance;
  return instance;
}

CoreIPCBridge::~CoreIPCBridge() {
  Stop();
}

int CoreIPCBridge::AddEventHandler(std::function<void(std::string const&)> handler) {
  std::lock_guard guard(mutex_);
  next_event_handler_token_ += 1;
  event_handlers_[next_event_handler_token_] = std::move(handler);
  return next_event_handler_token_;
}

void CoreIPCBridge::RemoveEventHandler(int token) {
  std::lock_guard guard(mutex_);
  event_handlers_.erase(token);
}

std::string CoreIPCBridge::Send(std::string const& request_json) {
  if (stopping_) throw std::runtime_error("core unavailable");
  // One parse answers the method and every timeout predicate.  Each helper
  // used to convert and parse the body on its own, so one dispatch paid four
  // full UTF-8 -> UTF-16 conversions plus parses of the same bytes.
  auto parsed_request = winrt::Windows::Data::Json::JsonObject::Parse(Utf8ToWide(request_json));
  const std::string method = WideToUtf8(parsed_request.GetNamedString(L"method", L"").c_str());
  const bool is_subscription = method == "subscribe";
  // A model probe waits for the deployment's own first-event budget and then
  // for a complete fingerprint answer, so it outlives the 30 s default; a
  // WebDAV remote operation and a proxy lifecycle dispatch earn the same wait.
  // A usage read is a network read against a third-party relay, and a busy
  // station answers one page in anywhere from one second to over a minute; the
  // 30 s default abandoned those reads and the pane then reported a relay it
  // had just chosen as if nothing were selected.
  const bool slow_remote_operation = method == "probe" || IsWebdavRemoteOperation(parsed_request) ||
                                     IsServiceLifecycleOperation(parsed_request) ||
                                     IsModelListingReadOperation(parsed_request) ||
                                     IsOnlineUsageReadOperation(parsed_request);
  const int receive_timeout_ms = slow_remote_operation ? 900000 : 30000;
  for (int attempt = 0; attempt < 2; ++attempt) {
    auto [endpoint, session, generation] = EnsureSession();
    try {
      auto result = Request(endpoint, L"", L"POST", request_json, session, receive_timeout_ms);
      if (IsSessionFailure(result.status)) {
        InvalidateCoreIfGeneration(generation, true);
        continue;
      }
      // Core operations deliberately use typed 4xx response envelopes. Leave
      // those intact so the shared protocol client can surface the safe error.
      if ((result.status != 200 && (result.status < 400 || result.status >= 500)) || result.body.empty()) {
        throw std::runtime_error("core unavailable");
      }
      if (is_subscription && result.status == 200) StartPolling(request_json, result.body, generation);
      return result.body;
    } catch (std::exception const& error) {
      InvalidateCoreIfGeneration(generation, true);
      if (attempt != 0) throw;
    } catch (...) {
      InvalidateCoreIfGeneration(generation, true);
      if (attempt != 0) throw;
    }
  }
  throw std::runtime_error("core unavailable");
}

std::optional<std::string> CoreIPCBridge::RegisterFileCapability(std::wstring const& path, std::string const& purpose) {
  if (purpose != "import" && purpose != "export" && purpose != "claude-profile") return std::nullopt;
  try {
    winrt::Windows::Data::Json::JsonObject payload;
    payload.SetNamedValue(L"purpose", winrt::Windows::Data::Json::JsonValue::CreateStringValue(Utf8ToWide(purpose)));
    payload.SetNamedValue(L"path", winrt::Windows::Data::Json::JsonValue::CreateStringValue(path));
    auto [endpoint, session, generation] = EnsureSession();
    auto result = Request(endpoint, L"host/file-capability", L"POST", WideToUtf8(payload.Stringify().c_str()), session);
    if (IsSessionFailure(result.status)) {
      InvalidateCoreIfGeneration(generation, true);
      return std::nullopt;
    }
    if (result.status != 200 || result.body.empty()) return std::nullopt;
    auto response = winrt::Windows::Data::Json::JsonObject::Parse(Utf8ToWide(result.body));
    if (response.GetNamedNumber(L"protocol_version", 0) != 1) return std::nullopt;
    std::wstring token = response.GetNamedString(L"token", L"").c_str();
    return token.empty() ? std::nullopt : std::optional<std::string>(WideToUtf8(token));
  } catch (...) {
    return std::nullopt;
  }
}

std::optional<CoreIPCBridge::SecretCapability> CoreIPCBridge::CreateSecretCapability(
    std::string const& domain,
    std::string const& field,
    std::optional<std::string> const& target,
    std::string const& purpose) {
  if (domain.empty() || domain.size() > 64 || field.empty() || field.size() > 64 ||
      (target && target->size() > 256) || purpose != "settings") return std::nullopt;
  try {
    winrt::Windows::Data::Json::JsonObject payload;
    payload.SetNamedValue(L"domain", winrt::Windows::Data::Json::JsonValue::CreateStringValue(Utf8ToWide(domain)));
    payload.SetNamedValue(L"field", winrt::Windows::Data::Json::JsonValue::CreateStringValue(Utf8ToWide(field)));
    payload.SetNamedValue(L"purpose", winrt::Windows::Data::Json::JsonValue::CreateStringValue(Utf8ToWide(purpose)));
    if (target && !target->empty()) {
      payload.SetNamedValue(L"target", winrt::Windows::Data::Json::JsonValue::CreateStringValue(Utf8ToWide(*target)));
    }
    auto result = HostRequest(L"host/secret/capability", WideToUtf8(payload.Stringify().c_str()), false);
    if (!result || result->status != 200 || result->body.empty()) return std::nullopt;
    auto response = winrt::Windows::Data::Json::JsonObject::Parse(Utf8ToWide(result->body));
    if (response.Size() != 4 || response.GetNamedNumber(L"protocol_version", 0) != 1 ||
        !response.HasKey(L"secret_token") || !response.HasKey(L"revision") || !response.HasKey(L"present")) {
      return std::nullopt;
    }
    std::string token = WideToUtf8(response.GetNamedString(L"secret_token", L"").c_str());
    if (token.empty() || token.size() > 256) return std::nullopt;
    return SecretCapability{std::move(token), response.GetNamedBoolean(L"present", false)};
  } catch (...) {
    return std::nullopt;
  }
}

std::optional<CoreIPCBridge::SecretStageResult> CoreIPCBridge::StageSecret(
    std::string const& secret_token,
    std::optional<std::string> const& value,
    bool clear) {
  if (secret_token.empty() || secret_token.size() > 256 || (!clear && !value) ||
      (value && value->size() > 16 * 1024)) return std::nullopt;
  try {
    winrt::Windows::Data::Json::JsonObject payload;
    payload.SetNamedValue(L"secret_token", winrt::Windows::Data::Json::JsonValue::CreateStringValue(Utf8ToWide(secret_token)));
    if (clear) {
      payload.SetNamedValue(L"clear", winrt::Windows::Data::Json::JsonValue::CreateBooleanValue(true));
    } else {
      payload.SetNamedValue(L"value", winrt::Windows::Data::Json::JsonValue::CreateStringValue(Utf8ToWide(value.value_or(""))));
    }
    auto result = HostRequest(L"host/secret/stage", WideToUtf8(payload.Stringify().c_str()), false);
    if (!result || result->status != 200 || result->body.empty()) return std::nullopt;
    auto response = winrt::Windows::Data::Json::JsonObject::Parse(Utf8ToWide(result->body));
    if (response.Size() != 3 || response.GetNamedNumber(L"protocol_version", 0) != 1 ||
        !response.HasKey(L"revision") || !response.HasKey(L"present")) return std::nullopt;
    double revision = response.GetNamedNumber(L"revision", -1);
    if (revision < 0 || revision != floor(revision)) return std::nullopt;
    return SecretStageResult{revision, response.GetNamedBoolean(L"present", false)};
  } catch (...) {
    return std::nullopt;
  }
}

std::optional<CoreIPCBridge::SecretReadCapability> CoreIPCBridge::CreateSecretReadCapability(
    std::string const& domain,
    std::string const& field,
    std::optional<std::string> const& target) {
  if (domain.empty() || domain.size() > 64 || field.empty() || field.size() > 128 ||
      (target && target->size() > 256)) return std::nullopt;
  try {
    winrt::Windows::Data::Json::JsonObject payload;
    payload.SetNamedValue(L"domain", winrt::Windows::Data::Json::JsonValue::CreateStringValue(Utf8ToWide(domain)));
    payload.SetNamedValue(L"field", winrt::Windows::Data::Json::JsonValue::CreateStringValue(Utf8ToWide(field)));
    // The Core route has a strict three-field envelope.  Keep the target key
    // present even for domain-level secrets; JSON null represents no target.
    if (target && !target->empty()) {
      payload.SetNamedValue(L"target", winrt::Windows::Data::Json::JsonValue::CreateStringValue(Utf8ToWide(*target)));
    } else {
      payload.SetNamedValue(L"target", winrt::Windows::Data::Json::JsonValue::CreateNullValue());
    }
    auto result = HostRequest(L"host/secret/read-capability", WideToUtf8(payload.Stringify().c_str()), false);
    if (!result || result->status != 200 || result->body.empty()) return std::nullopt;
    auto response = winrt::Windows::Data::Json::JsonObject::Parse(Utf8ToWide(result->body));
    if (response.Size() != 4 || response.GetNamedNumber(L"protocol_version", 0) != 1 ||
        !response.HasKey(L"secret_read_token") || !response.HasKey(L"revision") || !response.HasKey(L"present")) {
      return std::nullopt;
    }
    double revision = response.GetNamedNumber(L"revision", -1);
    std::string token = WideToUtf8(response.GetNamedString(L"secret_read_token", L"").c_str());
    if (revision < 0 || revision != std::floor(revision) || token.empty() || token.size() > 256) {
      return std::nullopt;
    }
    return SecretReadCapability{std::move(token)};
  } catch (...) {
    return std::nullopt;
  }
}

std::optional<std::string> CoreIPCBridge::ReadSecret(std::string const& secret_read_token, bool allow_multiline) {
  if (secret_read_token.empty() || secret_read_token.size() > 256) return std::nullopt;
  try {
    winrt::Windows::Data::Json::JsonObject payload;
    payload.SetNamedValue(
        L"secret_read_token",
        winrt::Windows::Data::Json::JsonValue::CreateStringValue(Utf8ToWide(secret_read_token)));
    auto result = HostRequest(L"host/secret/read", WideToUtf8(payload.Stringify().c_str()), false);
    if (!result || result->status != 200 || result->body.empty()) return std::nullopt;
    auto response = winrt::Windows::Data::Json::JsonObject::Parse(Utf8ToWide(result->body));
    if (response.Size() != 2 || response.GetNamedNumber(L"protocol_version", 0) != 1 || !response.HasKey(L"value")) {
      return std::nullopt;
    }
    std::string value = WideToUtf8(response.GetNamedString(L"value", L"").c_str());
    if (value.size() > 16 * 1024 || value.find('\0') != std::string::npos ||
        (!allow_multiline && (value.find('\r') != std::string::npos || value.find('\n') != std::string::npos))) {
      return std::nullopt;
    }
    return value;
  } catch (...) {
    return std::nullopt;
  }
}

std::optional<std::string> CoreIPCBridge::ReadPlainTextSecret(
    std::string const& domain,
    std::string const& field,
    std::optional<std::string> const& target) {
  auto capability = CreateSecretReadCapability(domain, field, target);
  if (!capability) return std::nullopt;
  return ReadSecret(
      capability->token,
      domain == "runtime" && field == "setting" && target &&
          *target == "YOUNG_ROUTER_DSH_VISION_ROUTER_CONFIG_JSON");
}

std::optional<CoreIPCBridge::RelayLoginResult> CoreIPCBridge::AcceptRelayLogin(
    std::string const& account_id,
    std::string const& account_type,
    std::string const& label,
    std::string const& origin,
    std::string const& username,
    std::optional<std::string> const& cookie,
    std::optional<std::string> const& access_token,
    std::optional<std::string> const& refresh_token,
    std::optional<std::string> const& password,
    std::optional<std::string> const& user_id,
    std::optional<std::string> const& station_id,
    std::optional<std::string> const& station_name,
    std::optional<std::string> const& station_type,
    std::optional<std::string> const& station_origin,
    bool remember_password,
    std::optional<bool> auto_grouping,
    bool pending_account) {
  if (account_id.empty() || account_id.size() > 96 ||
      (account_type != "newapi" && account_type != "sub2api") ||
      label.empty() || label.size() > 160 || origin.empty() || origin.size() > 2048 ||
      username.empty() || username.size() > 320 ||
      (cookie && cookie->size() > 32768) ||
      (access_token && access_token->size() > 32768) ||
      (refresh_token && refresh_token->size() > 32768) ||
      (password && password->size() > 4096) ||
      // The header the station parses as a decimal integer: a value that cannot
      // be one is refused here rather than sent to be rejected.
      (user_id && !user_id->empty() &&
       (user_id->size() > 32 || user_id->find_first_not_of("0123456789") != std::string::npos)) ||
      ((!cookie || cookie->empty()) && (!access_token || access_token->empty()))) {
    return std::nullopt;
  }
  try {
    winrt::Windows::Data::Json::JsonObject payload;
    payload.SetNamedValue(L"account_id", winrt::Windows::Data::Json::JsonValue::CreateStringValue(Utf8ToWide(account_id)));
    payload.SetNamedValue(L"type", winrt::Windows::Data::Json::JsonValue::CreateStringValue(Utf8ToWide(account_type)));
    payload.SetNamedValue(L"label", winrt::Windows::Data::Json::JsonValue::CreateStringValue(Utf8ToWide(label)));
    payload.SetNamedValue(L"origin", winrt::Windows::Data::Json::JsonValue::CreateStringValue(Utf8ToWide(origin)));
    payload.SetNamedValue(L"username", winrt::Windows::Data::Json::JsonValue::CreateStringValue(Utf8ToWide(username)));
    if (cookie && !cookie->empty()) {
      payload.SetNamedValue(L"cookie", winrt::Windows::Data::Json::JsonValue::CreateStringValue(Utf8ToWide(*cookie)));
    }
    if (access_token && !access_token->empty()) {
      payload.SetNamedValue(L"access_token", winrt::Windows::Data::Json::JsonValue::CreateStringValue(Utf8ToWide(*access_token)));
    }
    if (refresh_token && !refresh_token->empty()) {
      payload.SetNamedValue(L"refresh_token", winrt::Windows::Data::Json::JsonValue::CreateStringValue(Utf8ToWide(*refresh_token)));
    }
    if (password && !password->empty()) {
      payload.SetNamedValue(L"password", winrt::Windows::Data::Json::JsonValue::CreateStringValue(Utf8ToWide(*password)));
    }
    if (user_id && !user_id->empty()) {
      payload.SetNamedValue(L"user_id", winrt::Windows::Data::Json::JsonValue::CreateStringValue(Utf8ToWide(*user_id)));
    }
    if (station_id && !station_id->empty()) {
      payload.SetNamedValue(L"station_id", winrt::Windows::Data::Json::JsonValue::CreateStringValue(Utf8ToWide(*station_id)));
    }
    if (station_name && !station_name->empty()) {
      payload.SetNamedValue(L"station_name", winrt::Windows::Data::Json::JsonValue::CreateStringValue(Utf8ToWide(*station_name)));
    }
    if (station_type && !station_type->empty()) {
      payload.SetNamedValue(L"station_type", winrt::Windows::Data::Json::JsonValue::CreateStringValue(Utf8ToWide(*station_type)));
    }
    if (station_origin && !station_origin->empty()) {
      payload.SetNamedValue(L"station_origin", winrt::Windows::Data::Json::JsonValue::CreateStringValue(Utf8ToWide(*station_origin)));
    }
    if (remember_password) {
      payload.SetNamedValue(L"remember_password", winrt::Windows::Data::Json::JsonValue::CreateBooleanValue(true));
    }
    if (auto_grouping.has_value()) {
      payload.SetNamedValue(L"auto_grouping", winrt::Windows::Data::Json::JsonValue::CreateBooleanValue(*auto_grouping));
    }
    if (pending_account) {
      payload.SetNamedValue(L"pending_account", winrt::Windows::Data::Json::JsonValue::CreateBooleanValue(true));
    }
    auto body = WideToUtf8(payload.Stringify().c_str());
    if (body.size() > 96 * 1024) return std::nullopt;
    auto result = HostRequest(L"host/relay/login", body, false, 60000);
    if (!result || result->status != 200 || result->body.empty()) return std::nullopt;
    auto response = winrt::Windows::Data::Json::JsonObject::Parse(Utf8ToWide(result->body));
    if (response.Size() != 4 || !response.HasKey(L"protocol_version") ||
        !response.HasKey(L"revision") || !response.HasKey(L"login_status") ||
        !response.HasKey(L"username") ||
        response.GetNamedNumber(L"protocol_version", 0) != 1 ||
        response.GetNamedString(L"login_status", L"") != L"signed_in") {
      return std::nullopt;
    }
    double revision = response.GetNamedNumber(L"revision", -1);
    auto accepted_username = WideToUtf8(response.GetNamedString(L"username", L"").c_str());
    if (revision < 0 || revision != floor(revision) || accepted_username.empty() || accepted_username.size() > 320) {
      return std::nullopt;
    }
    return RelayLoginResult{revision, std::move(accepted_username)};
  } catch (...) {
    return std::nullopt;
  }
}

std::optional<CoreIPCBridge::RelaySessionRestoreResult> CoreIPCBridge::RestoreRelaySession(
    std::string const& account_id,
    std::string const& account_type,
    std::string const& label,
    std::string const& origin,
    std::string const& login_status,
    std::optional<std::string> const& username,
    std::optional<std::string> const& cookie,
    std::optional<std::string> const& access_token,
    std::optional<std::string> const& refresh_token,
    std::optional<std::string> const& user_id,
    std::optional<double> const& quota) {
  bool signed_in = login_status == "signed_in";
  bool check_status = login_status == "unknown" || login_status == "signed_out" || login_status == "expired";
  if (account_id.empty() || account_id.size() > 96 ||
      (account_type != "newapi" && account_type != "sub2api") ||
      label.empty() || label.size() > 160 || origin.empty() || origin.size() > 2048 ||
      (!signed_in && !check_status) ||
      (username && username->size() > 320) ||
      (cookie && cookie->size() > 32768) ||
      (access_token && access_token->size() > 32768) ||
      (refresh_token && refresh_token->size() > 32768) ||
      (user_id && !user_id->empty() &&
       (user_id->size() > 32 || user_id->find_first_not_of("0123456789") != std::string::npos)) ||
      (signed_in && (!username || username->empty() || ((!cookie || cookie->empty()) && (!access_token || access_token->empty())))) ||
      (!signed_in && ((cookie && !cookie->empty()) || (access_token && !access_token->empty()) || (refresh_token && !refresh_token->empty())))) {
    return std::nullopt;
  }
  try {
    winrt::Windows::Data::Json::JsonObject payload;
    payload.SetNamedValue(L"account_id", winrt::Windows::Data::Json::JsonValue::CreateStringValue(Utf8ToWide(account_id)));
    payload.SetNamedValue(L"type", winrt::Windows::Data::Json::JsonValue::CreateStringValue(Utf8ToWide(account_type)));
    payload.SetNamedValue(L"label", winrt::Windows::Data::Json::JsonValue::CreateStringValue(Utf8ToWide(label)));
    payload.SetNamedValue(L"origin", winrt::Windows::Data::Json::JsonValue::CreateStringValue(Utf8ToWide(origin)));
    payload.SetNamedValue(L"login_status", winrt::Windows::Data::Json::JsonValue::CreateStringValue(Utf8ToWide(login_status)));
    if (username && !username->empty()) {
      payload.SetNamedValue(L"username", winrt::Windows::Data::Json::JsonValue::CreateStringValue(Utf8ToWide(*username)));
    }
    if (cookie && !cookie->empty()) {
      payload.SetNamedValue(L"cookie", winrt::Windows::Data::Json::JsonValue::CreateStringValue(Utf8ToWide(*cookie)));
    }
    if (access_token && !access_token->empty()) {
      payload.SetNamedValue(L"access_token", winrt::Windows::Data::Json::JsonValue::CreateStringValue(Utf8ToWide(*access_token)));
    }
    if (refresh_token && !refresh_token->empty()) {
      payload.SetNamedValue(L"refresh_token", winrt::Windows::Data::Json::JsonValue::CreateStringValue(Utf8ToWide(*refresh_token)));
    }
    if (user_id && !user_id->empty()) {
      payload.SetNamedValue(L"user_id", winrt::Windows::Data::Json::JsonValue::CreateStringValue(Utf8ToWide(*user_id)));
    }
    if (quota && std::isfinite(*quota)) {
      payload.SetNamedValue(L"quota", winrt::Windows::Data::Json::JsonValue::CreateNumberValue(*quota));
    }
    auto body = WideToUtf8(payload.Stringify().c_str());
    if (body.size() > 96 * 1024) return std::nullopt;
    auto result = HostRequest(L"host/relay/restore", body, false, 60000);
    if (!result || result->status != 200 || result->body.empty()) return std::nullopt;
    auto response = winrt::Windows::Data::Json::JsonObject::Parse(Utf8ToWide(result->body));
    if (response.Size() != 4 || !response.HasKey(L"protocol_version") ||
        !response.HasKey(L"revision") || !response.HasKey(L"login_status") ||
        !response.HasKey(L"username") || response.GetNamedNumber(L"protocol_version", 0) != 1) {
      return std::nullopt;
    }
    double revision = response.GetNamedNumber(L"revision", -1);
    auto restored_status = WideToUtf8(response.GetNamedString(L"login_status", L"").c_str());
    auto restored_username = WideToUtf8(response.GetNamedString(L"username", L"").c_str());
    if (revision < 0 || revision != floor(revision) ||
        (restored_status != "signed_in" && restored_status != "signed_out" && restored_status != "expired") ||
        restored_username.size() > 320) {
      return std::nullopt;
    }
    return RelaySessionRestoreResult{revision, std::move(restored_status), std::move(restored_username)};
  } catch (...) {
    return std::nullopt;
  }
}

std::optional<CoreIPCBridge::HttpResult> CoreIPCBridge::HostRequest(
    std::wstring const& route,
    std::string const& body,
    bool retry_session,
    int receive_timeout_ms) {
  const int attempts = retry_session ? 2 : 1;
  for (int attempt = 0; attempt < attempts; ++attempt) {
    unsigned long generation = 0;
    try {
      auto active = EnsureSession();
      generation = active.generation;
      auto const& endpoint = active.endpoint;
      auto const& session = active.token;
      auto result = Request(endpoint, route, L"POST", body, session, receive_timeout_ms);
      if (IsSessionFailure(result.status)) {
        InvalidateCoreIfGeneration(generation, true);
        continue;
      }
      if (result.status != 200) return std::nullopt;
      return result;
    } catch (...) {
      if (generation != 0) InvalidateCoreIfGeneration(generation, true);
    }
  }
  return std::nullopt;
}

CoreIPCBridge::Session CoreIPCBridge::EnsureSession() {
  if (stopping_) throw std::runtime_error("core unavailable");
  auto hello_expiry = [](CoreIPCBridge::HttpResult const& hello) -> double {
    if (hello.status != 200 || hello.session.empty()) throw std::runtime_error("core unavailable");
    auto envelope = winrt::Windows::Data::Json::JsonObject::Parse(Utf8ToWide(hello.body));
    auto session = envelope.GetNamedObject(L"session", nullptr);
    auto expires_in = session ? session.GetNamedNumber(L"expires_in", 0) : 0;
    if (!envelope.GetNamedBoolean(L"ok", false) || expires_in <= 0 || expires_in > 86400) {
      throw std::runtime_error("core unavailable");
    }
    return expires_in;
  };
  std::vector<void*> retired_processes;
  std::vector<std::wstring> retired_directories;
  std::vector<void*> failed_processes;
  std::vector<std::wstring> failed_directories;
  bool hello_registered = false;
  std::unique_lock lock(mutex_);
  while (establishing_session_) {
    session_condition_.wait(lock);
    if (endpoint_ && !session_token_.empty() &&
        static_cast<LONG>(session_expires_at_tick_ - GetTickCount()) > 15000) {
      return {*endpoint_, session_token_, core_generation_};
    }
    // A completed attempt that recorded a failure answers with it: this
    // waiter used to clear the record and start a second Core over the first
    // one's failure, so the reason the call failed never reached anyone.
    // Clearing it as it is taken means the next caller starts a fresh attempt
    // instead of reading the same failure forever.
    if (session_error_) {
      auto failure = session_error_;
      session_error_ = nullptr;
      lock.unlock();
      std::rethrow_exception(failure);
    }
  }
  if (endpoint_ && !session_token_.empty() &&
      static_cast<LONG>(session_expires_at_tick_ - GetTickCount()) > 15000) {
    return {*endpoint_, session_token_, core_generation_};
  }
  if (endpoint_ && !session_token_.empty()) {
    Endpoint renewal_endpoint = *endpoint_;
    std::wstring renewal_token = session_token_;
    const unsigned long renewal_generation = core_generation_;
    establishing_session_ = true;
    session_error_ = nullptr;
    lock.unlock();
    try {
      auto hello = Request(renewal_endpoint, L"hello", L"POST", "", renewal_token);
      auto expires_in = hello_expiry(hello);
      lock.lock();
      if (core_generation_ != renewal_generation || !endpoint_) {
        establishing_session_ = false;
        session_error_ = std::make_exception_ptr(std::runtime_error("core unavailable"));
        session_condition_.notify_all();
        lock.unlock();
        throw std::runtime_error("core unavailable");
      }
      session_token_ = hello.session;
      session_expires_at_tick_ = GetTickCount() + static_cast<unsigned long>(expires_in * 1000);
      establishing_session_ = false;
      session_error_ = nullptr;
      session_condition_.notify_all();
      return {renewal_endpoint, session_token_, core_generation_};
    } catch (...) {
      if (!lock.owns_lock()) lock.lock();
      if (core_generation_ == renewal_generation) {
        TakeCoreLocked(retired_processes, retired_directories, true);
      }
      establishing_session_ = false;
      session_error_ = nullptr;
      session_condition_.notify_all();
      lock.unlock();
      for (size_t index = 0; index < retired_processes.size(); ++index) {
        StopCoreProcess(static_cast<HANDLE>(retired_processes[index]), retired_directories[index]);
      }
      throw;
    }
  }
  establishing_session_ = true;
  session_error_ = nullptr;
  TakeCoreLocked(retired_processes, retired_directories, true);
  const unsigned long attempt_generation = core_generation_;
  lock.unlock();
  for (size_t index = 0; index < retired_processes.size(); ++index) {
    StopCoreProcess(static_cast<HANDLE>(retired_processes[index]), retired_directories[index]);
  }
  lock.lock();

  Endpoint endpoint;
  try {
    endpoint = StartCoreLocked();
    hello_registered = true;
  } catch (std::exception const& error) {
    establishing_session_ = false;
    session_error_ = std::current_exception();
    session_condition_.notify_all();
    lock.unlock();
    throw;
  }
  lock.unlock();

  try {
    auto hello = Request(endpoint, L"hello", L"POST", "", endpoint.bootstrap_token);
    auto expires_in = hello_expiry(hello);
    lock.lock();
    if (core_generation_ != attempt_generation) {
      establishing_session_ = false;
      session_error_ = std::make_exception_ptr(std::runtime_error("core unavailable"));
      session_condition_.notify_all();
      lock.unlock();
      throw std::runtime_error("core unavailable");
    }
    endpoint_ = endpoint;
    session_token_ = hello.session;
    session_expires_at_tick_ = GetTickCount() + static_cast<unsigned long>(expires_in * 1000);
    establishing_session_ = false;
    session_error_ = nullptr;
    session_condition_.notify_all();
    poll_condition_.notify_one();
    return {endpoint, session_token_, core_generation_};
  } catch (...) {
    if (!lock.owns_lock()) lock.lock();
    if (hello_registered && core_generation_ == attempt_generation) {
      TakeCoreLocked(failed_processes, failed_directories, true);
    }
    establishing_session_ = false;
    session_error_ = std::current_exception();
    session_condition_.notify_all();
    lock.unlock();
    for (size_t index = 0; index < failed_processes.size(); ++index) {
      StopCoreProcess(static_cast<HANDLE>(failed_processes[index]), failed_directories[index]);
    }
    throw;
  }
}

CoreIPCBridge::Endpoint CoreIPCBridge::StartCoreLocked() {
  if (endpoint_) return *endpoint_;
  std::wstring directory = PrivateRuntimeDirectory();
  std::wstring descriptor = directory + L"\\endpoint.json";
  std::wstring core_directory = ExecutableDirectory() + L"\\Core";
  std::wstring python = Environment(L"YOUNG_ROUTER_CORE_PYTHON");
  if (python.empty()) {
    python = PackagePythonRuntime(core_directory, core_directory + L"\\runtime\\bin\\python.exe");
  }
  if (!IsExecutableFile(python) || !HasRequiredCoreFiles(core_directory)) {
    RemoveDirectoryW(directory.c_str());
    throw std::runtime_error("core unavailable");
  }
  std::wstring command = Quote(python) + L" -m young_router.core --endpoint-file " + Quote(descriptor) +
      L" --parent-pid " + std::to_wstring(GetCurrentProcessId());
  std::wstring metadata = CoreMetadataPath();
  if (!metadata.empty()) {
    command += L" --metadata " + Quote(metadata);
  }
  std::vector<wchar_t> mutable_command(command.begin(), command.end());
  mutable_command.push_back(L'\0');

  STARTUPINFOW startup{};
  startup.cb = sizeof(startup);
  PROCESS_INFORMATION process{};
  // The copied runtime owns its DLLs and stdlib. Point Python at that writable
  // cache so imports never resolve native extensions from WindowsApps.
  std::wstring python_home = core_directory + L"\\runtime\\bin";
  auto python_separator = python.find_last_of(L"\\/");
  if (python_separator != std::wstring::npos && python.find(L"\\WindowsApps\\") == std::wstring::npos) {
    python_home = python.substr(0, python_separator);
  }
  HANDLE parent_handle = nullptr;
  if (!DuplicateHandle(GetCurrentProcess(), GetCurrentProcess(), GetCurrentProcess(), &parent_handle,
      SYNCHRONIZE, TRUE, 0)) {
    RemoveDirectoryW(directory.c_str());
    throw std::runtime_error("core unavailable");
  }
  std::vector<wchar_t> environment = ChildEnvironment(core_directory, python_home, parent_handle);
  BOOL created = CreateProcessW(nullptr, mutable_command.data(), nullptr, nullptr, TRUE,
      CREATE_NO_WINDOW | CREATE_UNICODE_ENVIRONMENT,
      environment.data(), core_directory.c_str(), &startup, &process);
  CloseHandle(parent_handle);
  if (!created) {
    RemoveDirectoryW(directory.c_str());
    throw std::runtime_error("core unavailable");
  }
  CloseHandle(process.hThread);

  // Ten seconds, the same budget the macOS bridge gives the same descriptor:
  // a first start on a slow disk has to import the whole Python runtime before
  // Core can publish its endpoint, and five seconds killed a healthy start.
  for (int attempt = 0; attempt < 200; ++attempt) {
    std::string text = ReadSmallFile(descriptor);
    if (!text.empty()) {
      try {
        auto raw = winrt::Windows::Data::Json::JsonObject::Parse(Utf8ToWide(text));
        std::wstring kind = raw.GetNamedString(L"kind", L"").c_str();
        std::wstring address = raw.GetNamedString(L"address", L"").c_str();
        double port = raw.GetNamedNumber(L"port", 0);
        std::wstring bootstrap = raw.GetNamedString(L"bootstrap_token", L"").c_str();
        if (kind == L"loopback" && (address == L"127.0.0.1" || address == L"localhost") && port > 0 && port <= 65535 && !bootstrap.empty()) {
          if (process_handle_) {
            retired_process_handles_.push_back(process_handle_);
            retired_runtime_directories_.push_back(std::move(runtime_directory_));
          }
          process_handle_ = process.hProcess;
          runtime_directory_ = directory;
          return Endpoint{address, static_cast<unsigned short>(port), bootstrap};
        }
      } catch (...) {
      }
    }
    Sleep(50);
  }
  StopCoreProcess(process.hProcess, directory);
  throw std::runtime_error("core unavailable");
}

CoreIPCBridge::HttpResult CoreIPCBridge::Request(
    Endpoint const& endpoint,
    std::wstring const& route,
    std::wstring const& method,
    std::string const& body,
    std::wstring const& token,
    int receive_timeout_ms) {
  // Only the request handle is per request; the session and the connection to
  // this Core are reused.  The shared_ptr keeps both handles open until this
  // request returns, even when a Core replacement drops the cache meanwhile.
  std::shared_ptr<Transport> transport = SharedTransport(endpoint);
  std::wstring target = L"/ipc" + (route.empty() ? L"" : L"/" + route);
  // WinHTTP documents that WinHttpOpenRequest may be called concurrently on one
  // connection handle, creating separate requests tied to it.
  WinHttpHandle request{WinHttpOpenRequest(transport->connection.get(), method.c_str(), target.c_str(), nullptr, WINHTTP_NO_REFERER, WINHTTP_DEFAULT_ACCEPT_TYPES, 0)};
  if (!request) throw std::runtime_error("core unavailable");
  // Native IPC authenticates with a bearer token. A saved WinHTTP cookie can
  // conflict with the credential used to open or renew that session.
  DWORD disabled_features = WINHTTP_DISABLE_COOKIES;
  if (!WinHttpSetOption(request.get(), WINHTTP_OPTION_DISABLE_FEATURE, &disabled_features, sizeof(disabled_features))) {
    throw std::runtime_error("core unavailable");
  }
  // No longer the session's timeouts: with the session cached, a receive bound
  // set for one request would bound every other request on it, so a 900 s probe
  // and a 30 s long poll would keep lowering each other's wait.  This handle
  // belongs to this request alone, and WinHttpSetTimeouts is documented to take
  // the handle WinHttpOpenRequest returned.  (WinHTTP's own receive default is
  // 60 s, which is why an ordinary request has always stated its bound.)
  WinHttpSetTimeouts(request.get(), 5000, 5000, 5000, receive_timeout_ms);
  std::wstring headers = L"Authorization: Bearer " + token + L"\r\nContent-Type: application/json\r\n";
  BOOL sent = WinHttpSendRequest(request.get(), headers.c_str(), static_cast<DWORD>(-1L),
      body.empty() ? WINHTTP_NO_REQUEST_DATA : const_cast<char*>(body.data()), static_cast<DWORD>(body.size()), static_cast<DWORD>(body.size()), 0);
  if (!sent || !WinHttpReceiveResponse(request.get(), nullptr)) throw std::runtime_error("core unavailable");
  HttpResult result;
  DWORD status_size = sizeof(result.status);
  if (!WinHttpQueryHeaders(request.get(), WINHTTP_QUERY_STATUS_CODE | WINHTTP_QUERY_FLAG_NUMBER, WINHTTP_HEADER_NAME_BY_INDEX, &result.status, &status_size, WINHTTP_NO_HEADER_INDEX)) {
    throw std::runtime_error("core unavailable");
  }
  DWORD session_size = 0;
  WinHttpQueryHeaders(request.get(), WINHTTP_QUERY_CUSTOM, L"X-LiteLLM-Core-Session", nullptr, &session_size, WINHTTP_NO_HEADER_INDEX);
  if (GetLastError() == ERROR_INSUFFICIENT_BUFFER && session_size > sizeof(wchar_t)) {
    std::wstring value(session_size / sizeof(wchar_t), L'\0');
    if (WinHttpQueryHeaders(request.get(), WINHTTP_QUERY_CUSTOM, L"X-LiteLLM-Core-Session", value.data(), &session_size, WINHTTP_NO_HEADER_INDEX)) {
      value.resize(wcslen(value.c_str()));
      result.session = value;
    }
  }
  for (;;) {
    DWORD available = 0;
    if (!WinHttpQueryDataAvailable(request.get(), &available)) throw std::runtime_error("core unavailable");
    if (available == 0) break;
    if (result.body.size() + available > kMaxIpcMessageBytes) throw std::runtime_error("core unavailable");
    size_t offset = result.body.size();
    result.body.resize(offset + available);
    DWORD read = 0;
    if (!WinHttpReadData(request.get(), result.body.data() + offset, available, &read)) throw std::runtime_error("core unavailable");
    result.body.resize(offset + read);
  }
  return result;
}

std::shared_ptr<CoreIPCBridge::Transport> CoreIPCBridge::SharedTransport(Endpoint const& endpoint) {
  std::lock_guard guard(transport_mutex_);
  if (transport_ && transport_->address == endpoint.address && transport_->port == endpoint.port) {
    return transport_;
  }
  // Another address or port is another Core: these handles belong to the process
  // that answered them, so they are dropped rather than reused.  A request that
  // still holds one keeps its handles open until it returns.
  transport_.reset();
  auto transport = std::make_shared<Transport>();
  transport->session.reset(WinHttpOpen(L"YoungRouterCore/1", WINHTTP_ACCESS_TYPE_NO_PROXY, WINHTTP_NO_PROXY_NAME, WINHTTP_NO_PROXY_BYPASS, 0));
  if (!transport->session) throw std::runtime_error("core unavailable");
  // The session carries the ordinary request's bounds.  The 30 s receive bound
  // is what keeps a 20 s long poll's `event: null` heartbeat from being read as
  // a dead Core; a request that needs a longer one states it on its own handle
  // (see Request).
  WinHttpSetTimeouts(transport->session.get(), 5000, 5000, 5000, 30000);
  transport->connection.reset(WinHttpConnect(transport->session.get(), endpoint.address.c_str(), endpoint.port, 0));
  if (!transport->connection) throw std::runtime_error("core unavailable");
  transport->address = endpoint.address;
  transport->port = endpoint.port;
  transport_ = transport;
  return transport_;
}

void CoreIPCBridge::DiscardTransports() {
  // Resetting under the mutex only ever closes an idle session and connection:
  // a request in flight holds its own reference, so WinHttpCloseHandle runs
  // after it returns (Transport destroys the connection before the session).
  std::lock_guard guard(transport_mutex_);
  transport_.reset();
}

void CoreIPCBridge::StartPolling(
    std::string const& request,
    std::string const& response,
    unsigned long generation) {
  auto subscription = ReadSubscriptionId(response);
  std::lock_guard guard(mutex_);
  if (stopping_) return;
  if (core_generation_ == generation) {
    if (subscription_id_ != subscription) {
      subscription_needs_snapshot_ = !subscription_request_.empty();
      subscription_id_ = std::move(subscription);
    }
    subscription_request_ = request;
  } else if (subscription_request_.empty()) {
    // The first successful subscribe may come from a Core already replaced
    // by another request. Keep its topics and recover against the live Core.
    subscription_request_ = request;
  }
  if (!poll_thread_.joinable()) poll_thread_ = std::thread([this] { PollEvents(); });
  poll_condition_.notify_one();
}

void CoreIPCBridge::PollEvents() {
  // One worker owns all recovery and event delivery. Foreground calls can
  // change the active subscription while it is reading, never its thread.
  for (;;) {
    Session active;
    std::string subscription;
    std::string subscribe_request;
    bool needs_snapshot = false;
    {
      std::unique_lock lock(mutex_);
      poll_condition_.wait(lock, [&] {
        return stopping_ || (endpoint_ && !session_token_.empty() && !subscription_request_.empty());
      });
      if (stopping_) return;
      active = {*endpoint_, session_token_, core_generation_};
      subscription = subscription_id_;
      if (subscription.empty()) subscribe_request = subscription_request_;
      needs_snapshot = subscription_needs_snapshot_;
    }
    // Consult only with mutex_ held. The subscription also changes without a
    // Core replacement, so matching the process generation alone is unsafe.
    auto current = [&] {
      return !stopping_ && core_generation_ == active.generation && subscription_id_ == subscription;
    };
    try {
      HttpResult result;
      if (subscription.empty()) {
        result = Request(active.endpoint, L"", L"POST", subscribe_request, active.token);
      } else if (needs_snapshot) {
        // Open the queue before the snapshot so changes during the read are
        // queued, then publish the full state before reading any patch.
        result = Request(active.endpoint, L"", L"POST", kSubscriptionSnapshotRequest, active.token);
      } else {
        auto route = L"events?subscription_id=" + Utf8ToWide(subscription) + L"&timeout=20";
        result = Request(active.endpoint, route, L"GET", "", active.token);
      }
      if (IsSessionFailure(result.status)) {
        InvalidateCoreIfGeneration(active.generation, true, &subscription);
        continue;
      }
      if (result.status == 410 && !subscription.empty() && !needs_snapshot) {
        std::lock_guard guard(mutex_);
        if (current()) subscription_id_.clear();
        continue;
      }
      if (result.status != 200) throw std::runtime_error("Core event request failed");
      if (subscription.empty()) {
        auto replacement = ReadSubscriptionId(result.body);
        std::lock_guard guard(mutex_);
        if (current()) {
          subscription_id_ = std::move(replacement);
          subscription_needs_snapshot_ = true;
        }
        continue;
      }
      auto text = needs_snapshot ? ReadSubscriptionSnapshot(result.body) : ReadPolledEvent(result.body);
      if (text.empty()) continue;
      std::lock_guard guard(mutex_);
      if (!current()) continue;
      for (auto const& entry : event_handlers_) entry.second(text);
      subscription_needs_snapshot_ = false;
    } catch (...) {
      std::unique_lock lock(mutex_);
      if (!current()) continue;
      // A read may have dequeued an event before its reply was lost. Keep the
      // live subscription and refresh the state before consuming more patches.
      if (!subscription.empty()) subscription_needs_snapshot_ = true;
      poll_condition_.wait_for(lock, std::chrono::seconds(1), [&] { return !current(); });
    }
  }
}

void CoreIPCBridge::Stop() {
  std::optional<Endpoint> shutdown_endpoint;
  std::wstring shutdown_token;
  {
    std::lock_guard guard(mutex_);
    if (stopping_.exchange(true)) return;
    shutdown_endpoint = endpoint_;
    shutdown_token = session_token_;
    poll_condition_.notify_one();
  }
  // Stop the managed LiteLLM service through the authenticated host route
  // before reaping Core. Direct process termination remains the final fallback.
  if (shutdown_endpoint && !shutdown_token.empty()) {
    try {
      Request(*shutdown_endpoint, L"host/shutdown", L"POST", "{}", shutdown_token, 4000);
    } catch (...) {
    }
  }
  InvalidateCore(false);
  if (poll_thread_.joinable()) poll_thread_.join();
}

bool CoreIPCBridge::IsSessionFailure(unsigned long status) noexcept {
  return status == 401 || status == 403;
}

void CoreIPCBridge::InvalidateCore(bool preserve_subscription) {
  std::vector<void*> processes;
  std::vector<std::wstring> directories;
  {
    std::lock_guard guard(mutex_);
    TakeCoreLocked(processes, directories, preserve_subscription);
  }
  for (size_t index = 0; index < processes.size(); ++index) {
    StopCoreProcess(static_cast<HANDLE>(processes[index]), directories[index]);
  }
}

void CoreIPCBridge::InvalidateCoreIfGeneration(
    unsigned long generation,
    bool preserve_subscription,
    std::string const* subscription) {
  std::vector<void*> processes;
  std::vector<std::wstring> directories;
  {
    std::lock_guard guard(mutex_);
    if (core_generation_ != generation ||
        (subscription && (stopping_ || subscription_id_ != *subscription))) return;
    TakeCoreLocked(processes, directories, preserve_subscription);
  }
  for (size_t index = 0; index < processes.size(); ++index) {
    StopCoreProcess(static_cast<HANDLE>(processes[index]), directories[index]);
  }
}

void CoreIPCBridge::InvalidateCoreLocked(bool preserve_subscription) {
  endpoint_.reset();
  session_token_.clear();
  session_expires_at_tick_ = 0;
  subscription_id_.clear();
  subscription_needs_snapshot_ = false;
  // Every Core teardown lands here, so this is where the pooled connection to
  // the old process goes: a fresh Core answers on its own endpoint, and a stale
  // connection must not be reused against it.
  DiscardTransports();
  if (!preserve_subscription) {
    subscription_request_.clear();
    // A full teardown drops every window's event handler: the class keeps one
    // handler per React root, so clearing the map is what releases them all.
    event_handlers_.clear();
  }
  ++core_generation_;
}

void CoreIPCBridge::TakeCoreLocked(
    std::vector<void*>& processes,
    std::vector<std::wstring>& directories,
    bool preserve_subscription) {
  processes = std::move(retired_process_handles_);
  directories = std::move(retired_runtime_directories_);
  retired_process_handles_.clear();
  retired_runtime_directories_.clear();
  if (process_handle_) {
    processes.push_back(process_handle_);
    directories.push_back(std::move(runtime_directory_));
  }
  process_handle_ = nullptr;
  runtime_directory_.clear();
  InvalidateCoreLocked(preserve_subscription);
}

}  // namespace YoungRouter
