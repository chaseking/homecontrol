import AppKit
import SwiftUI

@main
struct HomeControlApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) private var delegate
    @State private var model = AppModel.shared

    var body: some Scene {
        MenuBarExtra {
            MenuBarView()
                .environment(model)
        } label: {
            Image(systemName: model.config.menu.icon)
        }
        .menuBarExtraStyle(.window)

        Window("HomeControl Settings", id: "settings") {
            SettingsView()
                .environment(model)
                .frame(minWidth: 780, minHeight: 520)
        }
        .windowStyle(.hiddenTitleBar)
        .windowToolbarStyle(.unifiedCompact)
        .defaultSize(width: 900, height: 620)
        .windowResizability(.contentMinSize)
    }
}

final class AppDelegate: NSObject, NSApplicationDelegate {
    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)
        let args = CommandLine.arguments
        if let i = args.firstIndex(of: "--snapshot") {
            let dir = i + 1 < args.count ? args[i + 1] : NSTemporaryDirectory() + "homecontrol-snapshots"
            MainActor.assumeIsolated { Snapshot.run(URL(fileURLWithPath: dir)) }
            return
        }
        MainActor.assumeIsolated { AppModel.shared.start() }
    }

    func applicationWillTerminate(_ notification: Notification) {
        MainActor.assumeIsolated { if !AppModel.shared.readOnly { AppModel.shared.shutdown() } }
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { false }
}

/// Shows the settings window on the current Space and brings the (normally Dock-less) app to the front.
///
/// Closing a SwiftUI `Window` only orders it out, and the hidden window keeps the Space it was last on, so
/// reopening it would switch back to that desktop. `.moveToActiveSpace` makes it come to the Space you're on
/// instead, whether it was closed or still open on another desktop.
@MainActor
func showSettings(_ openWindow: OpenWindowAction) {
    func settingsWindow() -> NSWindow? { NSApp.windows.first { $0.identifier?.rawValue == "settings" } }
    func bringHere(_ w: NSWindow) {
        w.collectionBehavior.insert(.moveToActiveSpace)
        w.collectionBehavior.remove(.canJoinAllSpaces)
        w.makeKeyAndOrderFront(nil)
    }
    NSApp.setActivationPolicy(.regular)
    // An existing window must move here before the app activates, or activation follows it to its old Space.
    if let w = settingsWindow() { bringHere(w) }
    openWindow(id: "settings")
    NSApp.activate(ignoringOtherApps: true)
    DispatchQueue.main.async {
        if let w = settingsWindow() { bringHere(w) }
    }
}

/// Called when the settings window closes: hide the Dock icon again without switching desktops.
///
/// Going back to `.accessory` takes activation away from us, and macOS then activates the app that was in front
/// before, which may live on another Space (the one Settings was opened on, if the window was dragged here).
/// So first hand activation to the front-most app with a window on the current Space, then drop the Dock icon.
@MainActor
func settingsDidClose() {
    if let next = frontmostAppOnCurrentSpace() {
        NSApp.yieldActivation(to: next)
        next.activate()
    }
    DispatchQueue.main.asyncAfter(deadline: .now() + 0.15) {
        // Settings may have been reopened in the meantime.
        guard !(NSApp.windows.contains { $0.identifier?.rawValue == "settings" && $0.isVisible }) else { return }
        NSApp.setActivationPolicy(.accessory)
    }
}

/// The app owning the top-most normal window on the current Space (on-screen windows come front to back).
/// Reading owner and layer needs no screen-recording permission.
private func frontmostAppOnCurrentSpace() -> NSRunningApplication? {
    guard let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID)
            as? [[String: Any]] else { return nil }
    let me = ProcessInfo.processInfo.processIdentifier
    for w in list {
        guard (w[kCGWindowLayer as String] as? Int) == 0,
              let pid = w[kCGWindowOwnerPID as String] as? pid_t, pid != me,
              (w[kCGWindowAlpha as String] as? Double ?? 1) > 0,
              let app = NSRunningApplication(processIdentifier: pid), app.activationPolicy == .regular
        else { continue }
        return app
    }
    return nil
}
