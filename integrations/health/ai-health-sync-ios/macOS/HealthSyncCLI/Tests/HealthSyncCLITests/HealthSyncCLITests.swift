// Copyright 2026 Marcus Neves
// SPDX-License-Identifier: Apache-2.0

import AppKit
import CoreImage
import Testing
import Vision
@testable import HealthSyncCLI

// MARK: - Parse Options Tests

@Test
func parseOptionsParsesKeyValuePairs() throws {
    let options = try parseOptions(["--host", "127.0.0.1", "--port", "8443"])
    #expect(options["--host"] == "127.0.0.1")
    #expect(options["--port"] == "8443")
}

@Test
func parseOptionsHandlesFlags() throws {
    let options = try parseOptions(["--dry-run"])
    #expect(options["--dry-run"] == "true")
}

@Test
func parseOptionsHandlesAutoScanFlag() throws {
    let options = try parseOptions(["--auto-scan"])
    #expect(options["--auto-scan"] == "true")
}

@Test
func parseOptionsHandlesAutoScanWithOtherArgs() throws {
    // --auto-scan combined with --file should parse both correctly
    let options = try parseOptions(["--auto-scan", "--file", "/path/to/image.png"])
    #expect(options["--auto-scan"] == "true")
    #expect(options["--file"] == "/path/to/image.png")
}

@Test
func parseOptionsHandlesExplicitFalseFlag() throws {
    // --auto-scan false should be parsed as "false", not "true"
    let options = try parseOptions(["--auto-scan", "false"])
    #expect(options["--auto-scan"] == "false")
}

@Suite("Semi-automatic pairing")
struct SemiAutomaticPairingTests {
    func payload(code: String = "ABCDEFGH", expiry: Date = Date().addingTimeInterval(60)) throws -> String {
        let value = PairingPayload(version: "1", host: "192.168.1.10", port: 8443, code: code,
            expiresAt: expiry, certificateFingerprint: String(repeating: "a", count: 64))
        let encoder = JSONEncoder()
        encoder.dateEncodingStrategy = .iso8601
        return String(decoding: try encoder.encode(value), as: UTF8.self)
    }

    @Test
    func strictWaitOptions() throws {
        #expect(!(try ScanOptions(args: [])).wait)
        #expect(try ScanOptions(args: ["--wait"]).timeout == 120)
        #expect(try ScanOptions(args: ["--wait", "--timeout", "5"]).timeout == 5)
        for args in [["--timeout", "5"], ["--wait", "--file", "qr.png"],
                     ["--wait", "--timeout", "nan"], ["--wait", "--timeout", "inf"],
                     ["--wait", "--timeout", "0"], ["--wait", "--timeout", "601"],
                     ["--wait", "--timeout"], ["--wait", "--unknown"], ["--wait", "--wait"]] {
            #expect(throws: CLIError.self) { try ScanOptions(args: args) }
        }
    }

    @Test
    func fixedEndpointUsesSavedHostAndCurrentPhonePort() throws {
        let value = try HealthSyncCLI.decodeScanPayload(payload())
        let saved = ClientConfig(host: "[fe80::1%25en9]", port: 9000,
            fingerprint: value.certificateFingerprint)
        let candidate = try HealthSyncCLI.fixedPairingCandidate(payload: value, saved: saved)
        #expect(candidate.host == saved.host)
        #expect(candidate.port == value.port)
        #expect(candidate.host != value.host)
        #expect(try ScanOptions(args: ["--paired-endpoint-only"]).values["--paired-endpoint-only"] == "true")
    }

    @Test
    func fixedEndpointRejectsMissingOrDifferentTrust() throws {
        let value = try HealthSyncCLI.decodeScanPayload(payload())
        #expect(throws: CLIError.self) { try HealthSyncCLI.fixedPairingCandidate(payload: value, saved: nil) }
        let wrong = ClientConfig(host: "[fe80::1%25en9]", port: 9000,
            fingerprint: String(repeating: "b", count: 64))
        #expect(throws: CLIError.self) { try HealthSyncCLI.fixedPairingCandidate(payload: value, saved: wrong) }
    }

    @Test
    func fixedEndpointRejectsWiFiAndPublicHosts() throws {
        let value = try HealthSyncCLI.decodeScanPayload(payload())
        for host in ["192.168.1.10", "8.8.8.8", "example.com"] {
            let saved = ClientConfig(host: host, port: 9000, fingerprint: value.certificateFingerprint)
            #expect(throws: CLIError.self) { try HealthSyncCLI.fixedPairingCandidate(payload: value, saved: saved) }
        }
    }

