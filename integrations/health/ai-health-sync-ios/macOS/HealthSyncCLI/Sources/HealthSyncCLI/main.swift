// Copyright 2026 Marcus Neves
// SPDX-License-Identifier: Apache-2.0

import AppKit
import CryptoKit
import Foundation
import Network
import Security
import Vision

struct ClientConfig: Codable {
    let host: String
    let port: Int
    let fingerprint: String
    // Token is stored in Keychain, not in config file
}

struct PairingPayload: Codable, Sendable {
    let version: String
    let host: String
    let port: Int
    let code: String
    let expiresAt: Date
    let certificateFingerprint: String
}

enum CLIError: Error {
    case invalidArguments(String)
    case missingConfig
    case requestFailed(String)
}

enum PairingWaitError: Error {
    case invalidPayload, timedOut, failed, saveFailed
}

enum PairRequestFailure: Error {
    case httpStatus(Int)
}

func safePairingFailure(_ error: Error) -> String {
    if case PairRequestFailure.httpStatus(let status) = error {
        return status == 400
            ? "手机拒绝配对（HTTP 400）：配对码可能已使用、被刷新或过期；请只刷新一次，保持App前台。"
            : "手机拒绝配对（HTTP \(status)）。"
    }
    if let error = error as? URLError {
        switch error.code {
        case .timedOut: return "连接超时（URLError \(error.code.rawValue)）；请检查USB链路及手机共享状态。"
        case .cannotConnectToHost, .networkConnectionLost, .notConnectedToInternet:
            return "连接不可用（URLError \(error.code.rawValue)）；请检查本地链路和手机共享状态。"
        case .secureConnectionFailed, .serverCertificateUntrusted, .serverCertificateHasBadDate,
             .serverCertificateHasUnknownRoot, .serverCertificateNotYetValid:
            return "TLS连接或证书校验失败（URLError \(error.code.rawValue)）；未降低证书校验。"
        default: return "连接失败（URLError \(error.code.rawValue)）。"
        }
    }
    if error is DecodingError { return "手机配对响应格式无效；未输出响应正文。" }
    return "连接或配对失败（未分类）；未输出响应正文或凭据。"
}

func isLinkLocalPairingHost(_ host: String) -> Bool {
    let address = host.lowercased().trimmingCharacters(in: CharacterSet(charactersIn: "[]"))
    return address.hasPrefix("169.254.") || address.hasPrefix("fe80:")
}

enum PairingStorageError: Error {
    case keychain(OSStatus)
    case configFile

    var safeMessage: String {
        switch self {
        case .keychain(let status):
            return "Mac钥匙串保存失败（OSStatus \(status)）；未输出凭据。请解锁登录钥匙串；若弹出访问提示，仅允许本机HealthSync工具。"
        case .configFile:
            return "Mac配对配置文件保存失败；请检查 ~/.healthsync 的所有权、权限和可用空间，未输出凭据。"
        }
    }
}

struct ScanOptions {
    let wait: Bool
    let timeout: TimeInterval
    let values: [String: String]

    init(args: [String]) throws {
        let flags: Set<String> = ["--wait", "--debug-pasteboard", "--paired-endpoint-only"]
        let valued: Set<String> = ["--timeout", "--file", "--name"]
        var values: [String: String] = [:]
        var index = 0
        while index < args.count {
            let key = args[index]
            guard values[key] == nil else { throw CLIError.invalidArguments("Duplicate scan option") }
            if flags.contains(key) {
                values[key] = "true"
                index += 1
            } else if valued.contains(key), index + 1 < args.count,
                      !args[index + 1].hasPrefix("--"), !args[index + 1].isEmpty {
                values[key] = args[index + 1]
                index += 2
            } else {
                throw CLIError.invalidArguments("Unknown scan option or missing value")
            }
        }
        let wait = values["--wait"] == "true"
        let timeout = values["--timeout"].flatMap(TimeInterval.init) ?? 120
        guard values["--timeout"] == nil || (wait && TimeInterval(values["--timeout"]!) != nil),
              timeout.isFinite, (5...600).contains(timeout),
              !wait || values["--file"] == nil,
              values["--name"].map({ $0.count <= 200 }) ?? true else {
            throw CLIError.invalidArguments("Use scan --wait [--timeout 5..600]; --file cannot be combined with --wait")
        }
        self.wait = wait
        self.timeout = timeout
        self.values = values
    }
}

func remainingTime(until deadline: ContinuousClock.Instant) -> TimeInterval {
    let duration = ContinuousClock().now.duration(to: deadline).components
    return max(0, Double(duration.seconds) + Double(duration.attoseconds) / 1e18)
}

@MainActor
final class PairingClipboardReader {
    private var lastImageChange: Int?

    func read() -> String? {
        HealthSyncCLI.readPairingClipboard(lastImageChange: &lastImageChange)
    }
}

// MARK: - Version Information

/// CLI version following semantic versioning (SemVer)
let cliVersion = "1.0.1"

/// Build metadata
let cliBuildDate = "2026-02-19"

@main
struct HealthSyncCLI {
    private static let pasteboardTextTypes: [NSPasteboard.PasteboardType] = [
        .string, // public.utf8-plain-text
        NSPasteboard.PasteboardType("public.plain-text"),
        NSPasteboard.PasteboardType("public.utf8-plain-text"),
        NSPasteboard.PasteboardType("public.text"),
        NSPasteboard.PasteboardType("public.json")
    ]

    static func main() async {
        do {
            try await run()
        } catch {
            fputs("Error: \(error)\n", stderr)
            exit(1)
        }
    }

    static func run() async throws {
        var args = CommandLine.arguments
        guard args.count >= 2 else {
            try usage()
            return
        }

        let command = args[1]
        args.removeFirst(2)

        switch command {
        case "version", "--version", "-v":
            printVersion()
        case "discover":
            try await discover(args: args)
        case "scan":
            try await scan(args: args)
        case "pair":
            try await pair(args: args)
        case "diagnose-keychain":
            guard args.isEmpty else { throw CLIError.invalidArguments("diagnose-keychain does not take arguments") }
            let host = "diagnostic-\(UUID().uuidString)"
            defer { KeychainStore.deleteToken(for: host) }
            do {
                try KeychainStore.saveToken("healthsync-synthetic-storage-check", for: host)
                try KeychainStore.saveToken("healthsync-synthetic-update-check", for: host)
                let restored = try KeychainStore.loadToken(for: host)
                guard restored == "healthsync-synthetic-update-check" else { throw PairingWaitError.saveFailed }
                print("Mac钥匙串新增、更新和读取：通过；仅使用临时合成数据，未读取真实配对凭据。")
            } catch let error as PairingStorageError {
                throw CLIError.requestFailed(error.safeMessage)
            } catch {
                throw CLIError.requestFailed("Mac钥匙串合成数据检查失败；未读取或输出真实凭据。")
            }
        case "reconnect-port":
            try await reconnectPort(args: args)
        case "status":
            try await status(args: args)
        case "types":
            try await types(args: args)
        case "fetch":
            try await fetch(args: args)
        default:
            try usage()
        }
    }

    /// Prints version information following CLI best practices
    static func printVersion() {
        print("""
        HealthSyncCLI v\(cliVersion)
        Build: \(cliBuildDate)
        Platform: macOS (\(ProcessInfo.processInfo.operatingSystemVersionString))

        Copyright © 2026 Marcus Neves
        License: Apache-2.0

        Source: https://github.com/mneves75/ai-health-sync-ios
        """)
    }

