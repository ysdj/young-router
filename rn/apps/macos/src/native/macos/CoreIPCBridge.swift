import Darwin
import Foundation

/// Private native client for the Python Core. Only versioned response/event
/// JSON crosses into React; endpoint descriptors, credentials, and selected
/// file URLs stay inside this host process.
@objc(CoreIPCBridge)
@objcMembers public final class CoreIPCBridge: NSObject {
    public static let shared = CoreIPCBridge()

    struct SecretCapability {
        let token: String
        let present: Bool
    }

    struct SecretStageResult {
        let revision: Int
        let present: Bool
    }

    struct SecretReadCapability {
        let token: String
    }

    private struct Endpoint {
        let address: String
        let port: Int
        let bootstrapToken: String

        var baseURL: URL? { URL(string: "http://\(address):\(port)/ipc") }
    }

    private enum BridgeError: Error {
        case unavailable
        case authentication
        case invalidResponse
    }

    enum SecretReadError: Error {
        case rateLimited
        case verificationRequired
    }

    private func checkSecretReadError(_ data: Data, status: Int) throws {
        guard status != 200,
              let body = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let error = body["error"] as? [String: Any] else { return }
        switch error["code"] as? String {
        case "relay_rate_limited": throw SecretReadError.rateLimited
        case "relay_verification_required": throw SecretReadError.verificationRequired
        default: return
        }
    }

    private let lock = NSLock()
    // Serializes the whole "replace Core" path.  It is separate from `lock`
    // because starting a Core waits for a process: holding `lock` there would
    // stop even a session-renewal write-back.  Nothing takes `lock` before
    // asking for this one, so the two cannot deadlock.
    private let startLock = NSLock()
    private let stoppingLock = NSLock()
    private static let relayLoginTimeout: TimeInterval = 60
    private static let coreShutdownTimeout: TimeInterval = 4
    // Core publishes IPC before starting the managed proxy, so host startup
    // only waits for the local control endpoint rather than proxy health.
    private static let coreStartupTimeout: TimeInterval = 10
    // How long a Core gets to answer the one question that decides whether it
    // is replaced: renewing the session it minted.  A loopback IPC answer is
    // milliseconds; this bound is what keeps one failed request from throwing
    // away a process that is still doing the work the app asked for.
    private static let coreLivenessTimeout: TimeInterval = 2
    private var endpoint: Endpoint?
    private var sessionToken: String?
    private var sessionExpiresAt: Date?
    private var process: Process?
    private var coreDirectory: URL?
    // Every React root (the primary host and each route window) observes Core
    // itself. One shared subscription serves them all, but a single handler
    // slot would deliver every event to whichever root registered last and
    // leave the other windows' snapshots frozen behind Core's shared revision.
    private var eventHandlers: [Int: (String) -> Void] = [:]
    private var nextEventHandlerToken = 0
    private var subscriptionID: String?
    private var subscriptionRequest: String?
    private var recoveryScheduled = false
    private var pollCancelled = false
    private var stopping = false
    private var generation = 0

    private override init() { super.init() }

    private func isStopping() -> Bool {
        stoppingLock.lock()
        defer { stoppingLock.unlock() }
        return stopping
    }

    private func beginStopping() -> Bool {
        stoppingLock.lock()
        defer { stoppingLock.unlock() }
        guard !stopping else { return false }
        stopping = true
        return true
    }

    /// Start the complete Core/proxy unit while the React bundle is loading.
    /// Failure remains visible to the menu so the user can inspect or retry.
    public func warm() {
        DispatchQueue.global(qos: .userInitiated).async {
            _ = try? self.ensureSession()
        }
    }

    /// Register one observer for Core events. Each native leaf passes a token
    /// back so its module can detach when the window stops listening. The
    /// observer enqueues delivery without calling back into the bridge.
    func addEventHandler(_ handler: @escaping (String) -> Void) -> Int {
        lock.lock()
        defer { lock.unlock() }
        nextEventHandlerToken += 1
        eventHandlers[nextEventHandlerToken] = handler
        return nextEventHandlerToken
    }

    func removeEventHandler(_ token: Int) {
        lock.lock()
        eventHandlers.removeValue(forKey: token)
        lock.unlock()
    }

    func send(_ request: String, recoveringSubscription: Bool = false, completion: @escaping (Result<String, Error>) -> Void) {
        DispatchQueue.global(qos: .userInitiated).async {
            do {
                guard !self.isStopping() else { throw BridgeError.unavailable }
                guard let data = request.data(using: .utf8),
                      let metadata = self.requestMetadata(data) else { throw BridgeError.invalidResponse }
                let (body, _, requestGeneration, restarted) = try self.performCoreRequest(
                    route: "",
                    method: "POST",
                    body: data,
                    timeoutInterval: Self.responseTimeoutInterval(for: metadata.method, request: data)
                )
                guard self.isValidResponseEnvelope(body, requestID: metadata.requestID),
                      let text = String(data: body, encoding: .utf8) else {
                    _ = self.resetCore(expectedGeneration: requestGeneration)
                    self.scheduleSubscriptionRecovery()
                    throw BridgeError.invalidResponse
                }
                self.startPollingIfSubscription(in: text, request: request, method: metadata.method, generation: requestGeneration, recovering: recoveringSubscription)
                if restarted && metadata.method != "subscribe" { self.scheduleSubscriptionRecovery() }
                completion(.success(text))
            } catch {
                completion(.failure(BridgeError.unavailable))
            }
        }
    }

    /// Native AppKit windows use the same versioned IPC envelope as React.
    /// Keeping the helper here preserves one authenticated Core session and
    /// prevents settings logic from being duplicated in the presentation layer.
    @nonobjc func call(
        method: String,
        params: [String: Any],
        completion: @escaping (Result<[String: Any], Error>) -> Void
    ) {
        let requestID = "native-\(UUID().uuidString.lowercased())"
        let envelope: [String: Any] = [
            "protocol_version": 1,
            "request_id": requestID,
            "method": method,
            "params": params,
        ]
        guard let data = try? JSONSerialization.data(withJSONObject: envelope, options: []),
              let request = String(data: data, encoding: .utf8) else {
            completion(.failure(BridgeError.invalidResponse))
            return
        }
        send(request) { result in
            switch result {
            case .failure(let error):
                completion(.failure(error))
            case .success(let response):
                guard let data = response.data(using: .utf8),
                      let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                      object["protocol_version"] as? Int == 1,
                      object["request_id"] as? String == requestID,
                      object["ok"] as? Bool == true,
                      let payload = object["result"] as? [String: Any] else {
                    completion(.failure(BridgeError.invalidResponse))
                    return
                }
                completion(.success(payload))
            }
        }
    }