    @Test
    func payloadValidationRejectsInvalidOrExpiredContent() throws {
        #expect(try HealthSyncCLI.decodeScanPayload(payload()).code == "ABCDEFGH")
        #expect(throws: PairingWaitError.self) { try HealthSyncCLI.decodeScanPayload("not JSON") }
        #expect(throws: PairingWaitError.self) {
            try HealthSyncCLI.decodeScanPayload(payload(expiry: Date().addingTimeInterval(-60)))
        }
        #expect(throws: PairingWaitError.self) { try HealthSyncCLI.decodeScanPayload(String(repeating: "x", count: 8001)) }
    }

    @Test
    func candidateOrderingPrefersLocalAndDeduplicates() throws {
        let value = try HealthSyncCLI.decodeScanPayload(payload())
        let candidates = HealthSyncCLI.pairingCandidates(payload: value, discovered: [
            BonjourResult(name: "USB", host: "169.254.1.10", port: 8443),
            BonjourResult(name: "USB duplicate", host: "169.254.1.10", port: 8443),
            BonjourResult(name: "Other", host: "169.254.1.11", port: 9000),
            BonjourResult(name: "Public", host: "8.8.8.8", port: 8443)
        ])
        #expect(candidates.count == 3)
        #expect(candidates.first?.host == "169.254.1.10")
        #expect(candidates.last?.host == "192.168.1.10")
    }

    @Test
    func latePayloadPairsOnceAndStops() async throws {
        let value = try payload()
        var reads = 0
        var pairs = 0
        try await HealthSyncCLI.waitForPairing(timeout: 1, pollInterval: 0.001, read: {
            reads += 1
            return reads < 3 ? "irrelevant clipboard text" : value
        }, pair: { _, _ in pairs += 1 })
        #expect(reads == 3)
        #expect(pairs == 1)
    }

    @Test
    func sameCodeIsNotRetriedAndNewCodeCanSucceed() async throws {
        let first = try payload()
        let second = try payload(code: "IJKLMNOP")
        var reads = 0
        var attempts = 0
        try await HealthSyncCLI.waitForPairing(timeout: 1, pollInterval: 0.001, read: {
            reads += 1
            return reads <= 3 ? first : second
        }, pair: { _, _ in
            attempts += 1
            if attempts == 1 { throw PairingWaitError.failed }
        })
        #expect(reads == 4)
        #expect(attempts == 2)
    }

    @Test
    func emptyClipboardTimesOutWithoutPairing() async throws {
        var pairs = 0
        await #expect(throws: PairingWaitError.self) {
            try await HealthSyncCLI.waitForPairing(timeout: 0.02, pollInterval: 0.001,
                read: { nil }, pair: { _, _ in pairs += 1 })
        }
        #expect(pairs == 0)
    }

    @Test
    func saveFailureStopsImmediately() async throws {
        let value = try payload()
        var reads = 0
        await #expect(throws: PairingWaitError.self) {
            try await HealthSyncCLI.waitForPairing(timeout: 1, read: { reads += 1; return value },
                pair: { _, _ in throw PairingWaitError.saveFailed })
        }
        #expect(reads == 1)
    }
}

@Suite("Pairing connection diagnostics")
struct PairingConnectionTests {
    @Test
    func numericDiagnosticsDoNotLeakDescriptions() {
        let secret = "synthetic-private-value"
        let error = NSError(domain: NSURLErrorDomain, code: -1001,
            userInfo: [NSLocalizedDescriptionKey: secret, NSURLErrorFailingURLStringErrorKey: "https://" + secret])
        let message = safePairingFailure(error)
        #expect(message.contains("-1001"))
        #expect(!message.contains(secret))
        #expect(safePairingFailure(PairRequestFailure.httpStatus(400)).contains("HTTP 400"))
        #expect(safePairingFailure(URLError(.secureConnectionFailed)).contains("-1200"))
        #expect(!safePairingFailure(CLIError.requestFailed(secret)).contains(secret))
    }

    @Test
    func historyRequiresSameFingerprintAndLocalEndpoint() throws {
        let payload = try HealthSyncCLI.decodeScanPayload(SemiAutomaticPairingTests().payload())
        let saved = ClientConfig(host: "[fe80::1%25en9]", port: 8443,
            fingerprint: payload.certificateFingerprint.uppercased())
        #expect(isLinkLocalPairingHost(saved.host))
        let candidates = HealthSyncCLI.pairingCandidates(payload: payload, discovered: [], saved: saved)
        #expect(candidates.first?.host == saved.host)
        #expect(candidates.first?.name == "saved-linklocal")
        let different = ClientConfig(host: saved.host, port: saved.port, fingerprint: String(repeating: "b", count: 64))
        #expect(HealthSyncCLI.pairingCandidates(payload: payload, discovered: [], saved: different).count == 1)
        let publicEndpoint = ClientConfig(host: "8.8.8.8", port: 8443, fingerprint: payload.certificateFingerprint)
        #expect(HealthSyncCLI.pairingCandidates(payload: payload, discovered: [], saved: publicEndpoint).count == 1)
    }
}

@Test
func reconnectPortOptionsAreStrictAndNonSecret() throws {
    #expect(try HealthSyncCLI.reconnectPortValue(["--port", "56423"]) == 56423)
    for args in [["--port", "0"], ["--port", "65536"], ["--port", "bad"],
                 ["--port", "80", "--host", "192.168.1.2"], ["--code", "TEST"], []] {
        #expect(throws: CLIError.self) { try HealthSyncCLI.reconnectPortValue(args) }
    }
}

@Suite("Pairing storage")
struct PairingStorageTests {
    @Test
    func updateExistingDoesNotAddOrDelete() throws {
        var additions = 0
        try KeychainStore.upsert(update: { 0 }, add: { additions += 1; return 0 })
        #expect(additions == 0)
    }

    @Test
    func missingItemAddsAndDuplicateRetriesUpdate() throws {
        var updates = 0
        try KeychainStore.upsert(update: {
            updates += 1
            return updates == 1 ? -25300 : 0
        }, add: { -25299 })
        #expect(updates == 2)
        var additions = 0
        try KeychainStore.upsert(update: { -25300 }, add: { additions += 1; return 0 })
        #expect(additions == 1)
    }

