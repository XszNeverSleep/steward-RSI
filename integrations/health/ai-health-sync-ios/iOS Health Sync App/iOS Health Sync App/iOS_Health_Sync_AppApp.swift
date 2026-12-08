// Copyright 2026 Marcus Neves
// SPDX-License-Identifier: Apache-2.0

import os
import SwiftData
import SwiftUI

@main
struct iOS_Health_Sync_AppApp: App {
    private let modelContainer: ModelContainer?
    @State private var appState: AppState?

    init() {
        let schema = Schema(versionedSchema: SchemaV1.self)
        do {
            let configuration = ModelConfiguration(schema: schema, isStoredInMemoryOnly: false)
            let container = try ModelContainer(
                for: schema,
                migrationPlan: HealthSyncMigrationPlan.self,
                configurations: configuration
            )
            self.modelContainer = container
            self._appState = State<AppState?>(initialValue: AppState(modelContainer: container))
        } catch {
            // A broken or incompatible persistent store must not kill the app on launch.
            // Sharing only needs the TLS identity and HealthKit, so an in-memory store is a safe fallback.
            AppLoggers.app.fault("Persistent ModelContainer unavailable, using in-memory store: \(error.localizedDescription, privacy: .public)")
            do {
                let fallback = ModelConfiguration(schema: schema, isStoredInMemoryOnly: true)
                let container = try ModelContainer(
                    for: schema,
                    migrationPlan: HealthSyncMigrationPlan.self,
                    configurations: fallback
                )
                self.modelContainer = container
                self._appState = State<AppState?>(initialValue: AppState(modelContainer: container))
            } catch {
                AppLoggers.app.fault("In-memory ModelContainer unavailable: \(error.localizedDescription, privacy: .public)")
                self.modelContainer = nil
                self._appState = State<AppState?>(initialValue: nil)
            }
        }
    }

    var body: some Scene {
        WindowGroup {
            if let modelContainer, let appState {
                ContentView()
                    .environment(appState)
                    .modelContainer(modelContainer)
                    .task {
                        appState.startNotificationObservers()
                        await appState.restoreMacUpload()
                        appState.prewarmTLSIdentity()
                        appState.startAutomaticPairingIfNeeded()
                    }
            } else {
                VStack(spacing: 12) {
                    Image(systemName: "exclamationmark.triangle")
                        .font(.largeTitle)
                    Text("本地数据暂不可用")
                        .font(.headline)
                    Text("共享服务所需的本地存储初始化失败，请查看设备日志后重试。手机健康数据与配对凭据未受影响。")
                        .font(.subheadline)
                        .multilineTextAlignment(.center)
                        .foregroundStyle(.secondary)
                }
                .padding()
            }
        }
    }
}