    static func usage() throws {
        let text = """
        HealthSyncCLI v\(cliVersion)
        Securely sync Apple HealthKit data from iPhone to Mac over local network.

        Copyright © 2026 Marcus Neves | License: Apache-2.0

        USAGE:
          healthsync <command> [options]

        COMMANDS:
          discover [--auto-scan]           Discover HealthSync devices on local network
          scan [--file <path>] [--debug-pasteboard]
                                      Scan QR code and pair (from clipboard or file)
          scan --wait [--timeout <5..600>]
                                      Wait for pairing clipboard, stop on success (default: 120s)
          scan [--wait] --paired-endpoint-only
                                      Use saved same-certificate link-local host only; no discovery or fallback
          pair --host <host> --port <port> --code <code> --fingerprint <fp> --name <name>
          pair --qr <json>                 Pair using QR JSON string
          diagnose-keychain               Test storage using disposable synthetic data (no real tokens)
          reconnect-port --port <port>     Authenticate saved endpoint, then update only its port
          status [--dry-run]               Fetch server status
          types [--dry-run]                Fetch enabled data types
          fetch --start <iso> --end <iso> --types <list> [--format csv|json] [--dry-run]  (default: csv)
                [--limit <1..1000>] [--offset <0..100000>]  (defaults: 1000, 0)
          version, --version, -v           Show version information

        QUICK START:
          1. Start the server on your iOS device
          2. Copy the QR code (tap Copy button in app)
          3. Run: healthsync scan

        EXAMPLES:
          healthsync discover --auto-scan
          healthsync scan --file ~/Desktop/qr.png
          healthsync scan --debug-pasteboard
          healthsync fetch --start 2026-01-01T00:00:00Z --end 2026-12-31T23:59:59Z --types steps > steps.csv
          healthsync fetch --start 2026-01-01T00:00:00Z --end 2026-12-31T23:59:59Z --types steps,heartRate --format json | jq

        MORE INFO:
          https://github.com/mneves75/ai-health-sync-ios
        """
        print(text)
    }

    static func discover(args: [String]) async throws {
        let options = try parseOptions(args)
        let autoScan = options["--auto-scan"] == "true"

        print("Searching for HealthSync devices on local network...")
        let results = await BonjourBrowser.discover(timeout: 5)
        if results.isEmpty {
            print("No devices found.")
            print("\nTroubleshooting:")
            print("  1. Ensure the iOS app is running and sharing is enabled")
            print("  2. Both devices must be on the same Wi-Fi network")
            print("  3. Check that no firewall is blocking mDNS/Bonjour (port 5353)")
            return
        }
        print("Found \(results.count) device(s):\n")
        for result in results {
            print("  \(result.name)")
            print("    Host: \(result.host)")
            print("    Port: \(result.port)")
            print("")
        }

        if autoScan {
            print("Auto-scan enabled, scanning QR code from clipboard...")
            print("")
            try await scan(args: args.filter { $0 != "--auto-scan" })
        } else {
            print("Use 'healthsync scan' with the QR code to pair.")
        }
    }

    static func scan(args: [String]) async throws {
        let settings = try ScanOptions(args: args)
        let options = settings.values
        let name = options["--name"] ?? "HealthSync Mac"
        let debugPasteboard = options["--debug-pasteboard"] == "true"
        if settings.wait {
            print("已授权等待配对剪贴板，最多\(Int(settings.timeout))秒；请连接USB并打开已开启半自动配对的手机App。")
            print("通用剪贴板需同一Apple账户及Wi-Fi/蓝牙/接力；按Ctrl+C取消，不启动常驻任务。")
            do {
                let reader = await MainActor.run { PairingClipboardReader() }
                try await waitForPairing(timeout: settings.timeout, read: {
                    await reader.read()
                }, pair: { payload, deadline in
                    try await pairScannedPayload(payload, name: name, deadline: deadline,
                        pairedEndpointOnly: options["--paired-endpoint-only"] == "true")
                }, onFailure: {
                    print("本次配对未成功，将等待新配对码；可在手机点击Refresh Code。不重复提交同一码。")
                })
            } catch PairingWaitError.timedOut {
                throw CLIError.requestFailed("配对等待超时，已停止；检查通用剪贴板、手机前台状态和允许的本地连接。")
            } catch let error as PairingStorageError {
                throw CLIError.requestFailed("配对已完成，但" + error.safeMessage + "请在手机刷新配对码后重试。")
            } catch PairingWaitError.saveFailed {
                throw CLIError.requestFailed("配对成功但本机保存失败，已停止；请检查钥匙串后在手机刷新配对码。")
            } catch {
                throw CLIError.requestFailed("配对等待已停止；未输出剪贴板或凭据。")
            }
            return
        }

        // Strategy: Text-first for reliable Universal Clipboard sync.
        // 1. Check clipboard for JSON text (most reliable across devices)
        // 2. Fall back to image scanning (for screenshots)
        // 3. Use file if --file option provided

        let qrPayload: String

        if debugPasteboard {
            await MainActor.run {
                debugPasteboardContents()
            }
        }

        if let filePath = options["--file"] {
            // File-based scanning
            guard let nsImage = NSImage(contentsOfFile: filePath),
                  let cgImage = nsImage.cgImage(forProposedRect: nil, context: nil, hints: nil) else {
                throw CLIError.invalidArguments("Could not load image from: \(filePath)")
            }
            print("Scanning QR code from file: \(filePath)")
            qrPayload = try detectQRCode(in: cgImage)
            print("QR code detected!")
        } else if let textPayload = await MainActor.run(body: { try? checkClipboardForJSONPayload() }) {
            // Text-first: Check for JSON pairing payload in clipboard
            // This is the most reliable method via Universal Clipboard
            qrPayload = textPayload
            print("Pairing payload found in clipboard (text)")
        } else {
            // Fall back to image scanning (for screenshots)
            let nsImage: NSImage? = await MainActor.run {
                let pasteboard = NSPasteboard.general

                // 1. Try reading as NSImage object (works for Mac screenshots)
                if let image = pasteboard.readObjects(forClasses: [NSImage.self], options: nil)?.first as? NSImage {
                    return image
                }

                // 2. Try reading raw PNG data (Universal Clipboard from iOS)
                if let data = pasteboard.data(forType: .png), let image = NSImage(data: data) {
                    return image
                }

                // 3. Try reading raw TIFF data (common macOS clipboard format)
                if let data = pasteboard.data(forType: .tiff), let image = NSImage(data: data) {
                    return image
                }

                return nil
            }

            guard let nsImage,
                  let cgImage = nsImage.cgImage(forProposedRect: nil, context: nil, hints: nil) else {
                throw CLIError.invalidArguments("""
                    No pairing data in clipboard.

                    Try one of these:
                    1. Copy from iOS app (tap Copy button) - syncs via Universal Clipboard
                    2. Screenshot the QR code on Mac (Cmd+Shift+Ctrl+4)
                    3. Use --file option: healthsync scan --file ~/Desktop/qr.png
                    """)
            }
            print("Scanning QR code from clipboard image...")
            qrPayload = try detectQRCode(in: cgImage)
            print("QR code detected!")
        }

        let payload = try decodeScanPayload(qrPayload)
        try await pairScannedPayload(payload, name: name,
            pairedEndpointOnly: options["--paired-endpoint-only"] == "true")
    }