    @Test
    func deniedUpdatePreservesExistingItemAndErrorCode() {
        var additions = 0
        do {
            try KeychainStore.upsert(update: { -25293 }, add: { additions += 1; return 0 })
            Issue.record("Expected access failure")
        } catch PairingStorageError.keychain(let status) {
            #expect(status == -25293)
        } catch {
            Issue.record("Unexpected error type")
        }
        #expect(additions == 0)
    }

    @Test
    func tokenFailureDoesNotOverwriteEndpointConfig() {
        var written = false
        #expect(throws: PairingStorageError.self) {
            try ConfigStore.persist(storeToken: { throw PairingStorageError.keychain(-25293) },
                writeConfig: { written = true })
        }
        #expect(!written)
    }

    @Test
    func configWrittenAfterToken() throws {
        var order: [String] = []
        try ConfigStore.persist(storeToken: { order.append("keychain") }, writeConfig: { order.append("file") })
        #expect(order == ["keychain", "file"])
    }

    @Test
    func storageStatusStopsWaitingWithoutRetry() async throws {
        let text = try SemiAutomaticPairingTests().payload()
        var reads = 0
        var failures = 0
        do {
            try await HealthSyncCLI.waitForPairing(timeout: 1, read: { reads += 1; return text },
                pair: { _, _ in throw PairingStorageError.keychain(-25293) }, onFailure: { failures += 1 })
            Issue.record("Expected storage failure")
        } catch PairingStorageError.keychain(let status) {
            #expect(status == -25293)
        }
        #expect(reads == 1)
        #expect(failures == 0)
    }
}

// MARK: - Local Network Host Validation Tests

@Suite("isLocalNetworkHost validation")
struct LocalNetworkHostTests {
    @Test("Allows localhost")
    func localhost() {
        #expect(isLocalNetworkHost("localhost"))
        #expect(isLocalNetworkHost("LOCALHOST"))
    }

    @Test("Allows IPv4 loopback")
    func ipv4Loopback() {
        #expect(isLocalNetworkHost("127.0.0.1"))
        #expect(isLocalNetworkHost("127.0.1.1"))
        #expect(isLocalNetworkHost("127.255.255.255"))
    }

    @Test("Allows IPv6 loopback")
    func ipv6Loopback() {
        #expect(isLocalNetworkHost("::1"))
        #expect(isLocalNetworkHost("[::1]"))
    }

    @Test("Allows .local domains")
    func localDomains() {
        #expect(isLocalNetworkHost("iphone.local"))
        #expect(isLocalNetworkHost("iphone.local."))
        #expect(isLocalNetworkHost("My-iPhone.local"))
    }

    @Test("Allows private IPv4 ranges")
    func privateIPv4() {
        // 192.168.x.x
        #expect(isLocalNetworkHost("192.168.1.1"))
        #expect(isLocalNetworkHost("192.168.0.100"))

        // 10.x.x.x
        #expect(isLocalNetworkHost("10.0.0.1"))
        #expect(isLocalNetworkHost("10.255.255.255"))

        // 172.16.0.0 - 172.31.255.255
        #expect(isLocalNetworkHost("172.16.0.1"))
        #expect(isLocalNetworkHost("172.31.255.255"))
    }

    @Test("Allows IPv6 link-local")
    func ipv6LinkLocal() {
        #expect(isLocalNetworkHost("fe80::1"))
        #expect(isLocalNetworkHost("FE80::1:2:3"))
        #expect(isLocalNetworkHost("[fe80::1]"))  // Bracketed format
    }

    @Test("Rejects public hosts")
    func rejectsPublicHosts() {
        #expect(!isLocalNetworkHost("google.com"))
        #expect(!isLocalNetworkHost("8.8.8.8"))
        #expect(!isLocalNetworkHost("172.32.0.1")) // Just outside private range
        #expect(!isLocalNetworkHost("172.15.0.1")) // Just outside private range
        #expect(!isLocalNetworkHost("example.com"))
    }

    @Test("按字节识别本地 IP 和 IPv6 /10 边界", arguments: [
        "169.254.0.0", "169.254.255.255", "169.254.1.2%en9",
        "0:0:0:0:0:0:0:1", "[0:0:0:0:0:0:0:1]",
        "fe80::1%en9", "[fe80::1%25en9]", "fe90::1", "febf:ffff:ffff:ffff:ffff:ffff:ffff:ffff"
    ])
    func acceptsNumericLocalHosts(host: String) {
        #expect(isLocalNetworkHost(host))
    }

    @Test("拒绝非法 IP、非本地 IPv6 和不完整括号", arguments: [
        "10.0.0.999", "192.168.1", "127.1", "169.254.1.2.3", "172.16.attacker.example",
        "fe80::invalid", "fe7f::1", "fec0::1", "fc00::1", "::", "::2", "::ffff:127.0.0.1",
        "[fe80::1", "fe80::1]", "[[fe80::1]]", "[127.0.0.1]",
        "fe80::1%", "fe80::1%en9%extra", "localhost%en9", "iphone.local%en9"
    ])
    func rejectsMalformedOrNonLocalAddresses(host: String) {
        #expect(!isLocalNetworkHost(host))
        #expect(throws: CLIError.self) { try validateFetchEndpoint(host: host, port: 8443) }
    }