    /// File capability exchange is asynchronous: the native file panel must
    /// never wait on Core or a remote filesystem while AppKit is processing
    /// window events.
    func registerFileCapability(
        _ url: URL,
        purpose: String,
        completion: @escaping (String?) -> Void
    ) {
        guard ["import", "export"].contains(purpose) else {
            DispatchQueue.main.async { completion(nil) }
            return
        }
        DispatchQueue.global(qos: .userInitiated).async {
            let token: String?
            do {
                let body = try JSONSerialization.data(withJSONObject: ["purpose": purpose, "path": url.path], options: [])
                let (data, response, _, restarted) = try self.performCoreRequest(route: "host/file-capability", method: "POST", body: body)
                if restarted { self.scheduleSubscriptionRecovery() }
                if response.statusCode == 200,
                   let object = try JSONSerialization.jsonObject(with: data) as? [String: Any],
                   object["protocol_version"] as? Int == 1,
                   let value = object["token"] as? String,
                   !value.isEmpty {
                    token = value
                } else {
                    token = nil
                }
            } catch {
                token = nil
            }
            DispatchQueue.main.async { completion(token) }
        }
    }

    struct RelayLoginResult {
        let revision: Int
        let username: String
    }

    struct RelaySessionRestoreResult {
        let revision: Int
        let loginStatus: String
        let username: String
    }

    /// Sends browser credentials only over the authenticated native/Core host
    /// route. The returned value is deliberately limited to public metadata.
    func acceptRelayLogin(
        accountID: String,
        type: String,
        label: String,
        origin: String,
        username: String,
        cookie: String?,
        accessToken: String?,
        refreshToken: String?,
        password: String? = nil,
        userID: String? = nil,
        stationID: String? = nil,
        stationName: String? = nil,
        stationType: String? = nil,
        stationOrigin: String? = nil,
        rememberPassword: Bool? = nil,
        autoGrouping: Bool? = nil,
        pendingAccount: Bool = false
    ) throws -> RelayLoginResult {
        var payload: [String: Any] = [
            "account_id": accountID,
            "type": type,
            "label": label,
            "origin": origin,
            "username": username,
        ]
        if let cookie, !cookie.isEmpty { payload["cookie"] = cookie }
        if let accessToken, !accessToken.isEmpty { payload["access_token"] = accessToken }
        if let refreshToken, !refreshToken.isEmpty { payload["refresh_token"] = refreshToken }
        if let password, !password.isEmpty { payload["password"] = password }
        // The station's own account id, which a New API fork requires beside the
        // session cookie.  Dashes and spaces are not ids: the fork parses this
        // header as a decimal integer, so a non-numeric value is dropped here
        // rather than sent to be rejected.
        if let userID, !userID.isEmpty, userID.utf8.count <= 32, userID.allSatisfy({ $0.isNumber }) {
            payload["user_id"] = userID
        }
        if let stationID, !stationID.isEmpty { payload["station_id"] = stationID }
        if let stationName, !stationName.isEmpty { payload["station_name"] = stationName }
        if let stationType, !stationType.isEmpty { payload["station_type"] = stationType }
        if let stationOrigin, !stationOrigin.isEmpty { payload["station_origin"] = stationOrigin }
        if let rememberPassword { payload["remember_password"] = rememberPassword }
        if let autoGrouping { payload["auto_grouping"] = autoGrouping }
        if pendingAccount { payload["pending_account"] = true }
        guard let body = try? JSONSerialization.data(withJSONObject: payload, options: []),
              body.count <= 96 * 1024 else { throw BridgeError.invalidResponse }
        let (data, response, _, restarted) = try performCoreRequest(
            route: "host/relay/login",
            method: "POST",
            body: body,
            timeoutInterval: Self.relayLoginTimeout
        )
        if restarted { scheduleSubscriptionRecovery() }
        guard response.statusCode == 200,
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              Set(object.keys) == Set(["protocol_version", "revision", "login_status", "username"]),
              object["protocol_version"] as? Int == 1,
              object["login_status"] as? String == "signed_in",
              let revision = object["revision"] as? NSNumber,
              revision.doubleValue.rounded(.towardZero) == revision.doubleValue,
              revision.intValue >= 0,
              let safeUsername = object["username"] as? String,
              !safeUsername.isEmpty,
              safeUsername.utf8.count <= 320 else { throw BridgeError.invalidResponse }
        return RelayLoginResult(revision: revision.intValue, username: safeUsername)
    }

    /// Reattaches an already verified native credential-store session after a
    /// Core restart. This route intentionally does not fetch relay API keys
    /// or touch the staged provider/model configuration.
    func restoreRelaySession(
        accountID: String,
        type: String,
        label: String,
        origin: String,
        loginStatus: String,
        username: String? = nil,
        cookie: String? = nil,
        accessToken: String? = nil,
        refreshToken: String? = nil,
        userID: String? = nil,
        quota: Double? = nil
    ) throws -> RelaySessionRestoreResult {
        guard ["unknown", "signed_in", "signed_out", "expired"].contains(loginStatus),
              accountID.utf8.count <= 96,
              type == "newapi" || type == "sub2api",
              !label.isEmpty, label.utf8.count <= 160,
              !origin.isEmpty, origin.utf8.count <= 2_048,
              (username?.utf8.count ?? 0) <= 320,
              (cookie?.utf8.count ?? 0) <= 32_768,
              (accessToken?.utf8.count ?? 0) <= 32_768,
              (refreshToken?.utf8.count ?? 0) <= 32_768,
              (userID?.utf8.count ?? 0) <= 32,
              userID?.allSatisfy({ $0.isNumber }) ?? true,
              quota?.isFinite ?? true,
              loginStatus != "signed_in" || (!(username?.isEmpty ?? true) && (!(cookie?.isEmpty ?? true) || !(accessToken?.isEmpty ?? true))),
              loginStatus == "signed_in" || ((cookie?.isEmpty ?? true) && (accessToken?.isEmpty ?? true) && (refreshToken?.isEmpty ?? true)) else {
            throw BridgeError.invalidResponse
        }
        var payload: [String: Any] = [
            "account_id": accountID,
            "type": type,
            "label": label,
            "origin": origin,
            "login_status": loginStatus,
        ]
        if let username, !username.isEmpty { payload["username"] = username }
        if let cookie, !cookie.isEmpty { payload["cookie"] = cookie }
        if let accessToken, !accessToken.isEmpty { payload["access_token"] = accessToken }
        if let refreshToken, !refreshToken.isEmpty { payload["refresh_token"] = refreshToken }
        if let userID, !userID.isEmpty { payload["user_id"] = userID }
        // The profile quota the probe read, as the station reported it: Core owns
        // the display unit that turns it into money, so nothing here has to be.
        if let quota, quota.isFinite { payload["quota"] = quota }
        guard let body = try? JSONSerialization.data(withJSONObject: payload, options: []),
              body.count <= 96 * 1024 else { throw BridgeError.invalidResponse }
        let (data, response, _, restarted) = try performCoreRequest(
            route: "host/relay/restore",
            method: "POST",
            body: body,
            timeoutInterval: Self.relayLoginTimeout
        )
        if restarted { scheduleSubscriptionRecovery() }
        guard response.statusCode == 200,
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              Set(object.keys) == Set(["protocol_version", "revision", "login_status", "username"]),
              object["protocol_version"] as? Int == 1,
              let restoredStatus = object["login_status"] as? String,
              ["signed_in", "signed_out", "expired"].contains(restoredStatus),
              let revision = object["revision"] as? NSNumber,
              revision.doubleValue.rounded(.towardZero) == revision.doubleValue,
              revision.intValue >= 0,
              let safeUsername = object["username"] as? String,
              safeUsername.utf8.count <= 320 else { throw BridgeError.invalidResponse }
        return RelaySessionRestoreResult(
            revision: revision.intValue,
            loginStatus: restoredStatus,
            username: safeUsername
        )
    }

