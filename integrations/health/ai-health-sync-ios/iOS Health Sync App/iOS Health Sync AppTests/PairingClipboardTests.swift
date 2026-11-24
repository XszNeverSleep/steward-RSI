// Copyright 2026 Marcus Neves
// SPDX-License-Identifier: Apache-2.0

import Foundation
import Testing
import UniformTypeIdentifiers
@testable import iOS_Health_Sync_App

@Test
func pairingClipboardBuildsPasteboardItem() {
    let payload = """
    {"version":"1","host":"192.168.1.1","port":8443,"code":"TEST","expiresAt":"2026-12-31T23:59:59Z","certificateFingerprint":"abc123"}
    """
    let pngData = Data([0x89, 0x50, 0x4E, 0x47])
    let item = PairingClipboard.makePasteboardItem(payload: payload, pngData: pngData)

    #expect(item[UTType.plainText.identifier] as? String == payload)
    #expect(item[UTType.utf8PlainText.identifier] as? String == payload)
    #expect(item[UTType.text.identifier] as? String == payload)
    #expect(item[UTType.png.identifier] as? Data == pngData)
    #expect(item[UTType.json.identifier] as? Data == payload.data(using: .utf8))
}

@Test
func pairingClipboardBuildsTextOnlyItem() {
    let payload = """
    {"version":"1","host":"192.168.1.1","port":8443,"code":"TEST","expiresAt":"2026-12-31T23:59:59Z","certificateFingerprint":"abc123"}
    """
    let item = PairingClipboard.makeTextPasteboardItem(payload: payload)

    #expect(item[UTType.plainText.identifier] as? String == payload)
    #expect(item[UTType.utf8PlainText.identifier] as? String == payload)
    #expect(item[UTType.text.identifier] as? String == payload)
    #expect(item[UTType.json.identifier] as? Data == payload.data(using: .utf8))
    #expect(item[UTType.png.identifier] == nil)
}

@Test
func automaticPairingRequiresExplicitForegroundConsent() {
    #expect(!PairingClipboard.canAutomaticallyPair(enabled: false, foreground: true, unlocked: true))
    #expect(!PairingClipboard.canAutomaticallyPair(enabled: true, foreground: false, unlocked: true))
    #expect(!PairingClipboard.canAutomaticallyPair(enabled: true, foreground: true, unlocked: false))
    #expect(PairingClipboard.canAutomaticallyPair(enabled: true, foreground: true, unlocked: true))
}

@Test
@MainActor
func automaticPairingDefaultsOffAndDoesNotStartInBackground() async throws {
    let defaults = UserDefaults.standard
    let key = PairingClipboard.automaticPairingPreferenceKey
    let previous = defaults.object(forKey: key)
    defaults.removeObject(forKey: key)
    defer {
        if let previous { defaults.set(previous, forKey: key) } else { defaults.removeObject(forKey: key) }
    }
    let container = try await makeInMemoryContainer(enabledTypes: [.steps])
    let state = AppState(modelContainer: container)
    #expect(!state.semiAutomaticPairingEnabled)
    state.handleScenePhaseChange(.background)
    state.startAutomaticPairingIfNeeded()
    #expect(!state.isServerStarting)
    #expect(!state.isServerRunning)
    #expect(state.lastAutomaticPairingCopyAt == nil)
}

@Test @MainActor
func automaticSharingNeedsExplicitConsentAndForegroundAuthorization() {
    #expect(AppState.canAutomaticallyShare(enabled: true, foreground: true, unlocked: true,
        authorizationRequested: true, hasTypes: true, manuallyStopped: false))
    for missing in 0..<6 {
        #expect(!AppState.canAutomaticallyShare(enabled: missing != 0,
            foreground: missing != 1, unlocked: missing != 2,
            authorizationRequested: missing != 3, hasTypes: missing != 4,
            manuallyStopped: missing == 5))
    }
}