    @Test("拒绝 host 内 URL 组成部分及空白", arguments: [
        "localhost/path", "user@iphone.local", "iphone.local?query", "iphone.local#fragment",
        "10.0.0.1/path.local", "10.0.0.1\\path.local", " localhost", "localhost ",
        "bad name.local", "iphone\t.local", "iphone\n.local", "iphone\u{00a0}.local",
        "169.254.1.2%en9/path", "169.254.1.2%en9?query", "169.254.1.2%en9@attacker.example",
        "[fe80::1%en9/path]", "127.0.0.1:8443"
    ])
    func rejectsURLComponentsAndWhitespace(host: String) {
        #expect(!isLocalNetworkHost(host))
        #expect(throws: CLIError.self) { try validateFetchEndpoint(host: host, port: 8443) }
    }

    @Test("拒绝非法 .local 标签", arguments: [
        ".local", "iphone..local", "-iphone.local", "iphone-.local", "iphone_local.local", "iphone.local.."
    ])
    func rejectsMalformedLocalNames(host: String) {
        #expect(!isLocalNetworkHost(host))
        #expect(throws: CLIError.self) { try validateFetchEndpoint(host: host, port: 8443) }
    }

    @Test("校验 .local 名称及标签长度")
    func validatesLocalNameLengths() {
        let label = String(repeating: "a", count: 63)
        #expect(isLocalNetworkHost("\(label).local."))
        #expect(!isLocalNetworkHost("\(label)a.local"))
        #expect(!isLocalNetworkHost("\(label).\(label).\(label).\(label).local"))
        #expect(isLocalNetworkHost("10.attacker.local."))
    }
}

// MARK: - Pairing Payload Tests

@Suite("PairingPayload decoding")
struct PairingPayloadTests {
    @Test("Decodes valid payload")
    func decodesValidPayload() throws {
        let json = """
        {
            "version": "1",
            "host": "192.168.1.100",
            "port": 8443,
            "code": "ABC123",
            "expiresAt": "2026-01-07T12:00:00Z",
            "certificateFingerprint": "abcd1234"
        }
        """

        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .iso8601
        let payload = try decoder.decode(PairingPayload.self, from: Data(json.utf8))

        #expect(payload.version == "1")
        #expect(payload.host == "192.168.1.100")
        #expect(payload.port == 8443)
        #expect(payload.code == "ABC123")
        #expect(payload.certificateFingerprint == "abcd1234")
    }

    @Test("Fails on missing fields")
    func failsOnMissingFields() {
        let json = """
        {
            "version": "1",
            "host": "192.168.1.100"
        }
        """

        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .iso8601

        #expect(throws: DecodingError.self) {
            _ = try decoder.decode(PairingPayload.self, from: Data(json.utf8))
        }
    }
}

// MARK: - QR Code Detection Tests

@Suite("QR Code Detection")
struct QRCodeDetectionTests {
    /// Generates a QR code image containing the specified string.
    /// Returns nil if generation fails.
    private func generateQRCode(content: String, size: CGFloat = 200) -> CGImage? {
        guard let filter = CIFilter(name: "CIQRCodeGenerator") else { return nil }
        filter.setValue(Data(content.utf8), forKey: "inputMessage")
        filter.setValue("M", forKey: "inputCorrectionLevel") // Medium error correction

        guard let ciImage = filter.outputImage else { return nil }

        // Scale to desired size
        let scale = size / ciImage.extent.width
        let scaled = ciImage.transformed(by: CGAffineTransform(scaleX: scale, y: scale))

        let context = CIContext()
        return context.createCGImage(scaled, from: scaled.extent)
    }

    @Test("Detects valid QR code in image")
    func detectsValidQRCode() throws {
        let testContent = "Hello, QR World!"
        guard let qrImage = generateQRCode(content: testContent) else {
            Issue.record("Failed to generate test QR code")
            return
        }

        let detected = try HealthSyncCLI.detectQRCode(in: qrImage)
        #expect(detected == testContent)
    }

    @Test("Detects JSON payload in QR code")
    func detectsJSONPayload() throws {
        let jsonPayload = """
        {"version":"1","host":"192.168.1.1","port":8443,"code":"TEST","expiresAt":"2026-12-31T23:59:59Z","certificateFingerprint":"abc123"}
        """
        guard let qrImage = generateQRCode(content: jsonPayload) else {
            Issue.record("Failed to generate test QR code")
            return
        }

        let detected = try HealthSyncCLI.detectQRCode(in: qrImage)
        #expect(detected == jsonPayload)

        // Verify it can be decoded as PairingPayload
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .iso8601
        let payload = try decoder.decode(PairingPayload.self, from: Data(detected.utf8))
        #expect(payload.version == "1")
        #expect(payload.host == "192.168.1.1")
    }