    static func decodeScanPayload(_ text: String, now: Date = Date()) throws -> PairingPayload {
        guard text.utf8.count <= 8000 else { throw PairingWaitError.invalidPayload }
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .iso8601
        guard let payload = try? decoder.decode(PairingPayload.self, from: Data(text.utf8)),
              payload.version == "1", payload.expiresAt > now,
              (4...128).contains(payload.code.utf8.count),
              payload.code.utf8.allSatisfy({ (48...57).contains($0) || (65...90).contains($0) || (97...122).contains($0) }),
              payload.certificateFingerprint.utf8.count == 64,
              payload.certificateFingerprint.utf8.allSatisfy({
                  (48...57).contains($0) || (65...70).contains($0) || (97...102).contains($0)
              }), (try? validateFetchEndpoint(host: payload.host, port: payload.port)) != nil else {
            throw PairingWaitError.invalidPayload
        }
        return payload
    }

    static func pairingCandidates(payload: PairingPayload, discovered: [BonjourResult],
                                  saved: ClientConfig? = nil) -> [BonjourResult] {
        let local = discovered.filter { isLinkLocalPairingHost($0.host) }.sorted {
            if ($0.port == payload.port) != ($1.port == payload.port) { return $0.port == payload.port }
            return $0.host < $1.host
        }
        var previous: [BonjourResult] = []
        if let saved, saved.fingerprint.lowercased() == payload.certificateFingerprint.lowercased(),
           isLinkLocalPairingHost(saved.host) {
            previous.append(BonjourResult(name: "saved-linklocal", host: saved.host, port: saved.port))
        }
        var seen: Set<String> = []
        return (previous + local + [BonjourResult(name: "QR", host: payload.host, port: payload.port)]).filter {
            guard let host = try? validateFetchEndpoint(host: $0.host, port: $0.port) else { return false }
            return seen.insert("\(host):\($0.port)").inserted
        }
    }

    static func fixedPairingCandidate(payload: PairingPayload, saved: ClientConfig?) throws -> BonjourResult {
        guard let saved, isLinkLocalPairingHost(saved.host),
              saved.fingerprint.lowercased() == payload.certificateFingerprint.lowercased() else {
            throw CLIError.invalidArguments("固定配对要求已有同证书的链路本地端点，不回退其他地址。")
        }
        let host = try validateFetchEndpoint(host: saved.host, port: payload.port)
        return BonjourResult(name: "saved-linklocal", host: host, port: payload.port)
    }

    static func pairScannedPayload(_ payload: PairingPayload, name: String,
                                   deadline: ContinuousClock.Instant? = nil,
                                   pairedEndpointOnly: Bool = false) async throws {
        let remaining = deadline.map { remainingTime(until: $0) } ?? 60
        guard remaining > 0 else { throw PairingWaitError.timedOut }
        let candidates: [BonjourResult]
        if pairedEndpointOnly {
            candidates = [try fixedPairingCandidate(payload: payload, saved: ConfigStore.loadEndpointIfPresent())]
        } else {
            let discoveryBudget = min(6, remaining / 2)
            let discovered = await BonjourBrowser.discover(timeout: min(3, discoveryBudget), totalTimeout: discoveryBudget)
            candidates = pairingCandidates(payload: payload, discovered: discovered, saved: ConfigStore.loadEndpointIfPresent())
        }
        if !candidates.contains(where: { isLinkLocalPairingHost($0.host) }) {
            print("未获得可用的链路本地候选，将尝试二维码地址；USB插线不保证已建立网络链路。")
        }
        let pairRequest = PairRequest(code: payload.code, clientName: name)
        for candidate in candidates {
            try Task.checkCancellation()
            let budget = deadline.map { remainingTime(until: $0) } ?? 30
            guard budget > 0 else { throw PairingWaitError.timedOut }
            guard payload.expiresAt > Date() else { throw PairingWaitError.invalidPayload }
            let host = try validateFetchEndpoint(host: candidate.host, port: candidate.port)
            let linkLocal = isLinkLocalPairingHost(candidate.host)
            if candidate.name == "saved-linklocal" {
                print("尝试同证书的历史链路本地地址（仍校验当前二维码证书）…")
            } else {
                print(linkLocal ? "尝试链路本地连接（可能为USB；仍校验证书）…" : "尝试二维码中的本地地址…")
            }
            let client = HealthSyncClient(host: host, port: candidate.port, token: "", fingerprint: payload.certificateFingerprint)
            let response: PairResponse
            do {
                response = try await client.send(path: "/api/v1/pair", method: "POST", body: pairRequest,
                    authorized: false, timeout: min(10, budget))
            } catch is CancellationError {
                throw CancellationError()
            } catch {
                print(safePairingFailure(error))
                continue
            }
            guard !response.token.isEmpty, response.expiresAt > Date() else { throw PairingWaitError.failed }
            do {
                try ConfigStore.save(ClientConfig(host: host, port: candidate.port,
                    fingerprint: payload.certificateFingerprint), token: response.token)
            } catch let error as PairingStorageError {
                throw error
            } catch {
                throw PairingWaitError.saveFailed
            }
            print("配对成功，凭据仅保存到本机钥匙串；等待已停止。可使用 healthsync status 检查连接。")
            return
        }
        throw PairingWaitError.failed
    }

    @MainActor
    static func readPairingClipboard(lastImageChange: inout Int?) -> String? {
        let pasteboard = NSPasteboard.general
        if let text = try? checkClipboardForJSONPayload(), (try? decodeScanPayload(text)) != nil {
            return text
        }
        let change = pasteboard.changeCount
        guard lastImageChange != change else { return nil }
        lastImageChange = change
        let image: NSImage?
        if let object = pasteboard.readObjects(forClasses: [NSImage.self], options: nil)?.first as? NSImage {
            image = object
        } else if let data = pasteboard.data(forType: .png) ?? pasteboard.data(forType: .tiff), data.count <= 8 * 1024 * 1024 {
            image = NSImage(data: data)
        } else {
            image = nil
        }
        guard let cgImage = image?.cgImage(forProposedRect: nil, context: nil, hints: nil),
              cgImage.width <= 4096, cgImage.height <= 4096,
              let text = try? detectQRCode(in: cgImage), (try? decodeScanPayload(text)) != nil else { return nil }
        return text
    }

    static func waitForPairing(timeout: TimeInterval, pollInterval: TimeInterval = 0.5,
                               read: () async -> String?,
                               pair: (PairingPayload, ContinuousClock.Instant) async throws -> Void,
                               onFailure: () -> Void = {}) async throws {
        guard timeout.isFinite, timeout > 0, pollInterval.isFinite, pollInterval > 0 else {
            throw CLIError.invalidArguments("Invalid wait timing")
        }
        let clock = ContinuousClock()
        let deadline = clock.now.advanced(by: .seconds(timeout))
        var attempted: Set<Data> = []
        while clock.now < deadline {
            try Task.checkCancellation()
            if let text = await read(), clock.now < deadline, let payload = try? decodeScanPayload(text) {
                let key = Data(SHA256.hash(data: Data((payload.code + payload.certificateFingerprint.lowercased()).utf8)))
                if attempted.insert(key).inserted {
                    do {
                        try await pair(payload, deadline)
                        return
                    } catch is CancellationError {
                        throw CancellationError()
                    } catch let error as PairingStorageError {
                        throw error
                    } catch PairingWaitError.saveFailed {
                        throw PairingWaitError.saveFailed
                    } catch {
                        onFailure()
                    }
                }
            }
            let remaining = remainingTime(until: deadline)
            if remaining > 0 { try await clock.sleep(for: .seconds(min(pollInterval, remaining))) }
        }
        throw PairingWaitError.timedOut
    }

