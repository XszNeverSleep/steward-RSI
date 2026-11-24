import CryptoKit
import Foundation
import Security

struct MacUploadPairing: Codable, Sendable {
    let version: Int
    let url: String
    let token: String
    let deviceID: String
    let fingerprint: String
    let expiresAt: String
    let allowedTypes: [String]

    static func decode(_ text: String) throws -> MacUploadPairing {
        guard text.utf8.count <= 8000 else { throw MacUploadError.pairingTextTooLarge }
        let pairing: MacUploadPairing
        do {
            pairing = try JSONDecoder().decode(MacUploadPairing.self, from: Data(text.utf8))
        } catch {
            throw MacUploadError.invalidPairingJSON
        }
        _ = try pairing.validate()
        return pairing
    }

    func validate() throws -> URL {
        guard version == 1 else { throw MacUploadError.invalidPairingVersion }
        guard let components = URLComponents(string: url),
              components.scheme == "https", components.user == nil, components.password == nil,
              components.query == nil, components.fragment == nil, components.path.isEmpty,
              let host = components.host, let port = components.port, (1024...65535).contains(port),
              let endpoint = components.url else {
            throw MacUploadError.invalidPairingEndpoint
        }
        let parts = host.split(separator: ".", omittingEmptySubsequences: false)
        guard parts.count == 4, parts.allSatisfy({ !$0.isEmpty && $0.utf8.allSatisfy({ (48...57).contains($0) }) && UInt8($0).map({ String($0) }) == String($0) }) else {
            throw MacUploadError.invalidPairingEndpoint
        }
        let octets = parts.compactMap { UInt8($0) }
        let local = octets[0] == 10 || (octets[0] == 172 && (16...31).contains(octets[1]))
            || (octets[0] == 192 && octets[1] == 168) || (octets[0] == 169 && octets[1] == 254)
        guard local, octets[3] != 255 else { throw MacUploadError.invalidPairingEndpoint }
        guard (40...200).contains(token.count), UUID(uuidString: deviceID) != nil else {
            throw MacUploadError.invalidPairingCredentials
        }
        guard fingerprint.count == 64, fingerprint.utf8.allSatisfy({
            (48...57).contains($0) || (65...70).contains($0) || (97...102).contains($0)
        }) else { throw MacUploadError.invalidPairingFingerprint }
        guard !allowedTypes.isEmpty, Set(allowedTypes).count == allowedTypes.count,
              allowedTypes.allSatisfy({ HealthDataType(rawValue: $0) != nil }) else {
            throw MacUploadError.invalidPairingTypes
        }
        guard let expiry = ISO8601DateFormatter().date(from: expiresAt) else {
            throw MacUploadError.invalidPairingExpiry
        }
        guard expiry > Date() else { throw MacUploadError.expiredPairing }
        return endpoint
    }
}

enum MacUploadError: LocalizedError, Equatable {
    case invalidPairing, missingPairing, lockedOrDenied, invalidPagination, tooLarge, rejected(Int)
    case pairingTextTooLarge, invalidPairingJSON, invalidPairingVersion, invalidPairingEndpoint
    case invalidPairingCredentials, invalidPairingFingerprint, invalidPairingTypes
    case invalidPairingExpiry, expiredPairing

    var errorDescription: String? {
        switch self {
        case .pairingTextTooLarge: return "配对文本过长；请重新在Mac复制接收端配置，不要粘贴其他内容。"
        case .invalidPairingJSON: return "粘贴内容不是完整的Mac上传配对JSON，或字段缺失/类型错误；请重新在Mac复制接收端配置。"
        case .invalidPairingVersion: return "配对格式版本不受支持；请使用当前Mac接收端复制的配置。"
        case .invalidPairingEndpoint: return "配对地址无效：必须为HTTPS私有IPv4及明确端口，不可带路径或末尾斜杠。"
        case .invalidPairingCredentials: return "配对凭据或设备标识无效；请重新从Mac复制完整配置，勿手动修改。"
        case .invalidPairingFingerprint: return "配对证书指纹格式无效；请从Mac重新复制完整配置。"
        case .invalidPairingTypes: return "配对指标授权无效或当前App不支持；请核对Mac指标配置及App版本。"
        case .invalidPairingExpiry: return "配对有效期格式无效；请使用当前Mac接收端复制的配置。"
        case .expiredPairing: return "配对授权已过期，或手机时间不正确；请检查自动日期与时间，过期授权需重新配对。"
        case .invalidPairing: return "Mac配对配置无效/过期：需HTTPS私有IPv4、正确证书指纹及未过期凭据。"
        case .missingPairing: return "请先在Mac复制接收端配置，然后在本App粘贴配对。"
        case .lockedOrDenied: return "HealthKit未返回完整数据，请解锁手机并检查读取权限。"
        case .invalidPagination: return "分页不完整，未上传本批；请缩减指标或稍后重试。"
        case .tooLarge: return "单日数据过多，本批未上传，请缩减指标。"
        case .rejected(let code): return "Mac拒绝上传（HTTP \(code)），请检查指标授权、手机时钟及配对有效期。"
        }
    }
}

struct MacUploadEnvelope: Codable, Sendable {
    let version: Int
    let deviceID: String
    let day: String
    let type: String
    let rangeStart: Date
    let rangeEnd: Date
    let exportedAt: Date
    let samples: [HealthSampleDTO]
}