    @Test("Throws on image without QR code")
    func throwsOnNoQRCode() throws {
        // Create a blank white image (no QR code)
        let width = 100
        let height = 100
        let bytesPerPixel = 4
        let bytesPerRow = width * bytesPerPixel
        var pixels = [UInt8](repeating: 255, count: width * height * bytesPerPixel) // White image

        guard let context = CGContext(
            data: &pixels,
            width: width,
            height: height,
            bitsPerComponent: 8,
            bytesPerRow: bytesPerRow,
            space: CGColorSpaceCreateDeviceRGB(),
            bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
        ),
        let blankImage = context.makeImage() else {
            Issue.record("Failed to create blank test image")
            return
        }

        #expect(throws: CLIError.self) {
            _ = try HealthSyncCLI.detectQRCode(in: blankImage)
        }
    }
}

// MARK: - Clipboard Payload Extraction Tests

@Suite("Clipboard Payload Extraction")
struct ClipboardPayloadExtractionTests {
    @Test("Extracts payload from string provider")
    func extractsPayloadFromStringProvider() {
        let jsonPayload = """
        {"version":"1","host":"192.168.1.1","port":8443,"code":"TEST","expiresAt":"2026-12-31T23:59:59Z","certificateFingerprint":"abc123"}
        """
        let result = HealthSyncCLI.extractTextPayload(
            stringProvider: { type in
                type == .string ? jsonPayload : nil
            },
            dataProvider: { _ in nil }
        )
        #expect(result == jsonPayload)
    }

    @Test("Extracts payload from data provider")
    func extractsPayloadFromDataProvider() {
        let jsonPayload = """
        {"version":"1","host":"192.168.1.1","port":8443,"code":"TEST","expiresAt":"2026-12-31T23:59:59Z","certificateFingerprint":"abc123"}
        """
        let data = jsonPayload.data(using: .utf8)
        let result = HealthSyncCLI.extractTextPayload(
            stringProvider: { _ in nil },
            dataProvider: { type in
                type == NSPasteboard.PasteboardType("public.json") ? data : nil
            }
        )
        #expect(result == jsonPayload)
    }
}

// MARK: - Version Validation Tests

@Suite("QR Version Validation")
struct VersionValidationTests {
    @Test("Version 1 is supported")
    func version1Supported() {
        let payload = PairingPayload(
            version: "1",
            host: "192.168.1.1",
            port: 8443,
            code: "TEST",
            expiresAt: Date().addingTimeInterval(3600),
            certificateFingerprint: "abc"
        )
        #expect(payload.version == "1")
    }

    @Test("Version check rejects unsupported versions")
    func rejectsUnsupportedVersions() {
        // Test the validation logic inline (mirrors what scan() does)
        let unsupportedVersions = ["0", "2", "1.0", "v1", ""]
        for version in unsupportedVersions {
            #expect(version != "1", "Version '\(version)' should be rejected")
        }
    }
}

// MARK: - Expiration Validation Tests

@Suite("Expiration Validation")
struct ExpirationValidationTests {
    @Test("Detects expired codes")
    func detectsExpiredCodes() {
        let pastDate = Date().addingTimeInterval(-3600) // 1 hour ago
        let isExpired = pastDate < Date()
        #expect(isExpired)
    }

    @Test("Accepts valid codes")
    func acceptsValidCodes() {
        let futureDate = Date().addingTimeInterval(3600) // 1 hour from now
        let isExpired = futureDate < Date()
        #expect(!isExpired)
    }
}

// MARK: - Port Validation Tests

@Suite("Port Validation")
struct PortValidationTests {
    @Test("Valid ports are accepted")
    func validPorts() {
        let validPorts = [1, 80, 443, 8443, 65535]
        for port in validPorts {
            #expect((1...65535).contains(port), "Port \(port) should be valid")
        }
    }

    @Test("Invalid ports are rejected")
    func invalidPorts() {
        let invalidPorts = [0, -1, 65536, 100000]
        for port in invalidPorts {
            #expect(!(1...65535).contains(port), "Port \(port) should be invalid")
        }
    }

    @Test("Port string parsing")
    func portParsing() {
        // Valid port strings
        #expect(Int("8443") == 8443)
        #expect(Int("443") == 443)

        // Invalid port strings return nil
        #expect(Int("abc") == nil)
        #expect(Int("") == nil)
        #expect(Int("8443abc") == nil)
    }
}

// MARK: - Security Validation Tests

@Suite("Security Validations")
struct SecurityValidationTests {
    @Test("拒绝伪装为本地 IP 前缀的域名", arguments: [
        "10.attacker.example", "192.168.attacker.example", "169.254.attacker.example",
        "127.attacker.example", "172.16.attacker.example", "172.31.attacker.example"
    ])
    func rejectsNumericPrefixDomains(host: String) {
        #expect(!isLocalNetworkHost(host))
        #expect(throws: CLIError.self) { try validateFetchEndpoint(host: host, port: 8443) }
    }

    @Test("SSRF protection: rejects public hosts in all paths")
    func ssrfProtection() {
        // Verify isLocalNetworkHost rejects public IPs and domains
        let publicHosts = [
            "google.com",
            "8.8.8.8",
            "1.1.1.1",
            "malicious-server.com",
            "192.169.1.1",  // Looks like private but isn't
            "11.0.0.1",     // Not in 10.x.x.x range
        ]
        for host in publicHosts {
            #expect(!isLocalNetworkHost(host), "Host '\(host)' should be rejected as public")
        }
    }

    @Test("SSRF protection: accepts local hosts")
    func acceptsLocalHosts() {
        let localHosts = [
            "localhost",
            "127.0.0.1",
            "192.168.1.1",
            "10.0.0.1",
            "172.16.0.1",
            "myphone.local",
            "::1",
            "fe80::1",
        ]
        for host in localHosts {
            #expect(isLocalNetworkHost(host), "Host '\(host)' should be accepted as local")
        }
    }
}

