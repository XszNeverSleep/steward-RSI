// Copyright 2026 Marcus Neves
// SPDX-License-Identifier: Apache-2.0

import CryptoKit
import Foundation
import HealthKit
import Observation
import os
import SwiftData
import SwiftUI
import UIKit

@MainActor
@Observable
final class AppState {
    private let modelContainer: ModelContainer
    private let healthService = HealthKitService()
    private let cloudExporter = iCloudExporter()
    private let auditService: AuditService
    private let pairingService: PairingService
    private let networkServer: NetworkServer
    private let backgroundTaskManager: BackgroundTaskManaging
    private let backgroundTaskController: BackgroundTaskController
    private var notificationTask: Task<Void, Never>?
    private let macUploader = MacUploadService()
    private var uploadLoop: Task<Void, Never>?
    private var uploadWork: Task<Void, Error>?
    private var isForeground = false
    private var automaticPairingTask: Task<Void, Never>?
    private var automaticPairingRequested = false
    private var serverStopsInProgress = 0
    private var lastAutomaticPairingCode: String?
    private var serverGeneration = 0
    private var sharingManuallyStopped = false
    static let automaticSharingPreferenceKey = "healthsync.localSharing.autoEnabled"
    private(set) var automaticSharingEnabled = UserDefaults.standard.bool(forKey: automaticSharingPreferenceKey)
    private(set) var semiAutomaticPairingEnabled = UserDefaults.standard.bool(forKey: PairingClipboard.automaticPairingPreferenceKey)
    private(set) var lastAutomaticPairingCopyAt: Date?
    var uploadEnabled = UserDefaults.standard.bool(forKey: "healthsync.macUpload.enabled")
    var uploadIntervalMinutes = max(1, min(60, UserDefaults.standard.integer(forKey: "healthsync.macUpload.interval") == 0 ? 5 : UserDefaults.standard.integer(forKey: "healthsync.macUpload.interval")))
    var uploadInProgress = false
    var macUploadURL = ""
    var macUploadFingerprint = ""
    var macUploadError: String?
    var lastMacUploadAt = UserDefaults.standard.object(forKey: "healthsync.macUpload.lastSuccess") as? Date

    var syncConfiguration: SyncConfiguration
    var pairingQRCode: PairingQRCode?
    var isServerRunning: Bool = false
    var isServerStarting: Bool = false
    var isRefreshing: Bool = false
    var serverPort: Int = 0
    var serverFingerprint: String = ""
    var lastError: String?
    var protectedDataAvailable: Bool = true
    var healthAuthorizationStatus: Bool = false

    init(modelContainer: ModelContainer, backgroundTaskManager: BackgroundTaskManaging = UIApplication.shared) {
        self.modelContainer = modelContainer
        self.auditService = AuditService(modelContainer: modelContainer)
        self.pairingService = PairingService(modelContainer: modelContainer)
        self.backgroundTaskManager = backgroundTaskManager
        self.backgroundTaskController = BackgroundTaskController(manager: backgroundTaskManager)
        self.networkServer = NetworkServer(
            healthService: healthService,
            pairingService: pairingService,
            auditService: auditService,
            modelContainer: modelContainer,
            protectedDataAvailable: {
                await MainActor.run { UIApplication.shared.isProtectedDataAvailable }
            },
            deviceNameProvider: {
                // Use anonymized device identifier to prevent PII exposure
                // Format: "HealthSync-XXXX" where XXXX is first 4 chars of hashed device ID
                await MainActor.run {
                    let deviceId = UIDevice.current.identifierForVendor?.uuidString ?? UUID().uuidString
                    let hash = SHA256.hash(data: Data(deviceId.utf8))
                    let shortHash = hash.prefix(4).map { String(format: "%02x", $0) }.joined()
                    return "HealthSync-\(shortHash.uppercased())"
                }
            }
        )

        let context = modelContainer.mainContext
        do {
            if let existing = try context.fetch(FetchDescriptor<SyncConfiguration>()).first {
                self.syncConfiguration = existing
            } else {
                let newConfig = SyncConfiguration()
                context.insert(newConfig)
                try context.save()
                self.syncConfiguration = newConfig
            }
        } catch {
            AppLoggers.app.error("Failed to load or create SyncConfiguration: \(error.localizedDescription, privacy: .public)")
            // Fallback to in-memory config (not persisted)
            self.syncConfiguration = SyncConfiguration()
        }

        self.protectedDataAvailable = UIApplication.shared.isProtectedDataAvailable
        self.backgroundTaskController.setOnExpiration { [weak self] in
            guard let self else { return }
            AppLoggers.app.info("Background time expired; stopping server for safety.")
            Task { await self.stopServer() }
        }
        // Notification observers are started from the App entry point on the main actor.
    }