    /// Detects and decodes QR codes in an image using Vision framework.
    /// Uses synchronous perform() since VNImageRequestHandler blocks until completion.
    static func detectQRCode(in image: CGImage) throws -> String {
        let request = VNDetectBarcodesRequest()
        request.symbologies = [.qr]

        let handler = VNImageRequestHandler(cgImage: image, options: [:])
        try handler.perform([request])

        // Results are available directly on the request after perform() completes
        guard let results = request.results,
              let firstQR = results.first(where: { $0.symbology == .qr }),
              let payload = firstQR.payloadStringValue else {
            throw CLIError.invalidArguments("No QR code found in image. Ensure the QR code is fully visible and in focus.")
        }

        return payload
    }

    /// Checks clipboard for JSON pairing payload (text-first approach for Universal Clipboard).
    ///
    /// Universal Clipboard syncs text more reliably than images between iOS and macOS.
    /// This function checks if the clipboard contains valid JSON that can be parsed
    /// as a PairingPayload. If valid, returns the JSON string for further processing.
    ///
    /// - Returns: The JSON string if clipboard contains valid pairing payload
    /// - Throws: CLIError if clipboard doesn't contain valid pairing JSON
    @MainActor
    static func checkClipboardForJSONPayload() throws -> String {
        let pasteboard = NSPasteboard.general

        guard let text = extractTextPayload(
            stringProvider: { pasteboard.string(forType: $0) },
            dataProvider: { pasteboard.data(forType: $0) }
        ) else {
            throw CLIError.invalidArguments("No text in clipboard")
        }

        guard text.utf8.count <= 8000 else {
            throw CLIError.invalidArguments("Pairing clipboard text is too large")
        }
        // Quick check: must look like JSON object
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard trimmed.hasPrefix("{") && trimmed.hasSuffix("}") else {
            throw CLIError.invalidArguments("Clipboard text is not JSON")
        }

        // Validate it's a valid PairingPayload
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .iso8601

        guard let data = text.data(using: .utf8),
              let _ = try? decoder.decode(PairingPayload.self, from: data) else {
            throw CLIError.invalidArguments("Clipboard text is not a valid pairing payload")
        }

        return text
    }

    static func extractTextPayload(
        stringProvider: (NSPasteboard.PasteboardType) -> String?,
        dataProvider: (NSPasteboard.PasteboardType) -> Data?
    ) -> String? {
        for type in pasteboardTextTypes {
            if let value = stringProvider(type), !value.isEmpty {
                return value
            }
            if let data = dataProvider(type),
               let value = String(data: data, encoding: .utf8),
               !value.isEmpty {
                return value
            }
        }
        return nil
    }

    /// Prints pasteboard types and sizes to help debug Universal Clipboard issues.
    /// Only runs when --debug-pasteboard is provided.
    @MainActor
    static func debugPasteboardContents() {
        let pasteboard = NSPasteboard.general
        let types = pasteboard.types ?? []
        print("Pasteboard debug:")
        print("  changeCount: \(pasteboard.changeCount)")
        if types.isEmpty {
            print("  types: <none>")
            return
        }
        print("  types:")
        for type in types {
            if let string = pasteboard.string(forType: type) {
                print("    - \(type.rawValue): string (\(string.count) chars)")
            } else if let data = pasteboard.data(forType: type) {
                print("    - \(type.rawValue): data (\(data.count) bytes)")
            } else {
                print("    - \(type.rawValue): <unreadable>")
            }
        }
    }

    static func pair(args: [String]) async throws {
        let options = try parseOptions(args)
        let name = options["--name"] ?? Host.current().localizedName ?? "macOS"
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .iso8601

        let host: String
        let port: Int
        let code: String
        let fingerprint: String

        if let qr = options["--qr"] {
            let payload = try decoder.decode(PairingPayload.self, from: Data(qr.utf8))

            // Validate version for forward compatibility
            guard payload.version == "1" else {
                throw CLIError.invalidArguments("Unsupported QR code version '\(payload.version)'. Please update the CLI.")
            }

            // Validate host is local network to prevent SSRF attacks
            guard isLocalNetworkHost(payload.host) else {
                throw CLIError.invalidArguments("Host must be on local network (got: \(payload.host))")
            }

            // Validate code hasn't expired
            if payload.expiresAt < Date() {
                throw CLIError.invalidArguments("Pairing code has expired. Generate a new one on the iOS app.")
            }

            host = payload.host
            port = payload.port
            code = payload.code
            fingerprint = payload.certificateFingerprint
        } else {
            guard let hostValue = options["--host"],
                  let portValue = options["--port"],
                  let codeValue = options["--code"],
                  let fingerprintValue = options["--fingerprint"] else {
                throw CLIError.invalidArguments("Missing pair arguments")
            }

            // Validate host is local network to prevent SSRF attacks
            guard isLocalNetworkHost(hostValue) else {
                throw CLIError.invalidArguments("Host must be on local network (got: \(hostValue))")
            }

            // Validate port is a valid number in range
            guard let portNum = Int(portValue), (1...65535).contains(portNum) else {
                throw CLIError.invalidArguments("Port must be a number between 1 and 65535 (got: \(portValue))")
            }

            host = hostValue
            port = portNum
            code = codeValue
            fingerprint = fingerprintValue
        }

        let validatedHost = try validateFetchEndpoint(host: host, port: port)
        let pairRequest = PairRequest(code: code, clientName: name)
        let client = HealthSyncClient(host: validatedHost, port: port, token: "", fingerprint: fingerprint)
        let response: PairResponse = try await client.send(path: "/api/v1/pair", method: "POST", body: pairRequest, authorized: false)

        let config = ClientConfig(host: validatedHost, port: port, fingerprint: fingerprint)
        try ConfigStore.save(config, token: response.token)
        print("Paired. Token stored in Keychain. Expires at \(response.expiresAt).")
    }

    static func reconnectPortValue(_ args: [String]) throws -> Int {
        guard args.count == 2, args[0] == "--port", let port = Int(args[1]),
              (1...65535).contains(port) else {
            throw CLIError.invalidArguments("Use reconnect-port --port <1..65535>")
        }
        return port
    }

    static func reconnectPort(args: [String]) async throws {
        let port = try reconnectPortValue(args)
        guard let config = ConfigStore.loadEndpointIfPresent(), isLinkLocalPairingHost(config.host),
              config.host.hasPrefix("[fe80:"), config.host.contains("%25") else {
            throw CLIError.invalidArguments("USB reconnect requires an existing scoped IPv6 pairing")
        }
        let token = try KeychainStore.loadToken(for: config.host)
        let client = HealthSyncClient(host: config.host, port: port, token: token, fingerprint: config.fingerprint)
        let response: StatusResponse = try await client.send(path: "/api/v1/status", method: "GET",
            body: EmptyBody(), authorized: true, timeout: 5)
        guard ["ok", "ready", "running"].contains(response.status.lowercased()) else {
            throw CLIError.requestFailed("Phone sharing is not ready")
        }
        try ConfigStore.updatePort(config, port: port)
        print("{\"status\":\"ok\",\"paired\":true}")
    }