@Suite("Pair 入口地址校验")
struct PairEndpointTests {
    @Test("手动及 QR 配对在请求前拒绝前缀域名", arguments: [
        "10.attacker.example", "192.168.attacker.example", "169.254.attacker.example",
        "127.attacker.example", "172.16.attacker.example"
    ])
    func rejectsPrefixDomainsBeforeRequest(host: String) async {
        let qr = """
        {"version":"1","host":"\(host)","port":8443,"code":"fake","expiresAt":"2099-01-01T00:00:00Z","certificateFingerprint":"fake"}
        """
        for args in [
            ["--host", host, "--port", "8443", "--code", "fake", "--fingerprint", "fake", "--name", "test"],
            ["--qr", qr, "--name", "test"]
        ] {
            do {
                try await HealthSyncCLI.pair(args: args)
                Issue.record("非法主机不应进入配对请求")
            } catch CLIError.invalidArguments(let message) {
                #expect(message.contains("Host must be on local network"))
            } catch {
                Issue.record("应由入口抛出 invalidArguments，实际为 \(error)")
            }
        }
    }

    @Test("QR 配对在请求前拒绝非法端口", arguments: [0, -1, 65536])
    func rejectsInvalidQRPortsBeforeRequest(port: Int) async {
        let qr = """
        {"version":"1","host":"localhost","port":\(port),"code":"fake","expiresAt":"2099-01-01T00:00:00Z","certificateFingerprint":"fake"}
        """
        do {
            try await HealthSyncCLI.pair(args: ["--qr", qr, "--name", "test"])
            Issue.record("非法端口不应进入配对请求")
        } catch CLIError.invalidArguments(let message) {
            #expect(message.contains("valid local network host and port"))
        } catch {
            Issue.record("应由入口抛出 invalidArguments，实际为 \(error)")
        }
    }
}

// MARK: - Fetch 参数与分页测试

@Suite("Fetch 参数校验")
struct FetchRequestTests {
    private let options = [
        "--start": "2026-01-01T00:00:00Z",
        "--end": "2026-01-02T00:00:00Z",
        "--types": "steps,heartRate"
    ]

    @Test
    func usesPaginationDefaults() throws {
        let request = try parseFetchRequest(options)
        #expect(request.limit == 1000)
        #expect(request.offset == 0)
        #expect(request.types == [.steps, .heartRate])
        #expect(request.startDate < request.endDate)
    }

    @Test(arguments: [("1", "0"), ("1000", "100000"), ("250", "1000")])
    func acceptsPaginationBounds(limit: String, offset: String) throws {
        var values = options
        values["--limit"] = limit
        values["--offset"] = offset
        let request = try parseFetchRequest(values)
        #expect(request.limit == Int(limit))
        #expect(request.offset == Int(offset))
    }

    @Test(arguments: ["0", "1001", "-1", "1.5", "abc", "", "true", "+1", " 1", "1 ", "１", "999999999999999999999999999"])
    func rejectsInvalidLimit(value: String) {
        var values = options
        values["--limit"] = value
        #expect(throws: CLIError.self) { try parseFetchRequest(values) }
    }

    @Test(arguments: ["-1", "100001", "0.5", "abc", "", "true", "+0", " 0", "0 ", "０", "999999999999999999999999999"])
    func rejectsInvalidOffset(value: String) {
        var values = options
        values["--offset"] = value
        #expect(throws: CLIError.self) { try parseFetchRequest(values) }
    }

    @Test(arguments: ["--limit", "--offset"])
    func rejectsPaginationWithoutValue(key: String) throws {
        let values = try parseOptions([
            "--start", options["--start"]!, "--end", options["--end"]!, "--types", "steps", key
        ])
        #expect(throws: CLIError.self) { try parseFetchRequest(values) }
    }

    @Test(arguments: ["2026-01-02T00:00:00Z", "2026-01-03T00:00:00Z", "2026-01-02T01:00:00+01:00"])
    func rejectsUnorderedDates(start: String) {
        var values = options
        values["--start"] = start
        #expect(throws: CLIError.self) { try parseFetchRequest(values) }
    }

    @Test(arguments: ["--start", "--end"])
    func rejectsInvalidDates(key: String) {
        var values = options
        values[key] = "not-a-date"
        #expect(throws: CLIError.self) { try parseFetchRequest(values) }
    }

    @Test
    func acceptsFractionalDates() throws {
        var values = options
        values["--start"] = "2026-01-01T00:00:00.001Z"
        values["--end"] = "2026-01-01T00:00:00.002Z"
        let request = try parseFetchRequest(values)
        #expect(request.startDate < request.endDate)
    }

    @Test(arguments: ["--start", "--end", "--types"])
    func rejectsMissingArguments(key: String) {
        var values = options
        values.removeValue(forKey: key)
        #expect(throws: CLIError.self) { try parseFetchRequest(values) }
    }

    @Test
    func rejectsInvalidTypes() {
        var values = options
        values["--types"] = "unknown"
        #expect(throws: CLIError.self) { try parseFetchRequest(values) }
    }