    @nonobjc func createSecretCapability(
        domain: String,
        field: String,
        target: String?,
        purpose: String
    ) throws -> SecretCapability {
        var payload: [String: Any] = ["domain": domain, "field": field, "purpose": purpose]
        if let target, !target.isEmpty { payload["target"] = target }
        guard domain.utf8.count <= 64,
              field.utf8.count <= 64,
              (target?.utf8.count ?? 0) <= 256,
              purpose.utf8.count <= 128,
              let body = try? JSONSerialization.data(withJSONObject: payload, options: []) else {
            throw BridgeError.invalidResponse
        }
        let (data, response, _, restarted) = try performCoreRequest(
            route: "host/secret/capability",
            method: "POST",
            body: body
        )
        if restarted { scheduleSubscriptionRecovery() }
        try checkSecretReadError(data, status: response.statusCode)
        guard response.statusCode == 200,
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              Set(object.keys) == Set(["protocol_version", "secret_token", "revision", "present"]),
              object["protocol_version"] as? Int == 1,
              let token = object["secret_token"] as? String,
              !token.isEmpty,
              token.utf8.count <= 256,
              object["revision"] is NSNumber,
              let present = object["present"] as? Bool else {
            throw BridgeError.invalidResponse
        }
        return SecretCapability(token: token, present: present)
    }

    @nonobjc func stageSecret(_ secretToken: String, value: String?, clear: Bool) throws -> SecretStageResult {
        guard !secretToken.isEmpty,
              secretToken.utf8.count <= 256,
              clear || value != nil,
              (value?.utf8.count ?? 0) <= 16_384 else { throw BridgeError.invalidResponse }
        let payload: [String: Any] = clear
            ? ["secret_token": secretToken, "clear": true]
            : ["secret_token": secretToken, "value": value ?? ""]
        guard let body = try? JSONSerialization.data(withJSONObject: payload, options: []) else {
            throw BridgeError.invalidResponse
        }
        let (data, response, requestGeneration, restarted) = try performCoreRequest(
            route: "host/secret/stage",
            method: "POST",
            body: body
        )
        if restarted { scheduleSubscriptionRecovery() }
        guard response.statusCode == 200,
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              Set(object.keys) == Set(["protocol_version", "revision", "present"]),
              object["protocol_version"] as? Int == 1,
              let revision = object["revision"] as? NSNumber,
              revision.doubleValue.rounded(.towardZero) == revision.doubleValue,
              revision.intValue >= 0,
              let present = object["present"] as? Bool else {
            throw BridgeError.invalidResponse
        }
        return SecretStageResult(revision: revision.intValue, present: present)
    }

    /// Plaintext credentials remain session-bound, expire quickly, and are
    /// consumed before the value is returned to this native host.
    @nonobjc func createSecretReadCapability(
        domain: String,
        field: String,
        target: String?
    ) throws -> SecretReadCapability {
        guard !domain.isEmpty,
              domain.utf8.count <= 64,
              !field.isEmpty,
              field.utf8.count <= 128,
              (target?.utf8.count ?? 0) <= 256 else {
            throw BridgeError.invalidResponse
        }
        // The Core route has a strict three-field envelope.  Keep the
        // target key present even for domain-level secrets; JSON null is the
        // explicit representation of a missing target.
        var payload: [String: Any] = ["domain": domain, "field": field, "target": NSNull()]
        if let target, !target.isEmpty { payload["target"] = target }
        guard let body = try? JSONSerialization.data(withJSONObject: payload, options: []) else {
            throw BridgeError.invalidResponse
        }
        let (data, response, requestGeneration, restarted) = try performCoreRequest(
            route: "host/secret/read-capability",
            method: "POST",
            body: body
        )
        if restarted { scheduleSubscriptionRecovery() }
        try checkSecretReadError(data, status: response.statusCode)
        guard response.statusCode == 200,
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              Set(object.keys) == Set(["protocol_version", "secret_read_token", "revision", "present"]),
              object["protocol_version"] as? Int == 1,
              let token = object["secret_read_token"] as? String,
              !token.isEmpty,
              token.utf8.count <= 256,
              let revision = object["revision"] as? NSNumber,
              revision.doubleValue.rounded(.towardZero) == revision.doubleValue,
              revision.intValue >= 0,
              object["present"] is Bool else {
            throw BridgeError.invalidResponse
        }
        return SecretReadCapability(token: token)
    }

    @nonobjc func readSecret(_ secretReadToken: String, allowMultiline: Bool = false) throws -> String {
        guard !secretReadToken.isEmpty,
              secretReadToken.utf8.count <= 256,
              let body = try? JSONSerialization.data(
                  withJSONObject: ["secret_read_token": secretReadToken],
                  options: []
              ) else { throw BridgeError.invalidResponse }
        let (data, response, requestGeneration, restarted) = try performCoreRequest(
            route: "host/secret/read",
            method: "POST",
            body: body
        )
        if restarted { scheduleSubscriptionRecovery() }
        try checkSecretReadError(data, status: response.statusCode)
        guard response.statusCode == 200,
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              Set(object.keys) == Set(["protocol_version", "value"]),
              object["protocol_version"] as? Int == 1,
              let value = object["value"] as? String,
              value.utf8.count <= 16_384,
              !value.contains("\u{0000}"),
              (allowMultiline || !value.contains("\r")),
              (allowMultiline || !value.contains("\n")) else {
            throw BridgeError.invalidResponse
        }
        return value
    }

    @nonobjc func readPlainTextSecret(domain: String, field: String, target: String?) throws -> String {
        try readSecret(
            createSecretReadCapability(domain: domain, field: field, target: target).token,
            allowMultiline: domain == "runtime" && field == "setting" &&
                target == "YOUNG_ROUTER_DSH_VISION_ROUTER_CONFIG_JSON"
        )
    }

    @nonobjc func readRelayKeyModels(target: String) throws -> [String]? {
        let requestID = "native-\(UUID().uuidString.lowercased())"
        let request = try JSONSerialization.data(withJSONObject: [
            "protocol_version": 1, "request_id": requestID, "method": "dispatch",
            "params": ["action": ["domain": "relay_accounts", "type": "resource.catalog", "payload": ["target": target]]],
        ])
        let (data, response, _, restarted) = try performCoreRequest(route: "", method: "POST", body: request)
        if restarted { scheduleSubscriptionRecovery() }
        guard response.statusCode == 200, isValidResponseEnvelope(data, requestID: requestID),
              let envelope = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              let result = envelope["result"] as? [String: Any],
              let summary = result["action_summary"] as? [String: Any] else { throw BridgeError.invalidResponse }
        return summary["models"] as? [String]
    }