    static func status(args: [String]) async throws {
        let options = try parseOptions(args)
        if options["--dry-run"] == "true" {
            print("Dry run: would call /api/v1/status")
            return
        }
        let (config, token) = try ConfigStore.load()
        let client = HealthSyncClient(host: config.host, port: config.port, token: token, fingerprint: config.fingerprint)
        let response: StatusResponse = try await client.send(path: "/api/v1/status", method: "GET", body: EmptyBody(), authorized: true)

        // Format status with emoji indicator
        let statusIcon: String
        let statusText: String
        switch response.status.lowercased() {
        case "ok", "ready", "running":
            statusIcon = "✅"
            statusText = "Paired"
        case "error", "failed":
            statusIcon = "❌"
            statusText = "Error"
        default:
            statusIcon = "⚠️"
            statusText = response.status.capitalized
        }

        // Format fingerprint for display (show first 12 chars)
        let shortFingerprint = config.fingerprint.isEmpty ? "Unknown" : "SHA256:\(config.fingerprint.prefix(12))..."

        // Count data types
        let typeCount = response.enabledTypes.count
        let typesSummary = typeCount == 1 ? "1 data type" : "\(typeCount) data types"

        print("📡 Connection Status: \(statusIcon) \(statusText)")
        print("📱 Device: \(response.deviceName)")
        print("🔒 Secure: Yes (mTLS)")
        print("🔐 Fingerprint: \(shortFingerprint)")
        print("📊 Enabled: \(typesSummary)")

        // Show version info
        print("📦 Version: \(response.version)")
    }

    static func types(args: [String]) async throws {
        let options = try parseOptions(args)
        if options["--dry-run"] == "true" {
            print("Dry run: would call /api/v1/health/types")
            return
        }
        let (config, token) = try ConfigStore.load()
        let client = HealthSyncClient(host: config.host, port: config.port, token: token, fingerprint: config.fingerprint)
        let response: TypesResponse = try await client.send(path: "/api/v1/health/types", method: "GET", body: EmptyBody(), authorized: true)
        print(response.enabledTypes.map { $0.rawValue }.joined(separator: ", "))
    }

    static func fetch(args: [String]) async throws {
        let options = try parseOptions(args)
        let request = try parseFetchRequest(options)

        // 输出格式默认仍为 CSV。
        let formatString = options["--format"]?.lowercased() ?? "csv"
        let outputFormat: OutputFormat
        switch formatString {
        case "csv":
            outputFormat = .csv
        case "json":
            outputFormat = .json
        default:
            throw CLIError.invalidArguments("Invalid format '\(formatString)'. Use 'csv' or 'json'.")
        }

        if options["--dry-run"] == "true" {
            print("Dry run: would call /api/v1/health/data for \(request.types.map { $0.rawValue }.joined(separator: ","))")
            return
        }

        let (config, token) = try ConfigStore.load()
        let host = try validateFetchEndpoint(host: config.host, port: config.port)
        let client = HealthSyncClient(host: host, port: config.port, token: token, fingerprint: config.fingerprint)
        let response: HealthDataResponse = try await client.send(path: "/api/v1/health/data", method: "POST", body: request, authorized: true)
        try validateFetchResponse(response)

        switch outputFormat {
        case .json:
            try printJSON(response)
        case .csv:
            printCSV(response.samples)
        }
    }

    /// Output format for fetch command
    enum OutputFormat {
        case json
        case csv
    }

    /// 输出供分页同步器解析的 JSON，编码失败时返回错误。
    private static func printJSON(_ response: HealthDataResponse) throws {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
        encoder.dateEncodingStrategy = .iso8601
        let data = try encoder.encode(FetchJSONOutput(response: response))
        print(String(decoding: data, as: UTF8.self))
    }

    /// Prints samples as CSV with semicolon separator
    /// Header: id;type;value;unit;startDate;endDate;sourceName
    private static func printCSV(_ samples: [HealthSampleDTO]) {
        let dateFormatter = ISO8601DateFormatter()
        dateFormatter.formatOptions = [.withInternetDateTime]

        // Print header
        print("id;type;value;unit;startDate;endDate;sourceName")

        // Print each sample as a CSV row
        for sample in samples {
            let startDateStr = dateFormatter.string(from: sample.startDate)
            let endDateStr = dateFormatter.string(from: sample.endDate)
            // Escape semicolons in source name if present
            let escapedSource = sample.sourceName.replacingOccurrences(of: ";", with: "\\;")
            print("\(sample.id);\(sample.type);\(sample.value);\(sample.unit);\(startDateStr);\(endDateStr);\(escapedSource)")
        }
    }
}

struct ConfigStore {
    static func loadEndpointIfPresent() -> ClientConfig? {
        let directory = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".healthsync")
        let dirFD = open(directory.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
        guard dirFD >= 0 else { return nil }
        defer { close(dirFD) }
        var dirInfo = stat()
        guard fstat(dirFD, &dirInfo) == 0, dirInfo.st_uid == getuid(), dirInfo.st_mode & 0o022 == 0 else { return nil }
        let fd = openat(dirFD, "config.json", O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
        guard fd >= 0 else { return nil }
        let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        defer { try? handle.close() }
        var info = stat()
        guard fstat(fd, &info) == 0, info.st_mode & S_IFMT == S_IFREG,
              info.st_uid == getuid(), info.st_mode & 0o022 == 0, info.st_size > 0, info.st_size <= 8192,
              let data = try? handle.read(upToCount: 8193), data.count <= 8192,
              let config = try? JSONDecoder().decode(ClientConfig.self, from: data),
              (try? validateFetchEndpoint(host: config.host, port: config.port)) != nil else { return nil }
        return config
    }

    static func configURL() throws -> URL {
        let home = FileManager.default.homeDirectoryForCurrentUser
        let dir = home.appendingPathComponent(".healthsync", isDirectory: true)
        if !FileManager.default.fileExists(atPath: dir.path) {
            try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
            try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: dir.path)
        } else {
            try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: dir.path)
        }
        return dir.appendingPathComponent("config.json")
    }

    static func save(_ config: ClientConfig, token: String) throws {
        let data: Data
        let url: URL
        do {
            let encoder = JSONEncoder()
            encoder.outputFormatting = [.prettyPrinted]
            data = try encoder.encode(config)
            url = try configURL()
        } catch {
            throw PairingStorageError.configFile
        }
        try persist(storeToken: { try KeychainStore.saveToken(token, for: config.host) }, writeConfig: {
            do {
                try data.write(to: url, options: [.atomic])
                try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: url.path)
            } catch {
                throw PairingStorageError.configFile
            }
        })
    }

    static func persist(storeToken: () throws -> Void, writeConfig: () throws -> Void) throws {
        try storeToken()
        try writeConfig()
    }

    static func updatePort(_ original: ClientConfig, port: Int) throws {
        guard let current = loadEndpointIfPresent(), current.host == original.host,
              current.port == original.port, current.fingerprint == original.fingerprint else {
            throw PairingStorageError.configFile
        }
        if port == original.port { return }
        let directory = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".healthsync")
        let dirFD = open(directory.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
        guard dirFD >= 0 else { throw PairingStorageError.configFile }
        defer { close(dirFD) }
        var info = stat()
        guard fstat(dirFD, &info) == 0, info.st_uid == getuid(), (info.st_mode & 0o077) == 0 else {
            throw PairingStorageError.configFile
        }
        let name = ".reconnect-\(UUID().uuidString)"
        let fd = openat(dirFD, name, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, 0o600)
        guard fd >= 0 else { throw PairingStorageError.configFile }
        defer { close(fd); unlinkat(dirFD, name, 0) }
        let data = try JSONEncoder().encode(ClientConfig(host: original.host, port: port, fingerprint: original.fingerprint))
        let written = data.withUnsafeBytes { write(fd, $0.baseAddress, data.count) }
        guard written == data.count, fsync(fd) == 0, renameat(dirFD, name, dirFD, "config.json") == 0 else {
            throw PairingStorageError.configFile
        }
    }

    static func load() throws -> (config: ClientConfig, token: String) {
        guard let config = loadEndpointIfPresent() else { throw CLIError.missingConfig }
        let token = try KeychainStore.loadToken(for: config.host)
        return (config, token)
    }
}