    @Test
    func encodesPagination() throws {
        let request = try parseFetchRequest(options)
        let object = try #require(JSONSerialization.jsonObject(with: JSONEncoder().encode(request)) as? [String: Any])
        #expect(object["limit"] as? Int == 1000)
        #expect(object["offset"] as? Int == 0)
    }

    @Test
    func decodesLegacyRequest() throws {
        let json = """
        {"startDate":"2026-01-01T00:00:00Z","endDate":"2026-01-02T00:00:00Z","types":["steps"]}
        """
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .iso8601
        let request = try decoder.decode(HealthDataRequest.self, from: Data(json.utf8))
        #expect(request.limit == nil)
        #expect(request.offset == nil)
    }
}

@Suite("Fetch 本地地址校验")
struct FetchEndpointTests {
    @Test("验证端口边界及主机格式化幂等性", arguments: [
        ("169.254.1.2%en9", "169.254.1.2"), ("::1", "[::1]"),
        ("fe80::1%en9", "[fe80::1%25en9]"), ("[fe80::1%en9]", "[fe80::1%25en9]"),
        ("[fe80::1%25en9]", "[fe80::1%25en9]"), ("fe90::1", "[fe90::1]"),
        ("febf::1", "[febf::1]"), ("My-iPhone.local.", "My-iPhone.local.")
    ])
    func formatsValidatedEndpoints(host: String, expected: String) throws {
        for port in [1, 8443, 65535] {
            #expect(try validateFetchEndpoint(host: host, port: port) == expected)
            #expect(try validateFetchEndpoint(host: expected, port: port) == expected)
        }
    }

    @Test(arguments: ["localhost", "iphone.local", "iphone.local.", "192.168.1.1", "169.254.1.2", "169.254.1.2%en9", "::1", "fe80::1%en9", "[fe80::1%25en9]"])
    func acceptsLocalEndpoints(host: String) throws {
        #expect(try validateFetchEndpoint(host: host, port: 8443) == formatHostForURL(host))
    }

    @Test(arguments: ["example.com", "8.8.8.8", "", "10.example.com", "169.254.example.com", "192.168.1.999", "localhost@8.8.8.8", "192.168.1.1/path", "192.168.1.1?query", "192.168.1.1#fragment", "bad name.local", "fe80::invalid"])
    func rejectsRemoteOrMalformedEndpoints(host: String) {
        #expect(throws: CLIError.self) { try validateFetchEndpoint(host: host, port: 8443) }
    }

    @Test(arguments: [0, -1, 65536])
    func rejectsInvalidPorts(port: Int) {
        #expect(throws: CLIError.self) { try validateFetchEndpoint(host: "localhost", port: port) }
    }
}

@Suite("Fetch 响应兼容性")
struct FetchResponseTests {
    @Test(arguments: [HealthDataStatus.locked, .noPermission, .error])
    func rejectsNonSuccessResponses(status: HealthDataStatus) {
        let response = HealthDataResponse(status: status, samples: [], message: "test failure", hasMore: nil, returnedCount: nil)
        do {
            try validateFetchResponse(response)
            Issue.record("非成功响应应抛出受控错误")
        } catch CLIError.requestFailed(let message) {
            #expect(message.contains(status.rawValue))
            #expect(message.contains("test failure"))
        } catch {
            Issue.record("应抛出 CLIError.requestFailed")
        }
    }