    deinit {}

    func prewarmTLSIdentity() {
        // Deferred until the app is on screen, so Keychain access never happens during @main init.
        Task.detached(priority: .utility) {
            _ = try? CertificateService.loadOrCreateIdentity()
        }
    }

    func startNotificationObservers() {
        guard notificationTask == nil else { return }

        notificationTask = Task { [weak self] in
            guard let self else { return }

            await withTaskGroup(of: Void.self) { group in
                group.addTask { [weak self] in
                    for await _ in NotificationCenter.default.notifications(
                        named: UIApplication.protectedDataDidBecomeAvailableNotification
                    ) {
                        await self?.handleProtectedDataAvailable()
                    }
                }

                group.addTask { [weak self] in
                    for await _ in NotificationCenter.default.notifications(
                        named: UIApplication.protectedDataWillBecomeUnavailableNotification
                    ) {
                        await self?.handleProtectedDataUnavailable()
                    }
                }

                group.addTask { [weak self] in
                    for await _ in NotificationCenter.default.notifications(
                        named: UIApplication.didBecomeActiveNotification
                    ) {
                        await self?.handleAppDidBecomeActive()
                    }
                }
            }
        }
    }

    func requestHealthAuthorization() async {
        do {
            guard await healthService.isAvailable() else {
                healthAuthorizationStatus = false
                lastError = "Health data is unavailable on this device."
                await auditService.record(eventType: "auth.healthkit", details: ["status": "unavailable"])
                return
            }

            // Show the authorization dialog
            let dialogShown = try await healthService.requestAuthorization(for: syncConfiguration.enabledTypes)

            // NOTE: For READ-only permissions, Apple hides whether user granted or denied.
            // requestAuthorization returns true if the dialog was shown successfully,
            // NOT whether the user approved. We can only know the dialog was presented.
            // Use hasRequestedAuthorization to verify the dialog was shown.
            healthAuthorizationStatus = await healthService.hasRequestedAuthorization(for: syncConfiguration.enabledTypes)

            await auditService.record(eventType: "auth.healthkit", details: [
                "dialogShown": String(dialogShown),
                "requested": String(healthAuthorizationStatus)
            ])
        } catch {
            lastError = "HealthKit authorization failed: \(error.localizedDescription)"
        }
    }

    private var isRunningInSimulator: Bool {
#if targetEnvironment(simulator)
        true
#else
        false
#endif
    }

    func toggleType(_ type: HealthDataType, enabled: Bool) {
        var types = syncConfiguration.enabledTypes
        if enabled {
            if !types.contains(type) {
                types.append(type)
            }
        } else {
            types.removeAll { $0 == type }
        }
        syncConfiguration.enabledTypes = types
        do {
            try modelContainer.mainContext.save()
        } catch {
            AppLoggers.app.error("Failed to save type toggle: \(error.localizedDescription, privacy: .public)")
        }
    }