enum KeychainStore {
    private static let service = "org.mvneves.healthsync.cli"

    static func saveToken(_ token: String, for host: String) throws {
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: "token-\(host)"
        ]
        let attributes: [String: Any] = [
            kSecValueData as String: Data(token.utf8),
            kSecAttrAccessible as String: kSecAttrAccessibleWhenUnlocked
        ]
        try upsert(update: { SecItemUpdate(query as CFDictionary, attributes as CFDictionary) },
            add: { SecItemAdd(query.merging(attributes) { _, new in new } as CFDictionary, nil) })
    }

    static func upsert(update: () -> OSStatus, add: () -> OSStatus) throws {
        let status = update()
        if status == errSecSuccess { return }
        guard status == errSecItemNotFound else { throw PairingStorageError.keychain(status) }
        let added = add()
        if added == errSecDuplicateItem {
            let retry = update()
            guard retry == errSecSuccess else { throw PairingStorageError.keychain(retry) }
        } else if added != errSecSuccess {
            throw PairingStorageError.keychain(added)
        }
    }

    static func loadToken(for host: String) throws -> String {
        let account = "token-\(host)"
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
            kSecReturnData as String: true,
            kSecMatchLimit as String: kSecMatchLimitOne
        ]

        var item: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &item)
        guard status == errSecSuccess else {
            throw CLIError.missingConfig
        }
        guard let data = item as? Data, let token = String(data: data, encoding: .utf8) else {
            throw CLIError.missingConfig
        }
        return token
    }

    static func deleteToken(for host: String) {
        let account = "token-\(host)"
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account
        ]
        SecItemDelete(query as CFDictionary)
    }
}

struct HealthSyncClient {
    let host: String
    let port: Int
    let token: String
    let fingerprint: String

    func send<Response: Decodable, Body: Encodable>(path: String, method: String, body: Body,
                                                   authorized: Bool, timeout: TimeInterval? = nil) async throws -> Response {
        try Task.checkCancellation()
        guard ["/api/v1/pair", "/api/v1/status", "/api/v1/health/types", "/api/v1/health/data"].contains(path) else {
            throw CLIError.invalidArguments("Unsupported HealthSync API path")
        }
        let validatedHost = try validateFetchEndpoint(host: host, port: port)
        if authorized, let allowed = ProcessInfo.processInfo.environment["HEALTHSYNC_PAIRED_HOST"], !allowed.isEmpty {
            guard validatedHost == (try validateFetchEndpoint(host: allowed, port: port)) else {
                throw CLIError.invalidArguments("Paired endpoint does not match the allowed phone")
            }
        }
        guard let url = URL(string: "https://\(validatedHost):\(port)\(path)") else {
            throw CLIError.invalidArguments("Invalid host or path format")
        }
        var request = URLRequest(url: url)
        request.httpMethod = method
        if method != "GET" {
            let encoder = JSONEncoder()
            encoder.dateEncodingStrategy = .iso8601
            request.httpBody = try encoder.encode(body)
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        if authorized {
            request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        }

        let delegate = PinnedSessionDelegate(expectedFingerprint: fingerprint)
        let sessionConfig: URLSessionConfiguration = {
            let c = URLSessionConfiguration.ephemeral
            c.timeoutIntervalForRequest = timeout ?? 30
            c.timeoutIntervalForResource = timeout ?? 60
            c.urlCache = nil
            c.connectionProxyDictionary = [:]
            return c
        }()
        let session = URLSession(configuration: sessionConfig, delegate: delegate, delegateQueue: nil)
        defer { session.invalidateAndCancel() }
        let (data, response) = try await session.data(for: request)
        guard let http = response as? HTTPURLResponse else {
            throw CLIError.requestFailed("Missing HTTP response")
        }
        let okStatus = (200...299).contains(http.statusCode) || (path == "/api/v1/health/data" && http.statusCode == 423)
        guard okStatus else {
            if path == "/api/v1/pair" {
                throw PairRequestFailure.httpStatus(http.statusCode)
            }
            if path == "/api/v1/health/data" {
                // 拉取失败时不把可能含样本的响应正文写入错误输出。
                throw CLIError.requestFailed("Fetch failed with HTTP \(http.statusCode)")
            }
            throw CLIError.requestFailed("Request failed with HTTP \(http.statusCode)")
        }
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .iso8601
        return try decoder.decode(Response.self, from: data)
    }
}

final class PinnedSessionDelegate: NSObject, URLSessionDelegate, URLSessionTaskDelegate {
    func urlSession(_ session: URLSession, task: URLSessionTask,
                    willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest,
                    completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }

    private let expectedFingerprint: String

    init(expectedFingerprint: String) {
        self.expectedFingerprint = expectedFingerprint.lowercased()
    }

    func urlSession(_ session: URLSession, didReceive challenge: URLAuthenticationChallenge, completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        guard let trust = challenge.protectionSpace.serverTrust,
              let certificate = (SecTrustCopyCertificateChain(trust) as? [SecCertificate])?.first else {
            completionHandler(.cancelAuthenticationChallenge, nil)
            return
        }
        let data = SecCertificateCopyData(certificate) as Data
        let fingerprint = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
        if fingerprint == expectedFingerprint {
            completionHandler(.useCredential, URLCredential(trust: trust))
        } else {
            completionHandler(.cancelAuthenticationChallenge, nil)
        }
    }
}

struct BonjourResult: Sendable {
    let name: String
    let host: String
    let port: Int
}

/// Thread-safe state container for Bonjour discovery.
/// Uses NSLock to safely manage mutable state across callbacks.
private final class BonjourDiscoveryState: @unchecked Sendable {
    private let lock = NSLock()
    private var _collected: [NWEndpoint] = []
    private var _isFinished = false
    private var _continuation: CheckedContinuation<[NWEndpoint], Never>?

    func setContinuation(_ continuation: CheckedContinuation<[NWEndpoint], Never>) {
        lock.lock()
        _continuation = continuation
        lock.unlock()
    }

    func addEndpoint(_ endpoint: NWEndpoint) {
        lock.lock()
        if !_collected.contains(where: { $0 == endpoint }) {
            _collected.append(endpoint)
        }
        lock.unlock()
    }

