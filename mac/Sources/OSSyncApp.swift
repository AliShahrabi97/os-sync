// The menu-bar app. Opening it again (Finder, Spotlight) shows the same panel in a window,
// for when the icon is hidden behind the notch.

import SwiftUI

let appName = Bundle.main.object(forInfoDictionaryKey: "CFBundleName") as? String ?? "OS Sync"

final class AppDelegate: NSObject, NSApplicationDelegate {
    let engine = Engine()
    private var window: NSWindow?

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        showWindow()
        return false
    }

    func applicationWillTerminate(_ notification: Notification) {
        engine.shutDown()
    }

    private func showWindow() {
        if window == nil {
            let w = NSWindow(contentViewController: NSHostingController(rootView: PanelView().environmentObject(engine)))
            w.title = appName
            w.styleMask = [.titled, .closable]
            w.isReleasedWhenClosed = false
            w.center()
            window = w
        }
        NSApp.activate(ignoringOtherApps: true)
        window?.makeKeyAndOrderFront(nil)
    }
}

struct MenuBarLabel: View {
    @ObservedObject var engine: Engine

    var body: some View {
        let badge = engine.panel?.badge ?? 0
        let wrong = engine.stopped != nil || !(engine.panel?.errors.isEmpty ?? true)
        HStack(spacing: 3) {
            Image(systemName: wrong ? "exclamationmark.triangle" : "arrow.triangle.2.circlepath")
            if badge > 0 { Text("\(badge)") }
        }
        .accessibilityLabel("\(appName), \(badge) to look at")
    }
}

@main
struct OSSyncApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) private var delegate

    var body: some Scene {
        MenuBarExtra {
            PanelView().environmentObject(delegate.engine)
        } label: {
            MenuBarLabel(engine: delegate.engine)
        }
        .menuBarExtraStyle(.window)
    }
}