    static func canAutomaticallyShare(enabled: Bool, foreground: Bool, unlocked: Bool,
                                      authorizationRequested: Bool, hasTypes: Bool, manuallyStopped: Bool) -> Bool {
        enabled && foreground && unlocked && authorizationRequested && hasTypes && !manuallyStopped
    }

    private var canAutomaticallyStartSharing: Bool {
        (!sharingManuallyStopped && canAutomaticallyPair) || Self.canAutomaticallyShare(
            enabled: automaticSharingEnabled,
            foreground: isForeground && UIApplication.shared.applicationState == .active,
            unlocked: protectedDataAvailable && UIApplication.shared.isProtectedDataAvailable,
            authorizationRequested: healthAuthorizationStatus,
            hasTypes: !syncConfiguration.enabledTypes.isEmpty,
            manuallyStopped: sharingManuallyStopped)
    }

    func setAutomaticSharingEnabled(_ enabled: Bool) {
        automaticSharingEnabled = enabled
        UserDefaults.standard.set(enabled, forKey: Self.automaticSharingPreferenceKey)
        sharingManuallyStopped = false
        Task {
            await refreshHealthAuthorizationStatus()
            if enabled {
                isForeground = UIApplication.shared.applicationState == .active
                if !healthAuthorizationStatus {
                    lastError = "请先请求所选指标的HealthKit读取权限；自动共享不会代你授权。"
                }
                startAutomaticPairingIfNeeded()
            } else if !semiAutomaticPairingEnabled {
                await stopServer()
            }
        }
    }

    func setSemiAutomaticPairingEnabled(_ enabled: Bool) {
        semiAutomaticPairingEnabled = enabled
        UserDefaults.standard.set(enabled, forKey: PairingClipboard.automaticPairingPreferenceKey)
        if enabled {
            isForeground = UIApplication.shared.applicationState == .active
            startAutomaticPairingIfNeeded()
        } else {
            automaticPairingRequested = false
            automaticPairingTask?.cancel()
            lastAutomaticPairingCode = nil
            lastAutomaticPairingCopyAt = nil
            if !automaticSharingEnabled { Task { await stopServer() } }
        }
    }

    private var canAutomaticallyPair: Bool {
        PairingClipboard.canAutomaticallyPair(enabled: semiAutomaticPairingEnabled,
            foreground: isForeground && UIApplication.shared.applicationState == .active,
            unlocked: protectedDataAvailable && UIApplication.shared.isProtectedDataAvailable)
    }

    func startAutomaticPairingIfNeeded() {
        guard canAutomaticallyStartSharing else { return }
        guard automaticPairingTask == nil, !isServerStarting, !isRefreshing, serverStopsInProgress == 0 else {
            automaticPairingRequested = true
            return
        }
        automaticPairingRequested = false
        automaticPairingTask = Task { [weak self] in
            guard let self else { return }
            defer {
                automaticPairingTask = nil
                if automaticPairingRequested { startAutomaticPairingIfNeeded() }
            }
            if !isServerRunning {
                await startServer(automatically: true)
            } else if pairingQRCode.map({ $0.expiresAt > Date() }) != true {
                await refreshPairingCode()
            } else {
                copyAutomaticPairingIfNeeded()
            }
        }
    }

    private func copyAutomaticPairingIfNeeded() {
        guard canAutomaticallyPair, !Task.isCancelled, isServerRunning,
              let qr = pairingQRCode, qr.expiresAt > Date(), qr.code != lastAutomaticPairingCode else { return }
        do {
            let payload = try PairingClipboard.payloadString(for: qr)
            if PairingClipboard.copy(payload, expiration: qr.expiresAt) {
                lastAutomaticPairingCode = qr.code
                lastAutomaticPairingCopyAt = Date()
            }
        } catch {
            lastError = "自动复制配对信息失败，请使用Copy to Clipboard重试；未输出凭据。"
        }
    }