    func finish() {
        lock.lock()
        guard !_isFinished else {
            lock.unlock()
            return
        }
        _isFinished = true
        let results = _collected
        let cont = _continuation
        lock.unlock()
        cont?.resume(returning: results)
    }
}

/// Thread-safe state container for service resolution.
private final class ServiceResolutionState: @unchecked Sendable {
    private let lock = NSLock()
    private var _hasResumed = false
    private var _continuation: CheckedContinuation<BonjourResult?, Never>?
    private let name: String

    init(name: String) {
        self.name = name
    }

    func setContinuation(_ continuation: CheckedContinuation<BonjourResult?, Never>) {
        lock.lock()
        _continuation = continuation
        lock.unlock()
    }

    func finish(host: String, port: Int) {
        lock.lock()
        guard !_hasResumed else {
            lock.unlock()
            return
        }
        _hasResumed = true
        let cont = _continuation
        lock.unlock()
        cont?.resume(returning: BonjourResult(name: name, host: host, port: port))
    }

    func finishNil() {
        lock.lock()
        guard !_hasResumed else {
            lock.unlock()
            return
        }
        _hasResumed = true
        let cont = _continuation
        lock.unlock()
        cont?.resume(returning: nil)
    }
}

/// Modern Bonjour discovery using Network framework (NWBrowser).
/// Unlike the deprecated NetServiceBrowser, NWBrowser works correctly with Swift Concurrency
/// and doesn't require a RunLoop to deliver callbacks.
enum BonjourBrowser {
    static func discover(timeout: TimeInterval, totalTimeout: TimeInterval? = nil) async -> [BonjourResult] {
        guard timeout > 0, timeout.isFinite, !Task.isCancelled else { return [] }
        let deadline = totalTimeout.map { ContinuousClock().now.advanced(by: .seconds($0)) }
        // Create browser for HealthSync service type
        let parameters = NWParameters()
        parameters.includePeerToPeer = true
        let browser = NWBrowser(for: .bonjour(type: "_healthsync._tcp", domain: "local."), using: parameters)

        let state = BonjourDiscoveryState()

        let services = await withCheckedContinuation { (continuation: CheckedContinuation<[NWEndpoint], Never>) in
            state.setContinuation(continuation)

            browser.browseResultsChangedHandler = { results, _ in
                for result in results {
                    state.addEndpoint(result.endpoint)
                }
            }

            browser.stateUpdateHandler = { browserState in
                switch browserState {
                case .failed(let error):
                    AppLoggers.network.error("Browser failed: \(error.localizedDescription)")
                    state.finish()
                case .cancelled:
                    state.finish()
                default:
                    break
                }
            }

            browser.start(queue: .global(qos: .userInitiated))

            // Wait for timeout then return collected services
            DispatchQueue.global().asyncAfter(deadline: .now() + timeout) {
                browser.cancel()
                state.finish()
            }
        }

        // Resolve all discovered services in parallel for faster results.
        // Each resolution has a 3-second timeout, so parallel execution
        // significantly improves performance with multiple devices.
        return await withTaskGroup(of: BonjourResult?.self) { group in
            for endpoint in services.prefix(32) {
                if case let .service(name, _, _, _) = endpoint {
                    group.addTask {
                        let budget = deadline.map { min(3, remainingTime(until: $0)) } ?? 3
                        guard budget > 0, !Task.isCancelled else { return nil }
                        return await resolveService(endpoint: endpoint, name: name, timeout: budget)
                    }
                }
            }

            var results: [BonjourResult] = []
            for await result in group {
                if let resolved = result {
                    results.append(resolved)
                }
            }
            return results
        }
    }

    /// Resolves a service endpoint to get the actual IP address and port.
    /// Creates a brief connection to trigger resolution, then extracts the address.
    private static func resolveService(endpoint: NWEndpoint, name: String, timeout: TimeInterval = 3) async -> BonjourResult? {
        let state = ServiceResolutionState(name: name)

        return await withCheckedContinuation { continuation in
            state.setContinuation(continuation)

            let connection = NWConnection(to: endpoint, using: .tcp)

            connection.stateUpdateHandler = { connState in
                switch connState {
                case .ready:
                    // Connection established - extract the resolved address
                    if let path = connection.currentPath,
                       let remoteEndpoint = path.remoteEndpoint,
                       case let .hostPort(host, port) = remoteEndpoint {
                        let hostString = formatHost(host)
                        connection.cancel()
                        state.finish(host: hostString, port: Int(port.rawValue))
                    } else {
                        connection.cancel()
                        state.finishNil()
                    }

                case .failed, .cancelled:
                    state.finishNil()

                default:
                    break
                }
            }

            connection.start(queue: .global(qos: .userInitiated))

            DispatchQueue.global().asyncAfter(deadline: .now() + timeout) {
                connection.cancel()
                state.finishNil()
            }
        }
    }

    /// Formats an NWEndpoint.Host to a string suitable for connection.
    private static func formatHost(_ host: NWEndpoint.Host) -> String {
        switch host {
        case .ipv4(let addr):
            return "\(addr)"
        case .ipv6(let addr):
            return "\(addr)"
        case .name(let hostname, _):
            return hostname
        @unknown default:
            return "unknown"
        }
    }
}

// Simple logger for CLI (mirrors iOS pattern)
private enum AppLoggers {
    static let network = CLILogger(category: "network")
}

private struct CLILogger {
    let category: String

    func error(_ message: String) {
        fputs("[\(category)] ERROR: \(message)\n", stderr)
    }