    /// The completion is invoked only by the AppKit Fabric leaf; plaintext is
    /// never emitted through a React Native module or component event.
    @objc(readPlainTextSecretForDomain:field:target:completion:)
    public func readPlainTextSecretForDomain(
        _ domain: String,
        field: String,
        target: String?,
        completion: @escaping (NSString?, NSString?) -> Void
    ) {
        guard !domain.isEmpty, !field.isEmpty, target == nil || target!.utf8.count <= 256 else {
            DispatchQueue.main.async { completion(nil, "read_failed") }
            return
        }
        DispatchQueue.global(qos: .userInitiated).async {
            do {
                let value = try self.readPlainTextSecret(domain: domain, field: field, target: target)
                DispatchQueue.main.async { completion(value as NSString, nil) }
            } catch {
                DispatchQueue.main.async { completion(nil, "read_failed") }
            }
        }
    }

    /// A password Fabric leaf invokes this directly.  The secret travels only
    /// from NSSecureTextField to the authenticated host/Core route; React sees
    /// the completion's presence/revision/error metadata and never the value.
    @objc(stageSecretForDomain:field:target:value:completion:)
    public func stageSecretForDomain(
        _ domain: String,
        field: String,
        target: String?,
        value: String,
        completion: @escaping (NSNumber?, NSNumber?, String?) -> Void
    ) {
        DispatchQueue.global(qos: .userInitiated).async {
            do {
                let capability = try self.createSecretCapability(
                    domain: domain,
                    field: field,
                    target: target,
                    purpose: "settings"
                )
                let staged = try self.stageSecret(capability.token, value: value, clear: false)
                DispatchQueue.main.async {
                    completion(NSNumber(value: staged.revision), NSNumber(value: staged.present), nil)
                }
            } catch {
                DispatchQueue.main.async { completion(nil, nil, "stage_failed") }
            }
        }
    }

    public func stop() {
        guard beginStopping() else { return }
        lock.lock()
        pollCancelled = true
        let shutdownEndpoint = endpoint
        let shutdownToken = sessionToken
        lock.unlock()

        // The authenticated host route owns the managed LiteLLM lifecycle.
        // Wait for it to finish stopping the proxy before terminating Core;
        // otherwise a forced Core exit can orphan the 4000 listener.
        if let shutdownEndpoint, let shutdownToken {
            _ = try? performRequest(
                endpoint: shutdownEndpoint,
                route: "host/shutdown",
                method: "POST",
                body: Data("{}".utf8),
                token: shutdownToken,
                timeoutInterval: Self.coreShutdownTimeout
            )
        }

        lock.lock()
        endpoint = nil
        sessionToken = nil
        sessionExpiresAt = nil
        subscriptionID = nil
        subscriptionRequest = nil
        recoveryScheduled = false
        generation += 1
        let process = self.process
        self.process = nil
        let directory = coreDirectory
        coreDirectory = nil
        lock.unlock()

        stopCoreProcess(process, directory: directory)
    }

    private func performCoreRequest(
        route: String,
        method: String,
        body: Data?,
        timeoutInterval: TimeInterval = 30
    ) throws -> (Data, HTTPURLResponse, Int, Bool) {
        var requestGeneration: Int?
        var live: (endpoint: Endpoint, credential: String)?
        do {
            let (endpoint, token, generation, restarted) = try ensureSession()
            requestGeneration = generation
            live = (endpoint, token)
            let (data, response) = try performRequest(
                endpoint: endpoint,
                route: route,
                method: method,
                body: body,
                token: token,
                timeoutInterval: timeoutInterval
            )
            if response.statusCode == 401 || response.statusCode == 403 {
                throw BridgeError.authentication
            }
            guard response.statusCode == 200 || (400...499).contains(response.statusCode) else {
                throw BridgeError.unavailable
            }
            return (data, response, generation, restarted)
        } catch {
            // A failed request is not a dead Core. This host hands it a
            // `service.start` that owns a whole proxy replacement, and every
            // open window keeps polling while that runs, so one slow, refused,
            // or server-errored *request* says nothing about the process behind
            // it -- and discarding the process is what stops the proxy start
            // the app is waiting for. Keep the Core unless it cannot even renew
            // the session it minted for us.
            if let requestGeneration, let live {
                if let lived = try? exchangeSession(
                    endpoint: live.endpoint,
                    credential: live.credential,
                    timeoutInterval: Self.coreLivenessTimeout
                ) {
                    lock.lock()
                    if self.generation == requestGeneration {
                        sessionToken = lived.token
                        sessionExpiresAt = lived.expiresAt
                    }
                    lock.unlock()
                } else if resetCore(expectedGeneration: requestGeneration) {
                    scheduleSubscriptionRecovery()
                }
            }
            throw error
        }
    }

    private func exchangeSession(
        endpoint: Endpoint,
        credential: String,
        timeoutInterval: TimeInterval = 30
    ) throws -> (token: String, expiresAt: Date) {
        let (body, response) = try performRequest(
            endpoint: endpoint,
            route: "hello",
            method: "POST",
            body: Data(),
            token: credential,
            timeoutInterval: timeoutInterval
        )
        guard response.statusCode == 200,
              response.value(forHTTPHeaderField: "X-LiteLLM-Core-Session")?.isEmpty == false,
              let session = response.value(forHTTPHeaderField: "X-LiteLLM-Core-Session"),
              let envelope = try JSONSerialization.jsonObject(with: body) as? [String: Any],
              envelope["protocol_version"] as? Int == 1,
              envelope["ok"] as? Bool == true,
              let sessionObject = envelope["session"] as? [String: Any],
              let expiresIn = sessionObject["expires_in"] as? NSNumber,
              expiresIn.doubleValue > 0 else {
            throw BridgeError.authentication
        }
        return (session, Date().addingTimeInterval(expiresIn.doubleValue))
    }

    /// The live session, when its lease has more than the renewal margin left.
    /// Only the fields a caller needs are answered: callers hold `lock` here and
    /// release it before doing anything that can block.
    private func freshSessionLocked() -> (endpoint: Endpoint, token: String, generation: Int)? {
        if let endpoint, let sessionToken, let sessionExpiresAt,
           sessionExpiresAt.timeIntervalSinceNow > 15 {
            return (endpoint, sessionToken, generation)
        }
        return nil
    }

    /// The session to answer with, when one is usable without any round trip.
    /// Callers hold `lock`.  `observedGeneration` is the generation the caller
    /// already looked at, and `restarted` says whether the Core changed since --
    /// which is what a subscription has to be re-established for.  A caller that
    /// has not looked yet passes the current generation and gets `restarted:
    /// false`.
    private func usableSessionLocked(observedGeneration: Int) -> (Endpoint, String, Int, Bool)? {
        guard let live = freshSessionLocked() else { return nil }
        let restarted = live.generation != observedGeneration && subscriptionRequest != nil
        return (live.endpoint, live.token, live.generation, restarted)
    }