actor MacUploadService {
    private let service = "healthsync.mac-upload.v1"
    private let account = "pairing"

    func load() throws -> MacUploadPairing? {
        guard let data = try KeychainStore.load(service: service, account: account) else { return nil }
        return try JSONDecoder().decode(MacUploadPairing.self, from: data)
    }

    func configure(_ text: String) throws -> MacUploadPairing {
        let pairing = try MacUploadPairing.decode(text)
        try KeychainStore.save(try JSONEncoder().encode(pairing), service: service, account: account)
        return pairing
    }

    func forget() {
        KeychainStore.delete(service: service, account: account)
    }

    func upload(types: [HealthDataType], healthService: HealthKitService) async throws {
        guard let pairing = try load() else { throw MacUploadError.missingPairing }
        let endpoint = try pairing.validate()
        let permitted = Set(pairing.allowedTypes)
        let selected = types.filter { permitted.contains($0.rawValue) }
        guard !selected.isEmpty else { throw MacUploadError.invalidPairing }
        let delegate = MacUploadTrustDelegate(fingerprint: pairing.fingerprint, host: endpoint.host ?? "")
        let configuration = URLSessionConfiguration.ephemeral
        configuration.timeoutIntervalForRequest = 20
        configuration.timeoutIntervalForResource = 30
        configuration.urlCache = nil
        let session = URLSession(configuration: configuration, delegate: delegate, delegateQueue: nil)
        defer { session.invalidateAndCancel() }
        let calendar = Calendar.current
        let today = calendar.startOfDay(for: Date())
        let format = DateFormatter()
        format.dateFormat = "yyyy-MM-dd"
        format.locale = Locale(identifier: "en_US_POSIX")
        format.timeZone = calendar.timeZone
        let encoder = JSONEncoder()
        encoder.dateEncodingStrategy = .iso8601
        for previous in 0...1 {
            guard let start = calendar.date(byAdding: .day, value: -previous, to: today),
                  let end = calendar.date(byAdding: .day, value: 1, to: start) else {
                throw MacUploadError.invalidPagination
            }
            for type in selected {
                try Task.checkCancellation()
                var samples: [UUID: HealthSampleDTO] = [:]
                var offset = 0
                while true {
                    try Task.checkCancellation()
                    let response = await healthService.fetchSamples(types: [type], startDate: start,
                                                                    endDate: end, limit: 1000, offset: offset)
                    guard response.status == .ok else { throw MacUploadError.lockedOrDenied }
                    for row in response.samples { samples[row.id] = row }
                    if !response.hasMore { break }
                    guard !response.samples.isEmpty, response.returnedCount == response.samples.count,
                          offset + response.samples.count < 20000 else { throw MacUploadError.invalidPagination }
                    offset += response.samples.count
                }
                let envelope = MacUploadEnvelope(version: 1, deviceID: pairing.deviceID,
                    day: format.string(from: start), type: type.rawValue, rangeStart: start, rangeEnd: end,
                    exportedAt: Date(), samples: samples.values.sorted {
                        $0.startDate == $1.startDate ? $0.id.uuidString < $1.id.uuidString : $0.startDate < $1.startDate
                    })
                let data = try encoder.encode(envelope)
                guard data.count <= 16 * 1024 * 1024 else { throw MacUploadError.tooLarge }
                try Task.checkCancellation()
                var request = URLRequest(url: endpoint.appendingPathComponent("api/v1/upload"))
                request.httpMethod = "POST"
                request.httpBody = data
                request.setValue("application/json", forHTTPHeaderField: "Content-Type")
                request.setValue("Bearer \(pairing.token)", forHTTPHeaderField: "Authorization")
                let (_, response) = try await session.data(for: request)
                guard let http = response as? HTTPURLResponse, http.statusCode == 200 else {
                    throw MacUploadError.rejected((response as? HTTPURLResponse)?.statusCode ?? 0)
                }
            }
        }
    }
}

final class MacUploadTrustDelegate: NSObject, URLSessionDelegate, URLSessionTaskDelegate, @unchecked Sendable {
    private let fingerprint: String
    private let host: String

    init(fingerprint: String, host: String) {
        self.fingerprint = fingerprint.lowercased()
        self.host = host
    }

    func urlSession(_ session: URLSession, task: URLSessionTask,
                    willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest,
                    completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }

    func urlSession(_ session: URLSession, didReceive challenge: URLAuthenticationChallenge,
                    completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        guard challenge.protectionSpace.authenticationMethod == NSURLAuthenticationMethodServerTrust,
              challenge.protectionSpace.host == host, let trust = challenge.protectionSpace.serverTrust,
              let certificate = (SecTrustCopyCertificateChain(trust) as? [SecCertificate])?.first else {
            completionHandler(.cancelAuthenticationChallenge, nil)
            return
        }
        let actual = SHA256.hash(data: SecCertificateCopyData(certificate) as Data)
            .map { String(format: "%02x", $0) }.joined()
        guard actual == fingerprint,
              SecTrustSetAnchorCertificates(trust, [certificate] as CFArray) == errSecSuccess,
              SecTrustSetAnchorCertificatesOnly(trust, true) == errSecSuccess,
              SecTrustSetPolicies(trust, SecPolicyCreateSSL(true, host as CFString)) == errSecSuccess,
              SecTrustEvaluateWithError(trust, nil) else {
            completionHandler(.cancelAuthenticationChallenge, nil)
            return
        }
        completionHandler(.useCredential, URLCredential(trust: trust))
    }
}