    func startServer(automatically: Bool = false) async {
        guard !isServerStarting, !isServerRunning, serverStopsInProgress == 0,
              !automatically || canAutomaticallyStartSharing else { return }
        let generation = serverGeneration
        do {
            isServerStarting = true
            defer {
                isServerStarting = false
                if automaticPairingRequested { startAutomaticPairingIfNeeded() }
            }
            try await networkServer.start()
            guard generation == serverGeneration else { return }
            if automatically && (!canAutomaticallyStartSharing || Task.isCancelled) {
                await stopServer()
                return
            }
            isServerRunning = true
            let snapshot = await networkServer.snapshot()
            guard generation == serverGeneration else { return }
            serverPort = snapshot.port
            serverFingerprint = snapshot.fingerprint
            let host = await Task.detached(priority: .utility) {
                Self.localIPAddress() ?? "127.0.0.1"
            }.value
            guard generation == serverGeneration else { return }
            let qr = await pairingService.generateQRCode(host: host, port: serverPort, fingerprint: serverFingerprint)
            guard generation == serverGeneration else { return }
            if automatically && (!canAutomaticallyStartSharing || Task.isCancelled) {
                await stopServer()
                return
            }
            pairingQRCode = qr
            UIApplication.shared.isIdleTimerDisabled = true
            copyAutomaticPairingIfNeeded()
            await auditService.record(eventType: "api.server_start", details: ["port": String(serverPort)])
        } catch {
            guard generation == serverGeneration, !Task.isCancelled else { return }
            lastError = "Failed to start server: \(error.localizedDescription)"
            AppLoggers.app.error("Server start failed: \(error.localizedDescription, privacy: .public)")
        }
    }

    private func suspendAutomaticPairing() {
        automaticPairingRequested = false
        automaticPairingTask?.cancel()
        Task {
            await stopServer()
            startAutomaticPairingIfNeeded()
        }
    }

    func stopSharingByUser() async {
        sharingManuallyStopped = true
        automaticPairingRequested = false
        automaticPairingTask?.cancel()
        await stopServer()
    }

    func stopServer() async {
        serverStopsInProgress += 1
        defer {
            serverStopsInProgress -= 1
            if automaticPairingRequested { startAutomaticPairingIfNeeded() }
        }
        serverGeneration += 1
        isServerRunning = false
        serverPort = 0
        pairingQRCode = nil
        lastAutomaticPairingCode = nil
        lastAutomaticPairingCopyAt = nil
        backgroundTaskController.endIfNeeded()
        UIApplication.shared.isIdleTimerDisabled = false
        await networkServer.stop()
        await auditService.record(eventType: "api.server_stop", details: [:])
    }

    func refreshPairingCode() async {
        guard isServerRunning, !isRefreshing, !isServerStarting else { return }
        let generation = serverGeneration
        isRefreshing = true
        defer {
            isRefreshing = false
            if automaticPairingRequested { startAutomaticPairingIfNeeded() }
        }
        let host = await Task.detached(priority: .utility) {
            Self.localIPAddress() ?? "127.0.0.1"
        }.value
        guard generation == serverGeneration, isServerRunning else { return }
        let qr = await pairingService.generateQRCode(host: host, port: serverPort, fingerprint: serverFingerprint)
        guard generation == serverGeneration, isServerRunning else { return }
        pairingQRCode = qr
        copyAutomaticPairingIfNeeded()
    }

    func revokeAllPairings() async {
        await pairingService.revokeAll()
        await auditService.record(eventType: "auth.revoke", details: [:])
    }