    func info(_ message: String) {
        // Silent in production, could be enabled with --verbose flag
    }
}

struct EmptyBody: Encodable {}

/// Formats a host string for use inside a URL authority.
/// - IPv4 link-local may carry a zone suffix (169.254.x%en9) -> strip it.
/// - IPv6 link-local must be bracketed and have its zone percent-escaped
///   (fe80::1%en9 -> [fe80::1%25en9]) or URLSession rejects the URL.
func formatHostForURL(_ host: String) -> String {
    if host.contains(":") {
        let bracketed = host.hasPrefix("[") && host.hasSuffix("]")
        let address = bracketed ? String(host.dropFirst().dropLast()) : host
        // 已经 URL 转义的括号地址必须保持幂等，不能丢失 zone 或结束括号。
        if bracketed && address.contains("%25") { return host }
        let escaped = address.replacingOccurrences(of: "%", with: "%25")
        return "[\(escaped)]"
    }
    // Strip interface zone from IPv4 link-local (169.254.x%en9 -> 169.254.x).
    return host.split(separator: "%").first.map(String.init) ?? host
}

func isLocalNetworkHost(_ host: String) -> Bool {
    // 在移除 zone 前拒绝 URL 组成部分，避免格式化掩盖非法输入。
    guard !host.isEmpty,
          host.utf8.allSatisfy({ (33...126).contains($0) }),
          !host.contains(where: { "/\\@?#".contains($0) }) else {
        return false
    }
    var address = host
    let bracketed = host.hasPrefix("[") || host.hasSuffix("]")
    if bracketed {
        guard host.hasPrefix("["), host.hasSuffix("]") else { return false }
        address = String(host.dropFirst().dropLast())
        guard address.contains(":") else { return false }
    }
    let parts = address.split(separator: "%", omittingEmptySubsequences: false)
    guard parts.count <= 2 else { return false }
    if parts.count == 2 {
        let zone = parts[1]
        guard !zone.isEmpty,
              zone.utf8.allSatisfy({
                  (65...90).contains($0) || (97...122).contains($0)
                      || (48...57).contains($0) || [45, 46, 95, 126].contains($0)
              }) else { return false }
    }
    address = String(parts[0])
    if let ipv4 = IPv4Address(address) {
        let octets = address.split(separator: ".", omittingEmptySubsequences: false)
        guard !bracketed, octets.count == 4,
              octets.allSatisfy({ !$0.isEmpty && $0.utf8.allSatisfy({ (48...57).contains($0) }) && UInt8($0) != nil }) else { return false }
        let bytes = Array(ipv4.rawValue)
        return bytes[0] == 10 || bytes[0] == 127
            || (bytes[0] == 172 && (16...31).contains(bytes[1]))
            || (bytes[0] == 192 && bytes[1] == 168)
            || (bytes[0] == 169 && bytes[1] == 254)
    }
    if let ipv6 = IPv6Address(address) {
        let bytes = Array(ipv6.rawValue)
        return (bytes.dropLast().allSatisfy { $0 == 0 } && bytes.last == 1)
            || (bytes[0] == 0xfe && bytes[1] & 0xc0 == 0x80)
    }
    guard !bracketed, parts.count == 1 else { return false }
    let lowercaseHost = host.lowercased()
    guard lowercaseHost == "localhost" || lowercaseHost.hasSuffix(".local") || lowercaseHost.hasSuffix(".local.") else {
        return false
    }
    let name = lowercaseHost.hasSuffix(".") ? String(lowercaseHost.dropLast()) : lowercaseHost
    return name.utf8.count <= 253
        && name.split(separator: ".", omittingEmptySubsequences: false).allSatisfy { label in
            !label.isEmpty && label.utf8.count <= 63 && label.first != "-" && label.last != "-"
                && label.utf8.allSatisfy { (97...122).contains($0) || (48...57).contains($0) || $0 == 45 }
        }
}

func parseOptions(_ args: [String]) throws -> [String: String] {
    var options: [String: String] = [:]
    var index = 0
    while index < args.count {
        let key = args[index]
        guard key.starts(with: "--") else {
            index += 1
            continue
        }
        let valueIndex = index + 1
        if valueIndex >= args.count || args[valueIndex].starts(with: "--") {
            options[key] = "true"
            index += 1
        } else {
            options[key] = args[valueIndex]
            index += 2
        }
    }
    return options
}

func parseFetchRequest(_ options: [String: String]) throws -> HealthDataRequest {
    guard let startString = options["--start"],
          let endString = options["--end"],
          let typesString = options["--types"] else {
        throw CLIError.invalidArguments("Missing fetch arguments")
    }

    func parseInteger(_ key: String, defaultValue: Int, range: ClosedRange<Int>) throws -> Int {
        guard let value = options[key] else { return defaultValue }
        guard !value.isEmpty,
              value.utf8.allSatisfy({ (48...57).contains($0) }),
              let number = Int(value), range.contains(number) else {
            throw CLIError.invalidArguments("\(key) must be an integer between \(range.lowerBound) and \(range.upperBound)")
        }
        return number
    }

    let limit = try parseInteger("--limit", defaultValue: 1000, range: 1...1000)
    let offset = try parseInteger("--offset", defaultValue: 0, range: 0...100000)
    let formatter = ISO8601DateFormatter()
    formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
    let startDate = formatter.date(from: startString) ?? ISO8601DateFormatter().date(from: startString)
    let endDate = formatter.date(from: endString) ?? ISO8601DateFormatter().date(from: endString)
    guard let startDate, let endDate else {
        throw CLIError.invalidArguments("Invalid date format")
    }
    guard startDate < endDate else {
        throw CLIError.invalidArguments("--start must be earlier than --end")
    }

    let types = typesString.split(separator: ",").compactMap { HealthDataType(rawValue: String($0)) }
    guard !types.isEmpty else { throw CLIError.invalidArguments("No valid types") }
    return HealthDataRequest(startDate: startDate, endDate: endDate, types: types, limit: limit, offset: offset)
}

func validateFetchEndpoint(host: String, port: Int) throws -> String {
    guard (1...65535).contains(port), isLocalNetworkHost(host) else {
        throw CLIError.invalidArguments("Fetch requires a valid local network host and port")
    }
    let formattedHost = formatHostForURL(host)
    guard let components = URLComponents(string: "https://\(formattedHost):\(port)"),
          components.host != nil, components.port == port,
          components.user == nil, components.password == nil,
          components.path.isEmpty, components.query == nil, components.fragment == nil else {
        throw CLIError.invalidArguments("Fetch requires a valid local network host and port")
    }
    return formattedHost
}

func validateFetchResponse(_ response: HealthDataResponse) throws {
    guard response.status == .ok else {
        let message = response.message.map { ": \($0)" } ?? ""
        throw CLIError.requestFailed("Fetch returned \(response.status.rawValue)\(message)")
    }
}

struct FetchJSONOutput: Encodable {
    let response: HealthDataResponse

    enum CodingKeys: String, CodingKey {
        case status, count, samples, hasMore, message, returnedCount
    }

    func encode(to encoder: Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(response.status.rawValue, forKey: .status)
        try container.encode(response.samples.count, forKey: .count)
        try container.encode(response.samples, forKey: .samples)
        // 旧版未提供分页信息时保留 null，不错误宣称已经拉取完毕。
        try container.encode(response.hasMore, forKey: .hasMore)
        try container.encode(response.message, forKey: .message)
        try container.encode(response.returnedCount ?? response.samples.count, forKey: .returnedCount)
    }
}

// Shared models mirroring iOS definitions.
struct HealthDataRequest: Codable {
    let startDate: Date
    let endDate: Date
    let types: [HealthDataType]
    let limit: Int?
    let offset: Int?
}

struct HealthDataResponse: Codable {
    let status: HealthDataStatus
    let samples: [HealthSampleDTO]
    let message: String?
    let hasMore: Bool?
    let returnedCount: Int?
}

struct StatusResponse: Codable {
    let status: String
    let version: String
    let deviceName: String
    let enabledTypes: [HealthDataType]
    let serverTime: Date
}

struct TypesResponse: Codable {
    let enabledTypes: [HealthDataType]
}

struct PairRequest: Codable {
    let code: String
    let clientName: String
}

struct PairResponse: Codable {
    let token: String
    let expiresAt: Date
}

struct HealthSampleDTO: Codable {
    let id: UUID
    let type: String
    let value: Double
    let unit: String
    let startDate: Date
    let endDate: Date
    let sourceName: String
    let metadata: [String: String]?
}

enum HealthDataStatus: String, Codable {
    case ok
    case noPermission
    case locked
    case error
}

enum HealthDataType: String, CaseIterable, Codable {
    case steps
    case distanceWalkingRunning
    case distanceCycling
    case activeEnergyBurned
    case basalEnergyBurned
    case exerciseTime
    case standHours
    case flightsClimbed
    case workouts
    case heartRate
    case restingHeartRate
    case walkingHeartRateAverage
    case heartRateVariability
    case bloodPressureSystolic
    case bloodPressureDiastolic
    case bloodOxygen
    case respiratoryRate
    case bodyTemperature
    case vo2Max
    case sleepAnalysis
    case sleepInBed
    case sleepAsleep
    case sleepAwake
    case sleepREM
    case sleepCore
    case sleepDeep
    case weight
    case height
    case bodyMassIndex
    case bodyFatPercentage
    case leanBodyMass
}