    /// Renew `credential` and adopt the result when nothing replaced that Core
    /// meanwhile.
    ///
    /// Called with `lock` released: a renewal is a loopback round trip, and ten
    /// windows renewing at the same moment must not queue behind each other.
    /// The `startSession` caller still holds `startLock`, since it is already
    /// inside the Core replace path.  Returns nil when the Core this credential
    /// belongs to is gone, which is the caller's cue to start a new one.
    private func renewedSession(
        endpoint: Endpoint,
        credential: String,
        generation: Int
    ) -> (token: String, expiresAt: Date)? {
        // A renewal is a request like any other, so ask once more with the
        // liveness bound before throwing the process away: the Core may be busy
        // with the proxy replacement this app is waiting for, and discarding it
        // here is what stopped that replacement mid-start.
        let renewed = (try? exchangeSession(endpoint: endpoint, credential: credential))
            ?? (try? exchangeSession(
                endpoint: endpoint,
                credential: credential,
                timeoutInterval: Self.coreLivenessTimeout
            ))
        guard let renewed else { return nil }
        lock.lock()
        // Write back only into the session that was renewed: another thread may
        // have replaced this Core while the round trip ran, and a token minted by
        // the process that is already gone would fail every later request.
        let current = self.generation == generation
        if current {
            sessionToken = renewed.token
            sessionExpiresAt = renewed.expiresAt
        }
        lock.unlock()
        return current ? renewed : nil
    }

    /// One Core session, read under `lock` and used after it is released.
    ///
    /// Renewing a session and starting a Core are the two things that used to
    /// hold the bridge lock across a network round trip and a ten-second
    /// process launch, which queued every window's next request behind them.
    /// Both now run with the lock released; `generation` is what decides
    /// whether the result is still the Core this caller was talking to.
    private func ensureSession() throws -> (Endpoint, String, Int, Bool) {
        lock.lock()
        guard !isStopping() else {
            lock.unlock()
            throw BridgeError.unavailable
        }
        if let live = usableSessionLocked(observedGeneration: self.generation) {
            lock.unlock()
            return live
        }
        let endpoint = self.endpoint
        let sessionToken = self.sessionToken
        let generation = self.generation
        lock.unlock()

        if let endpoint, let sessionToken,
           let renewed = renewedSession(endpoint: endpoint, credential: sessionToken, generation: generation) {
            return (endpoint, renewed.token, generation, false)
        }
        return try startSession(observedGeneration: generation)
    }

    /// Install a working session, replacing Core when none is left.
    ///
    /// Every caller that needs a new Core passes through `startLock` and then
    /// re-reads the session under `lock`: a window's first request and the
    /// warm-up arrive here together, and the second to arrive must return the
    /// Core the first one started instead of starting a second process.
    /// `startLock` is deliberately held across that whole replace path -- stop,
    /// launch, bootstrap, which together are the ten-second startup wait --
    /// because releasing it there is exactly what would start two Cores; only
    /// `lock` is released before the launch.
    private func startSession(observedGeneration: Int) throws -> (Endpoint, String, Int, Bool) {
        startLock.lock()
        defer { startLock.unlock() }

        lock.lock()
        guard !isStopping() else {
            lock.unlock()
            throw BridgeError.unavailable
        }
        // The thread that held `startLock` before us may have produced the
        // session this caller needed.
        if let live = usableSessionLocked(observedGeneration: observedGeneration) {
            lock.unlock()
            return live
        }
        let existingEndpoint = self.endpoint
        let existingToken = self.sessionToken
        let existingGeneration = self.generation
        lock.unlock()

        // A session that is merely near its expiry is renewed, never thrown away
        // with its Core: this host reads the wall clock while Core counts with a
        // monotonic one, so an expiry this side has already passed can still be
        // alive there (a long sleep moves one and not the other).
        if let existingEndpoint, let existingToken,
           let renewed = renewedSession(
               endpoint: existingEndpoint,
               credential: existingToken,
               generation: existingGeneration
           ) {
            return (existingEndpoint, renewed.token, existingGeneration, false)
        }

        lock.lock()
        guard !isStopping() else {
            lock.unlock()
            throw BridgeError.unavailable
        }
        // A renewal another thread completed while ours was failing is still a
        // session; starting a Core over it would stop one that is answering.
        if let live = usableSessionLocked(observedGeneration: observedGeneration) {
            lock.unlock()
            return live
        }
        let shouldRecoverSubscription = subscriptionRequest != nil
        pollCancelled = true
        subscriptionID = nil
        let (staleProcess, staleDirectory) = discardCoreLocked()
        generation += 1
        let sessionGeneration = generation
        lock.unlock()

        // The old process has to be gone before the new one binds the same
        // port, and waiting for that plus the launch is exactly what must not
        // happen under `lock`.
        stopCoreProcess(staleProcess, directory: staleDirectory)
        let launched = try startCore()
        let session: (token: String, expiresAt: Date)
        do {
            session = try exchangeSession(
                endpoint: launched.endpoint,
                credential: launched.endpoint.bootstrapToken
            )
        } catch {
            stopCoreProcess(launched.process, directory: launched.directory)
            throw error
        }

        lock.lock()
        // `stop()` or a generation bump may have landed while the process was
        // starting; adopting its endpoint then would leave a Core nothing
        // points at and no one stops.
        let registered = !isStopping() && generation == sessionGeneration
        if registered {
            endpoint = launched.endpoint
            process = launched.process
            coreDirectory = launched.directory
            sessionToken = session.token
            sessionExpiresAt = session.expiresAt
            pollCancelled = false
        }
        lock.unlock()
        guard registered else {
            stopCoreProcess(launched.process, directory: launched.directory)
            throw BridgeError.unavailable
        }
        return (launched.endpoint, session.token, sessionGeneration, shouldRecoverSubscription)
    }

    /// One launched Core, owned by the caller until it is registered.
    private struct LaunchedCore {
        let endpoint: Endpoint
        let process: Process
        let directory: URL
    }