    func handleScenePhaseChange(_ newPhase: ScenePhase) {
        switch newPhase {
        case .active:
            if !isForeground { sharingManuallyStopped = false }
            isForeground = true
            backgroundTaskController.endIfNeeded()
            startUploadLoop()
            startAutomaticPairingIfNeeded()
        case .background:
            isForeground = false
            stopUploadLoop()
            if semiAutomaticPairingEnabled || automaticSharingEnabled {
                suspendAutomaticPairing()
                return
            }
            guard isServerRunning else { return }
            // Background tasks are time-limited; this is a best-effort grace period.
            // If the system denies the task, the OS may suspend networking shortly after.
            if !backgroundTaskController.beginIfNeeded() {
                AppLoggers.app.info("Background task denied; sharing may pause while app is suspended.")
            }
        case .inactive:
            isForeground = false
            stopUploadLoop()
        @unknown default:
            isForeground = false
            stopUploadLoop()
        }
    }

    func restoreMacUpload() async {
        do {
            if let pairing = try await macUploader.load() {
                macUploadURL = pairing.url
                macUploadFingerprint = pairing.fingerprint
            }
        } catch {
            macUploadError = "Mac配对配置无法读取，请重新粘贴配对。"
        }
        isForeground = UIApplication.shared.applicationState == .active
        startUploadLoop()
    }

    func configureMacUpload(_ text: String) async {
        stopUploadLoop()
        do {
            let pairing = try await macUploader.configure(text)
            macUploadURL = pairing.url
            macUploadFingerprint = pairing.fingerprint
            macUploadError = nil
        } catch let error as MacUploadError {
            macUploadError = error.errorDescription
        } catch KeychainError.unhandled(let status) {
            macUploadError = "Mac配对无法保存到钥匙串（OSStatus \(status)）；请保持手机解锁，若仍失败请提供此错误码，不要分享配对内容。"
        } catch {
            macUploadError = "Mac配对保存失败；未输出凭据，请重新复制配置后重试。"
        }
        startUploadLoop()
    }

    func setMacUploadEnabled(_ enabled: Bool) {
        uploadEnabled = enabled
        UserDefaults.standard.set(enabled, forKey: "healthsync.macUpload.enabled")
        if enabled { startUploadLoop() } else { stopUploadLoop() }
    }

    func changeMacUploadInterval(_ minutes: Int) {
        uploadIntervalMinutes = max(1, min(60, minutes))
        UserDefaults.standard.set(uploadIntervalMinutes, forKey: "healthsync.macUpload.interval")
        stopUploadLoop()
        startUploadLoop()
    }

    func forgetMacUpload() async {
        setMacUploadEnabled(false)
        await macUploader.forget()
        macUploadURL = ""
        macUploadFingerprint = ""
        macUploadError = nil
    }

    private func startUploadLoop() {
        guard uploadEnabled, isForeground, protectedDataAvailable, !macUploadURL.isEmpty,
              uploadLoop == nil else { return }
        uploadLoop = Task { [weak self] in
            while !Task.isCancelled {
                guard let self else { return }
                await self.uploadToMacNow()
                do { try await Task.sleep(for: .seconds(self.uploadIntervalMinutes * 60)) }
                catch { return }
            }
        }
    }

    private func stopUploadLoop() {
        uploadLoop?.cancel()
        uploadWork?.cancel()
        uploadLoop = nil
    }

    func uploadToMacNow() async {
        guard isForeground, protectedDataAvailable, !uploadInProgress else { return }
        uploadInProgress = true
        defer { uploadInProgress = false; uploadWork = nil }
        do {
            let types = syncConfiguration.enabledTypes
            let work = Task { try await macUploader.upload(types: types, healthService: healthService) }
            uploadWork = work
            try await work.value
            try Task.checkCancellation()
            lastMacUploadAt = Date()
            UserDefaults.standard.set(lastMacUploadAt, forKey: "healthsync.macUpload.lastSuccess")
            macUploadError = nil
        } catch is CancellationError {
        } catch let error as MacUploadError {
            macUploadError = error.localizedDescription
        } catch {
            macUploadError = "无法上传Mac：请检查电脑接收进程、Wi-Fi互通、防火墙和配对证书；下次前台周期会重试。"
        }
    }

    // MARK: - iCloud health export