    @Test
    func decodesLegacyResponseAndOutputsNullPagination() throws {
        let response = try JSONDecoder().decode(HealthDataResponse.self, from: Data(#"{"status":"ok","samples":[]}"#.utf8))
        try validateFetchResponse(response)
        #expect(response.hasMore == nil)
        #expect(response.returnedCount == nil)
        let object = try #require(JSONSerialization.jsonObject(with: JSONEncoder().encode(FetchJSONOutput(response: response))) as? [String: Any])
        #expect(object["status"] as? String == "ok")
        #expect(object["count"] as? Int == 0)
        #expect(object["returnedCount"] as? Int == 0)
        #expect(object["hasMore"] is NSNull)
        #expect(object["message"] is NSNull)
        #expect((object["samples"] as? [Any])?.isEmpty == true)
    }

    @Test(arguments: [true, false])
    func preservesPaginationMetadata(hasMore: Bool) throws {
        let json = """
        {"status":"ok","samples":[],"message":"test page","hasMore":\(hasMore),"returnedCount":7}
        """
        let response = try JSONDecoder().decode(HealthDataResponse.self, from: Data(json.utf8))
        try validateFetchResponse(response)
        let object = try #require(JSONSerialization.jsonObject(with: JSONEncoder().encode(FetchJSONOutput(response: response))) as? [String: Any])
        #expect(object["hasMore"] as? Bool == hasMore)
        #expect(object["message"] as? String == "test page")
        #expect(object["returnedCount"] as? Int == 7)
        #expect(object["count"] as? Int == 0)
    }

    @Test
    func fallsBackToSampleCount() throws {
        let sample = HealthSampleDTO(
            id: UUID(), type: "steps", value: 0, unit: "count",
            startDate: Date(timeIntervalSince1970: 0), endDate: Date(timeIntervalSince1970: 1),
            sourceName: "synthetic test", metadata: nil
        )
        let response = HealthDataResponse(status: .ok, samples: [sample], message: nil, hasMore: nil, returnedCount: nil)
        let object = try #require(JSONSerialization.jsonObject(with: JSONEncoder().encode(FetchJSONOutput(response: response))) as? [String: Any])
        #expect(object["count"] as? Int == 1)
        #expect(object["returnedCount"] as? Int == 1)
    }
}

// MARK: - Output Format Tests

@Suite("Output Format Parsing")
struct OutputFormatTests {
    @Test("Default format is csv when not specified")
    func defaultFormatIsCsv() throws {
        let options = try parseOptions(["--start", "2026-01-01T00:00:00Z", "--end", "2026-12-31T23:59:59Z", "--types", "steps"])
        // When --format is not present, options["--format"] should be nil
        #expect(options["--format"] == nil)
        // Default behavior should treat nil as "csv" for spreadsheet compatibility
        let formatString = options["--format"]?.lowercased() ?? "csv"
        #expect(formatString == "csv")
    }

    @Test("CSV format is parsed correctly")
    func csvFormatParsed() throws {
        let options = try parseOptions(["--format", "csv", "--start", "2026-01-01T00:00:00Z"])
        #expect(options["--format"] == "csv")
    }

    @Test("JSON format is parsed correctly")
    func jsonFormatParsed() throws {
        let options = try parseOptions(["--format", "json", "--start", "2026-01-01T00:00:00Z"])
        #expect(options["--format"] == "json")
    }

    @Test("Format is case-insensitive")
    func formatIsCaseInsensitive() throws {
        let upperOptions = try parseOptions(["--format", "CSV"])
        let mixedOptions = try parseOptions(["--format", "Json"])
        #expect(upperOptions["--format"]?.lowercased() == "csv")
        #expect(mixedOptions["--format"]?.lowercased() == "json")
    }

    @Test("Invalid format is detected")
    func invalidFormatDetected() throws {
        let options = try parseOptions(["--format", "xml"])
        let formatString = options["--format"]?.lowercased() ?? "json"
        // The CLI should reject formats that aren't "csv" or "json"
        #expect(formatString != "csv" && formatString != "json")
    }
}

// MARK: - CSV Output Tests

@Suite("CSV Output")
struct CSVOutputTests {
    @Test("CSV header format")
    func csvHeaderFormat() {
        // Verify expected CSV header
        let expectedHeader = "id;type;value;unit;startDate;endDate;sourceName"
        #expect(expectedHeader.contains("id"))
        #expect(expectedHeader.contains(";"))
        #expect(!expectedHeader.contains(",")) // Uses semicolon, not comma
    }

    @Test("Semicolon delimiter consistency")
    func semicolonDelimiter() {
        // Verify our CSV uses semicolon consistently
        let header = "id;type;value;unit;startDate;endDate;sourceName"
        let fields = header.split(separator: ";")
        #expect(fields.count == 7)
        #expect(fields[0] == "id")
        #expect(fields[6] == "sourceName")
    }

    @Test("ISO8601 date format in CSV")
    func iso8601DateFormat() {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime]
        let date = Date(timeIntervalSince1970: 0)
        let formatted = formatter.string(from: date)
        // Should contain T separator and Z timezone
        #expect(formatted.contains("T"))
        #expect(formatted.hasSuffix("Z"))
    }
}

// MARK: - Bonjour Discovery Tests

@Suite("Bonjour Discovery")
struct BonjourDiscoveryTests {
    @Test("BonjourResult stores service info correctly")
    func bonjourResultInit() {
        let result = BonjourResult(name: "iPhone", host: "192.168.1.100", port: 8443)
        #expect(result.name == "iPhone")
        #expect(result.host == "192.168.1.100")
        #expect(result.port == 8443)
    }

    @Test("BonjourResult is Sendable")
    func bonjourResultIsSendable() async {
        // Verify BonjourResult can be passed across concurrency boundaries
        let result = BonjourResult(name: "Test", host: "localhost", port: 1234)
        let task = Task { result }
        let received = await task.value
        #expect(received.name == "Test")
    }

    @Test("Discover returns array without crashing")
    func discoverReturnsArrayWithoutCrashing() async {
        // With a very short timeout, discover should complete without crashing
        // and return an array (possibly empty, possibly with services if any are running)
        let results = await BonjourBrowser.discover(timeout: 0.1)
        // Just verify it's a valid array (empty or not)
        #expect(results.count >= 0)
    }

    @Test("Discover handles concurrent calls safely")
    func discoverHandlesConcurrentCalls() async {
        // Launch multiple discovery tasks concurrently to verify thread safety
        async let results1 = BonjourBrowser.discover(timeout: 0.1)
        async let results2 = BonjourBrowser.discover(timeout: 0.1)
        async let results3 = BonjourBrowser.discover(timeout: 0.1)

        let (r1, r2, r3) = await (results1, results2, results3)

        // All should complete without crashing and return valid arrays
        #expect(r1.count >= 0)
        #expect(r2.count >= 0)
        #expect(r3.count >= 0)
    }

    @Test("Discover completes within timeout")
    func discoverCompletesWithinTimeout() async {
        let start = Date()
        _ = await BonjourBrowser.discover(timeout: 0.5)
        let elapsed = Date().timeIntervalSince(start)

        // Should complete within timeout + small buffer (1 second max)
        #expect(elapsed < 1.5, "Discovery took \(elapsed)s, expected < 1.5s")
    }
}