    /// Launch one Core and wait for it to publish its loopback endpoint.
    ///
    /// Called with no bridge lock held: the wait is `coreStartupTimeout` and the
    /// caller registers the result afterwards.  Failure stops whatever this
    /// function started, so a caller only has to clean up a launch it received.
    private func startCore() throws -> LaunchedCore {
        let fileManager = FileManager.default
        let directory = fileManager.temporaryDirectory.appendingPathComponent("young-router-core-\(UUID().uuidString)", isDirectory: true)
        try fileManager.createDirectory(at: directory, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        let endpointFile = directory.appendingPathComponent("endpoint.json")

        let environment = ProcessInfo.processInfo.environment
        let coreRoot = resolveCoreRoot(environment: environment)
        let process = Process()
        let bundledPython = coreRoot?.appendingPathComponent("runtime/bin/python").path
        let pythonCandidates = [
            environment["YOUNG_ROUTER_CORE_PYTHON"],
            bundledPython,
        ].compactMap { $0 }
        guard let python = pythonCandidates.first(where: { FileManager.default.isExecutableFile(atPath: $0) }) else {
            try? fileManager.removeItem(at: directory)
            throw BridgeError.unavailable
        }
        process.executableURL = URL(fileURLWithPath: python)
        var arguments = [
            "-m",
            "young_router.core",
            "--endpoint-file",
            endpointFile.path,
            "--parent-pid",
            String(ProcessInfo.processInfo.processIdentifier),
        ]

        var childEnvironment = previewProfileEnvironment(from: environment)
        // Core keeps its private revision/service metadata in this file. Without
        // it a host-driven replacement (a failed session renewal, or a crash
        // recovery) restarts Core's shared revision at zero while every open
        // window still holds the older, larger revision, so those windows drop
        // every later snapshot and report conflicts the user never caused.
        arguments.append(contentsOf: ["--metadata", coreMetadataPath(environment: childEnvironment)])
        process.arguments = arguments
        // An explicitly isolated Preview must never fall back to the user's
        // production configuration, assistant state, or LiteLLM service. The
        // profile marker is independent of the app identity, while the native
        // instance lock still prevents the preview from running beside the
        // installed menu-bar app.
        if let coreRoot {
            let rootPath = coreRoot.path
            let current = childEnvironment["PYTHONPATH"]
            childEnvironment["PYTHONPATH"] = current.map { "\(rootPath):\($0)" } ?? rootPath
            childEnvironment["LITELLM_BIN"] = coreRoot.appendingPathComponent("runtime/bin/litellm").path
        }
        // PYTHONPYCACHEPREFIX mirrors paths below the current working directory,
        // so an absolute cache can still write into the bundle before the
        // wrapper redirects Core's imports. Python's no-bytecode mode keeps
        // this early import sealed; after the wrapper loads, Core writes its own
        // runtime cache to the private directory below.
        let metadataPath = coreMetadataPath(environment: childEnvironment)
        childEnvironment["YOUNG_ROUTER_PYCACHE_DIR"] =
            "\((metadataPath as NSString).deletingLastPathComponent)/core-state/pycache"
        childEnvironment.removeValue(forKey: "PYTHONPYCACHEPREFIX")
        childEnvironment["PYTHONDONTWRITEBYTECODE"] = "1"
        process.environment = childEnvironment
        process.standardOutput = FileHandle.nullDevice
        process.standardError = FileHandle.nullDevice
        do {
            try process.run()
        } catch {
            try? fileManager.removeItem(at: directory)
            throw error
        }

        let deadline = Date().addingTimeInterval(Self.coreStartupTimeout)
        while Date() < deadline {
            guard !isStopping() else { break }
            guard process.isRunning else { break }
            if let data = try? Data(contentsOf: endpointFile),
               let raw = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
               raw["kind"] as? String == "loopback",
               let address = raw["address"] as? String,
               ["127.0.0.1", "::1", "localhost"].contains(address),
               let port = raw["port"] as? Int,
               (1...65535).contains(port),
               let bootstrapToken = raw["bootstrap_token"] as? String,
               !bootstrapToken.isEmpty {
                return LaunchedCore(
                    endpoint: Endpoint(address: address, port: port, bootstrapToken: bootstrapToken),
                    process: process,
                    directory: directory
                )
            }
            Thread.sleep(forTimeInterval: 0.05)
        }
        stopCoreProcess(process, directory: directory)
        throw BridgeError.unavailable
    }

    /// Resolve the same private runtime root Core derives from its environment.
    private func coreMetadataPath(environment: [String: String]) -> String {
        let configured = environment["YOUNG_ROUTER_HOME"] ?? environment["LITELLM_RUNTIME_ROOT"]
        let root: String
        if let configured, !configured.isEmpty {
            root = (configured as NSString).expandingTildeInPath
        } else if let home = environment["HOME"], !home.isEmpty {
            root = "\(home)/.young-router"
        } else {
            root = "\(NSHomeDirectory())/.young-router"
        }
        return "\(root)/.litellm-runtime/core-state.json"
    }

    private func previewProfileEnvironment(from inherited: [String: String]) -> [String: String] {
        guard let rawRoot = Bundle.main.object(forInfoDictionaryKey: "YoungRouterPreviewProfileRoot") as? String,
              rawRoot.hasPrefix("/") else {
            return inherited
        }

        let root = URL(fileURLWithPath: rawRoot, isDirectory: true).standardizedFileURL
        let runtime = root.appendingPathComponent(".litellm-runtime", isDirectory: true)
        let home = root.appendingPathComponent("home", isDirectory: true)
        let codex = home.appendingPathComponent(".codex", isDirectory: true)
        let claude = home.appendingPathComponent(".claude", isDirectory: true)
        var environment = inherited
        environment["HOME"] = home.path
        environment["LITELLM_RUNTIME_ROOT"] = root.path
        environment["YOUNG_ROUTER_HOME"] = root.path
        environment["LITELLM_CONFIG_FILE"] = root.appendingPathComponent("config.yaml").path
        environment["LITELLM_RUNTIME_CONFIG"] = runtime.appendingPathComponent("config.yaml").path
        environment["YOUNG_ROUTER_RUNTIME_SETTINGS_FILE"] = root.appendingPathComponent("runtime-settings.env").path
        if let rawPort = Bundle.main.object(forInfoDictionaryKey: "YoungRouterPreviewPort") as? String,
           let port = Int(rawPort),
           (1...65_535).contains(port) {
            environment["LITELLM_PORT"] = String(port)
        }
        environment["CODEX_HOME"] = codex.path
        environment["CLAUDE_CONFIG_DIR"] = claude.path
        environment["CLAUDE_SETTINGS_PATH"] = claude.appendingPathComponent("settings.json").path
        environment["YOUNG_ROUTER_LANGUAGE_FILE"] = root.appendingPathComponent("language.json").path
        environment["LITELLM_WEBDAV_SYNC_SETTINGS"] = root.appendingPathComponent("webdav-sync.json").path
        environment["LITELLM_WEBDAV_SYNC_ENABLED_FILE"] = runtime.appendingPathComponent("webdav-sync.enabled").path
        environment["LITELLM_WEBDAV_SYNC_STATUS_FILE"] = runtime.appendingPathComponent("webdav-sync-status.json").path
        environment["LITELLM_WEBDAV_SYNC_STATE"] = runtime.appendingPathComponent("webdav-sync-state.json").path
        environment["LITELLM_STATE_FILE"] = root.appendingPathComponent(".litellm-runtime-state").path
        environment["LITELLM_NATIVE_PID_FILE"] = runtime.appendingPathComponent("litellm.pid").path
        environment["LITELLM_NATIVE_OWNER_FILE"] = runtime.appendingPathComponent("litellm.owner").path
        environment["LITELLM_AUTOSTART_STATE_FILE"] = runtime.appendingPathComponent("autostart.enabled").path
        environment["YOUNG_ROUTER_ROUTE_RECOVERY_STATE_FILE"] = runtime.appendingPathComponent("route-recovery-state.json").path
        environment["YOUNG_ROUTER_DEPLOYMENT_COOLDOWN_FILE"] = runtime.appendingPathComponent("deployment-cooldowns.json").path
        environment["YOUNG_ROUTER_SESSION_DEPLOYMENT_AFFINITY_FILE"] = runtime.appendingPathComponent("session-deployment-affinity.json").path
        environment["YOUNG_ROUTER_SEARCH_STATE_FILE"] = runtime.appendingPathComponent("web-search-references.json").path
        environment["LITELLM_RUNTIME_DIR"] = runtime.path
        environment["LITELLM_RECENT_REQUESTS_LOG"] = root.appendingPathComponent("recent-requests.jsonl").path
        return environment
    }

    private func resolveCoreRoot(environment: [String: String]) -> URL? {
        let fileManager = FileManager.default
        let explicitRoots = [
            environment["YOUNG_ROUTER_CORE_ROOT"],
            Bundle.main.resourceURL?.appendingPathComponent("Core").path,
        ].compactMap { $0 }.map(URL.init(fileURLWithPath:))
        if let root = explicitRoots.first(where: {
            fileManager.fileExists(atPath: $0.appendingPathComponent("young_router/core/__main__.py").path)
                && fileManager.fileExists(atPath: $0.appendingPathComponent("sitecustomize.py").path)
        }) {
            return root
        }
        return nil
    }

    private func performRequest(
        endpoint: Endpoint,
        route: String,
        method: String,
        body: Data?,
        token: String,
        timeoutInterval: TimeInterval = 30
    ) throws -> (Data, HTTPURLResponse) {
        guard let baseURL = endpoint.baseURL else { throw BridgeError.unavailable }
        let url: URL
        if route.contains("?") {
            url = URL(string: baseURL.absoluteString + "/" + route) ?? baseURL
        } else {
            url = route.isEmpty ? baseURL : baseURL.appendingPathComponent(route)
        }
        var request = URLRequest(url: url)
        request.httpMethod = method
        // Cookies are scoped to the loopback host, so a prior Core's cookie
        // can conflict with the new Core's bearer even on a different port.
        request.httpShouldHandleCookies = false
        // Core event polling waits up to 20 seconds. Keep the transport above
        // that bound so an ordinary null heartbeat is not treated as failure.
        request.timeoutInterval = timeoutInterval
        request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = body

        let semaphore = DispatchSemaphore(value: 0)
        var result: Result<(Data, HTTPURLResponse), Error> = .failure(BridgeError.unavailable)
        URLSession.shared.dataTask(with: request) { data, response, error in
            defer { semaphore.signal() }
            guard error == nil, let data, let response = response as? HTTPURLResponse else { return }
            result = .success((data, response))
        }.resume()
        guard semaphore.wait(timeout: .now() + timeoutInterval + 1) == .success else { throw BridgeError.unavailable }
        return try result.get()
    }

    private func startPollingIfSubscription(in response: String, request: String, method: String, generation: Int, recovering: Bool) {
        guard method == "subscribe" else { return }
        guard let data = response.data(using: .utf8),
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              object["ok"] as? Bool == true,
              let result = object["result"] as? [String: Any],
              let subscription = result["subscription_id"] as? String,
              !subscription.isEmpty else { return }

        lock.lock()
        // The subscribe request is remembered even when the Core that answered
        // it is already gone: recovery re-subscribes from it.  Recording it
        // only under a matching generation left the bridge with no
        // subscription *and* no request, so every later recovery was a no-op
        // and every window's snapshots stayed frozen until the app restarted.
        let live = self.generation == generation
        let stopping = isStopping()
        if !recovering && !stopping { subscriptionRequest = request }
        let install = live && !stopping && (!recovering || subscriptionID == nil)
        if install {
            subscriptionID = subscription
            pollCancelled = false
        }
        lock.unlock()
        guard install else {
            if !live && !recovering { scheduleSubscriptionRecovery() }
            return
        }
        DispatchQueue.global(qos: .utility).async { [weak self] in
            self?.poll(subscription: subscription, generation: generation, needsSnapshot: recovering)
        }
    }

    private func subscriptionSnapshot(endpoint: Endpoint, token: String) throws -> [String: Any] {
        let requestID = "native-\(UUID().uuidString.lowercased())"
        let request = try JSONSerialization.data(withJSONObject: [
            "protocol_version": 1,
            "request_id": requestID,
            "method": "snapshot",
            "params": [String: Any](),
        ])
        let (body, response) = try performRequest(endpoint: endpoint, route: "", method: "POST", body: request, token: token)
        guard response.statusCode == 200,
              isValidResponseEnvelope(body, requestID: requestID),
              let envelope = try JSONSerialization.jsonObject(with: body) as? [String: Any],
              let result = envelope["result"] as? [String: Any],
              let snapshot = result["snapshot"] as? [String: Any],
              snapshot["protocol_version"] as? Int == 1,
              let revision = snapshot["revision"] as? Int else { throw BridgeError.invalidResponse }
        return ["protocol_version": 1, "event": "snapshot", "revision": revision, "snapshot": snapshot]
    }

    private func publishEvent(_ event: [String: Any], subscription: String, generation: Int) throws -> Bool {
        guard event["protocol_version"] as? Int == 1,
              let text = String(data: try JSONSerialization.data(withJSONObject: event), encoding: .utf8) else {
            throw BridgeError.invalidResponse
        }
        lock.lock()
        defer { lock.unlock() }
        guard !pollCancelled, subscriptionID == subscription, self.generation == generation else { return false }
        for handler in eventHandlers.values { handler(text) }
        return true
    }

    private func poll(subscription: String, generation: Int, needsSnapshot: Bool) {
        var readMissedState = needsSnapshot
        while true {
            lock.lock()
            let cancelled = pollCancelled || subscriptionID != subscription || self.generation != generation
            let endpoint = self.endpoint
            let token = sessionToken
            lock.unlock()
            guard !cancelled, let endpoint, let token else { return }
            do {
                if readMissedState {
                    // The replacement queue is already open. Read the state
                    // before consuming patches queued while the read ran.
                    let event = try subscriptionSnapshot(endpoint: endpoint, token: token)
                    guard try publishEvent(event, subscription: subscription, generation: generation) else { return }
                    readMissedState = false
                }
                let route = "events?subscription_id=\(subscription)&timeout=20"
                let (data, response) = try performRequest(endpoint: endpoint, route: route, method: "GET", body: nil, token: token)
                if response.statusCode == 410 {
                    lock.lock()
                    let lost = !pollCancelled && subscriptionID == subscription && self.generation == generation
                    if lost { subscriptionID = nil }
                    lock.unlock()
                    if lost { scheduleSubscriptionRecovery(after: 1) }
                    return
                }
                guard response.statusCode == 200,
                      let outer = try JSONSerialization.jsonObject(with: data) as? [String: Any],
                      outer["protocol_version"] as? Int == 1,
                      Set(outer.keys) == Set(["protocol_version", "event"]) else {
                    throw BridgeError.invalidResponse
                }
                // `event: null` is a normal heartbeat for a quiet Core.
                if outer["event"] is NSNull { continue }
                guard let event = outer["event"] as? [String: Any] else {
                    throw BridgeError.invalidResponse
                }
                guard try publishEvent(event, subscription: subscription, generation: generation) else { return }
            } catch {
                lock.lock()
                let retry = !pollCancelled
                    && subscriptionID == subscription
                    && self.generation == generation
                lock.unlock()
                guard retry else { return }
                readMissedState = true
                Thread.sleep(forTimeInterval: 1)
            }
        }
    }

    /// How long one Core reply may take.
    ///
    /// The probe and a WebDAV sync cross the network, so either can take
    /// minutes on a slow server.  The short cap is what catches a wedged Core;
    /// applying it to the sync told the reader "the local Core is unavailable"
    /// while Core was still finishing the sync it had already started (the
    /// pane's own status file recorded it succeeding afterwards).  A service
    /// lifecycle dispatch earns the same wait: it replaces the proxy, which the
    /// drain budget lets run for minutes, and a request that expires here tears
    /// Core down mid-restart.
    private static func responseTimeoutInterval(for method: String, request: Data) -> TimeInterval {
        if method == "probe" { return 900 }
        if method == "dispatch", webdavRemoteOperation(in: request) != nil { return 900 }
        if method == "dispatch", modelListingReadOperation(in: request) != nil { return 900 }
        if method == "dispatch", serviceLifecycleOperation(in: request) != nil { return 900 }
        if method == "dispatch", onlineUsageReadOperation(in: request) != nil { return 900 }
        return 30
    }

    /// The managed-proxy lifecycle operation inside a dispatch request, when it
    /// has one.  These are the only dispatches that replace the proxy, so they
    /// are the ones whose answer arrives after a whole drain.
    private static func serviceLifecycleOperation(in data: Data) -> String? {
        guard let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let params = object["params"] as? [String: Any],
              let action = params["action"] as? [String: Any],
              action["domain"] == nil else { return nil }
        let type = ((action["type"] as? String) ?? (action["action"] as? String) ?? "").lowercased()
        // The proxy's own lifecycle: `start`/`restart`/`reclaim_port` create or
        // replace the whole process, and `reload` rolls its workers.
        return ["service.start", "service.stop", "service.restart", "service.reclaim_port", "service.reload"].contains(type) ? type : nil
    }

    /// The usage read inside a dispatch request, when it has one.  It is a
    /// network read against a third-party relay, and a busy station answers one
    /// page in anywhere from one second to over a minute; the 30 s default
    /// abandoned those reads, so the pane reported a relay it had just chosen
    /// as if nothing had been selected.  One page is what this waits for, and
    /// the pane shows its own wait beside the pill while it runs.
    private static func onlineUsageReadOperation(in data: Data) -> String? {
        guard let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let params = object["params"] as? [String: Any],
              let action = params["action"] as? [String: Any],
              (action["domain"] as? String)?.lowercased() == "logs",
              let payload = action["payload"] as? [String: Any],
              payload["tab"] as? String == "online-usage" else { return nil }
        let type = ((action["type"] as? String) ?? (action["action"] as? String) ?? "").lowercased()
        return [
            "logs.refresh_online_usage", "logs.refresh", "logs.reload",
            "logs.load_more", "logs.previous_page", "logs.first_page",
            "logs.last_page", "logs.goto_page", "logs.set_page_rows",
            "logs.set_time_range",
        ].contains(type) ? type : nil
    }

    /// A model-list read can query a provider's `/v1/models` or refresh a
    /// relay station's resource roster.  Either can outlive the ordinary
    /// 30 s Core request budget while waiting on the remote service.
    private static func modelListingReadOperation(in data: Data) -> String? {
        guard let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let params = object["params"] as? [String: Any],
              let action = params["action"] as? [String: Any] else { return nil }
        let domain = (action["domain"] as? String)?.lowercased()
        let rawType = ((action["type"] as? String) ?? (action["action"] as? String) ?? "")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        let type = rawType
            .replacingOccurrences(of: ".", with: "_")
            .replacingOccurrences(of: "-", with: "_")
            .replacingOccurrences(of: "/", with: "_")
            .lowercased()
        if domain == "providers_models" {
            return [
                "providers_fetch_models", "provider_fetch_models", "fetch_models",
                "provider_fetch_relay_resource_models", "workbuddy_models", "our_free_model_models",
            ].contains(type) ? type : nil
        }
        if domain == "relay_accounts" {
            return ["resources_refresh", "relay_resources_refresh", "account_resources_refresh"].contains(type) ? type : nil
        }
        return nil
    }

    /// The WebDAV operation inside a dispatch request, when it has one: these
    /// read and write a remote file, so they earn the long wait.
    private static func webdavRemoteOperation(in data: Data) -> String? {
        guard let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let params = object["params"] as? [String: Any],
              let action = params["action"] as? [String: Any],
              (action["domain"] as? String)?.lowercased() == "webdav" else { return nil }
        let type = ((action["type"] as? String) ?? (action["action"] as? String) ?? "").lowercased()
        return ["push", "webdav_push", "pull", "webdav_pull", "sync", "webdav_sync"].contains(type) ? type : nil
    }

    private func requestMetadata(_ data: Data) -> (requestID: String, method: String)? {
        guard let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              object["protocol_version"] as? Int == 1,
              let requestID = object["request_id"] as? String,
              !requestID.isEmpty,
              let method = object["method"] as? String,
              !method.isEmpty else { return nil }
        return (requestID, method)
    }

    private func isValidResponseEnvelope(_ data: Data, requestID: String) -> Bool {
        guard let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              object["protocol_version"] as? Int == 1,
              object["request_id"] as? String == requestID,
              let ok = object["ok"] as? Bool else { return false }
        if ok {
            return Set(object.keys) == Set(["protocol_version", "request_id", "ok", "result"])
        }
        guard Set(object.keys) == Set(["protocol_version", "request_id", "ok", "error"]),
              let error = object["error"] as? [String: Any],
              Set(error.keys) == Set(["code", "message", "retryable"]),
              let code = error["code"] as? String,
              !code.isEmpty,
              error["message"] is String,
              error["retryable"] is Bool else { return false }
        return true
    }

    private func scheduleSubscriptionRecovery(after delay: TimeInterval = 0) {
        lock.lock()
        guard subscriptionID == nil,
              subscriptionRequest != nil,
              !recoveryScheduled else {
            lock.unlock()
            return
        }
        recoveryScheduled = true
        lock.unlock()

        DispatchQueue.global(qos: .utility).asyncAfter(deadline: .now() + delay) { [weak self] in
            guard let self else { return }
            self.lock.lock()
            guard let request = self.subscriptionRequest, self.subscriptionID == nil else {
                self.recoveryScheduled = false
                self.lock.unlock()
                return
            }
            self.lock.unlock()
            self.send(request, recoveringSubscription: true) { _ in
                self.lock.lock()
                self.recoveryScheduled = false
                let retry = self.subscriptionRequest != nil && self.subscriptionID == nil
                self.lock.unlock()
                if retry { self.scheduleSubscriptionRecovery(after: 1) }
            }
        }
    }

    @discardableResult
    private func resetCore(expectedGeneration: Int) -> Bool {
        lock.lock()
        guard generation == expectedGeneration else {
            lock.unlock()
            return false
        }
        pollCancelled = true
        subscriptionID = nil
        generation += 1
        let (process, directory) = discardCoreLocked()
        lock.unlock()
        stopCoreProcess(process, directory: directory)
        return true
    }

    private func stopCoreProcess(_ process: Process?, directory: URL?) {
        guard let process else {
            if let directory { try? FileManager.default.removeItem(at: directory) }
            return
        }
        if process.isRunning {
            process.terminate()
            let deadline = Date().addingTimeInterval(1)
            while process.isRunning && Date() < deadline {
                Thread.sleep(forTimeInterval: 0.05)
            }
            if process.isRunning {
                _ = Darwin.kill(process.processIdentifier, SIGKILL)
            }
        }
        process.waitUntilExit()
        if let directory { try? FileManager.default.removeItem(at: directory) }
    }

    @discardableResult
    private func discardCoreLocked() -> (Process?, URL?) {
        endpoint = nil
        sessionToken = nil
        sessionExpiresAt = nil
        let process = self.process
        self.process = nil
        let directory = coreDirectory
        coreDirectory = nil
        return (process, directory)
    }
}