    /// 保留导出入口，但在 local-only mode 下直接拒绝。
    func exportTodayToICloud() {
        lastError = "当前为 local-only mode，iCloud 导出已禁用。请保持手机前台解锁，点击 Start Sharing，配对后由 Mac 主动读取。"
        return
    }

    /// 保留最近几天的导出入口，但在 local-only mode 下直接拒绝。
    func exportRecentDaysToICloud(days: Int = 7) {
        lastError = "当前为 local-only mode，iCloud 导出已禁用。请保持手机前台解锁，点击 Start Sharing，配对后由 Mac 主动读取。"
        return
    }

    private func backfillICloudIfNeeded() {
        let key = "healthsync.icloud.backfilled.v1"
        guard !UserDefaults.standard.bool(forKey: key) else { return }
        UserDefaults.standard.set(true, forKey: key)
        exportRecentDaysToICloud(days: 7)
    }

    private func anonymizedDeviceName() async -> String {
        let deviceId = UIDevice.current.identifierForVendor?.uuidString ?? UUID().uuidString
        let hash = SHA256.hash(data: Data(deviceId.utf8))
        let shortHash = hash.prefix(4).map { String(format: "%02x", $0) }.joined()
        return "HealthSync-\(shortHash.uppercased())"
    }

    nonisolated private static func localIPAddress() -> String? {
        var address: String?
        var ifaddr: UnsafeMutablePointer<ifaddrs>?
        guard getifaddrs(&ifaddr) == 0, let firstAddr = ifaddr else { return nil }
        defer { freeifaddrs(ifaddr) }

        var pointer = firstAddr
        while true {
            let interface = pointer.pointee
            let addrFamily = interface.ifa_addr.pointee.sa_family
            if addrFamily == UInt8(AF_INET) {
                let name = String(cString: interface.ifa_name)
                if name == "en0" {
                    var addr = interface.ifa_addr.pointee
                    var hostname = [CChar](repeating: 0, count: Int(NI_MAXHOST))
                    if getnameinfo(&addr, socklen_t(interface.ifa_addr.pointee.sa_len), &hostname, socklen_t(hostname.count), nil, socklen_t(0), NI_NUMERICHOST) == 0 {
                        let bytes = hostname.prefix { $0 != 0 }.map { UInt8(bitPattern: $0) }
                        address = String(decoding: bytes, as: UTF8.self)
                        break
                    }
                }
            }
            if let next = interface.ifa_next {
                pointer = next
            } else {
                break
            }
        }
        return address
    }

    private func handleProtectedDataAvailable() {
        protectedDataAvailable = true
        startUploadLoop()
        startAutomaticPairingIfNeeded()
    }

    private func handleProtectedDataUnavailable() {
        protectedDataAvailable = false
        stopUploadLoop()
        if semiAutomaticPairingEnabled || automaticSharingEnabled {
            suspendAutomaticPairing()
        }
    }

    private func handleAppDidBecomeActive() {
        // Refresh protected data status when app becomes active
        // The initial check in init() may run before UIApplication is ready
        protectedDataAvailable = UIApplication.shared.isProtectedDataAvailable
        if !isForeground { sharingManuallyStopped = false }
        isForeground = true
        startUploadLoop()
        startAutomaticPairingIfNeeded()

        // Also refresh HealthKit authorization status
        Task { await refreshHealthAuthorizationStatus() }
    }

    private func refreshHealthAuthorizationStatus() async {
        guard await healthService.isAvailable() else {
            healthAuthorizationStatus = false
            return
        }

        // NOTE: For READ-only permissions, Apple hides whether user granted or denied.
        // We can only check if we've REQUESTED authorization (user saw the dialog).
        // This is Apple's privacy design - apps can't know if health data access was denied.
        healthAuthorizationStatus = await healthService.hasRequestedAuthorization(for: syncConfiguration.enabledTypes)
        startAutomaticPairingIfNeeded()
    }
}
