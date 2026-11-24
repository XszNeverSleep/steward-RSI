// Copyright 2026 Marcus Neves
// SPDX-License-Identifier: Apache-2.0

import Foundation
import os

/// Envelope written to iCloud Drive. One file per (day, type) keeps files small
/// and lets the macOS reader query by date without parsing a single huge blob.
struct DailyHealthExport: Codable, Sendable {
    let version: Int
    let exportedAt: Date
    let deviceName: String
    let day: String                 // yyyy-MM-dd
    let type: String                // HealthDataType.rawValue
    let samples: [HealthSampleDTO]
}

enum iCloudExporterError: Error {
    case iCloudUnavailable
    case containerUnavailable
}

/// Exports HealthKit samples into the app's iCloud Drive container so the
/// paired Mac can read them locally (no LAN/VPN/USB involved).
struct iCloudExporter {
    private static let directory = "HealthSync/daily"
    private static let version = 1

    private let fileManager: FileManager

    init(fileManager: FileManager = .default) {
        self.fileManager = fileManager
    }

    /// Resolves the iCloud Documents directory for this app.
    /// Requires "iCloud Documents" capability enabled in entitlements.
    func containerDocumentsURL() throws -> URL {
        guard let url = fileManager.url(forUbiquityContainerIdentifier: nil) else {
            throw iCloudExporterError.iCloudUnavailable
        }
        return url.appendingPathComponent("Documents", isDirectory: true)
    }

    /// Writes one envelope file per data type for the given day.
    /// - Parameters:
    ///   - samples: samples already fetched from HealthKit for the day
    ///   - day: the calendar day this export represents
    ///   - types: the data types to emit (one file each, even if empty)
    ///   - deviceName: friendly name recorded in the envelope
    /// - Returns: URLs of the files written
    @discardableResult
    func export(samples: [HealthSampleDTO], day: Date, types: [HealthDataType], deviceName: String) throws -> [URL] {
        let docs = try containerDocumentsURL()
        let dir = docs.appendingPathComponent(Self.directory, isDirectory: true)
        try fileManager.createDirectory(at: dir, withIntermediateDirectories: true)

        let dayString = Self.dayFormatter.string(from: day)
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
        encoder.dateEncodingStrategy = .iso8601

        var written: [URL] = []
        for type in types {
            let typeSamples = samples.filter { $0.type == type.rawValue }
            let envelope = DailyHealthExport(
                version: Self.version,
                exportedAt: Date(),
                deviceName: deviceName,
                day: dayString,
                type: type.rawValue,
                samples: typeSamples
            )
            let data = try encoder.encode(envelope)
            let fileURL = dir.appendingPathComponent("\(dayString)-\(type.rawValue).json")
            try data.write(to: fileURL, options: [.atomic])
            written.append(fileURL)
        }
        return written
    }

    /// Exports a whole day by fetching from HealthKit first.
    func exportDay(day: Date, types: [HealthDataType], deviceName: String, healthService: HealthKitService) async throws -> [URL] {
        let start = Self.calendar.startOfDay(for: day)
        let end = Self.calendar.date(byAdding: .day, value: 1, to: start) ?? start
        let response = await healthService.fetchSamples(
            types: types,
            startDate: start,
            endDate: end,
            limit: 10_000,
            offset: 0
        )
        guard response.status == .ok else {
            AppLoggers.app.error("HealthKit fetch failed: \(response.message ?? "unknown", privacy: .public)")
            return []
        }
        return try export(samples: response.samples, day: start, types: types, deviceName: deviceName)
    }

    /// Exports the last N days (including today) — useful for backfill on first run.
    func exportRecentDays(count: Int, types: [HealthDataType], deviceName: String, healthService: HealthKitService) async throws -> [URL] {
        var all: [URL] = []
        let today = Self.calendar.startOfDay(for: Date())
        for offset in 0..<max(1, count) {
            guard let day = Self.calendar.date(byAdding: .day, value: -offset, to: today) else { continue }
            all.append(contentsOf: try await exportDay(day: day, types: types, deviceName: deviceName, healthService: healthService))
        }
        return all
    }

    private static let dayFormatter: DateFormatter = {
        let f = DateFormatter()
        f.dateFormat = "yyyy-MM-dd"
        f.locale = Locale(identifier: "en_US_POSIX")
        f.timeZone = TimeZone.current
        return f
    }()

    private static var calendar: Calendar {
        var c = Calendar.current
        c.timeZone = TimeZone.current
        return c
    }
}
