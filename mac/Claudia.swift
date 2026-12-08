import AppKit
import WebKit
import Darwin
import Foundation

// Стив-бридж — native window around the Claude Code bridge, in the OpenJarvis Voice style.

/// Keeps bridge.log small: when it grows past 1 MB, only its last 200 KB (whole lines) are kept.
/// Runs before the log is opened for writing, so the bridge never appends after a gap.
func trimBridgeLog(_ url: URL, maxBytes: Int = 1_000_000, keepBytes: Int = 200_000) {
    guard let attrs = try? FileManager.default.attributesOfItem(atPath: url.path),
          let size = attrs[.size] as? Int, size > maxBytes,
          let data = try? Data(contentsOf: url) else { return }
    let tail = Data(data.suffix(keepBytes))
    var body = tail
    if let newline = tail.firstIndex(of: 0x0A) {
        body = Data(tail[(newline + 1)...])
    }
    try? body.write(to: url, options: .atomic)
}

final class JarvisWindow: NSWindow {
    override var canBecomeKey: Bool { true }
}

final class AppDelegate: NSObject, NSApplicationDelegate, WKScriptMessageHandler, WKNavigationDelegate, WKUIDelegate {
    private var window: JarvisWindow?
    private var webView: WKWebView?
    private var bridge: Process?
    private var bridgeInput: FileHandle?
    private var bridgeBuffer = Data()
    private let bridgeLock = NSLock()
    private var pageLoaded = false
    private var pendingEvents: [String] = []

    private let home = FileManager.default.homeDirectoryForCurrentUser

    // Voice runtime: a single archive inside the app, unpacked outside the bundle on demand.
    private var runtimeArchive: URL { resources.appendingPathComponent("python-runtime.tar.gz") }
    private var runtimeDir: URL { home.appendingPathComponent("Library/Application Support/Stiw Bridge/python") }
    private var runtimeReady: Bool { FileManager.default.isExecutableFile(atPath: runtimeDir.appendingPathComponent("bin/python3").path) }

    private func beginBridgeAfterRuntimeCheck() {
        guard !runtimeReady, FileManager.default.fileExists(atPath: runtimeArchive.path) else { startBridge(); return }
        let alert = NSAlert()
        alert.messageText = "Распаковать голосовой модуль?"
        alert.informativeText = "Для голосового ввода нужен Python с распознаванием речи (около 300 МБ, займёт около минуты). Можно сделать это сейчас или позже, из меню приложения."
        alert.addButton(withTitle: "Распаковать сейчас")
        alert.addButton(withTitle: "Позже")
        if alert.runModal() == .alertFirstButtonReturn { unpackVoiceRuntime() } else { startBridge() }
    }

    @objc func unpackVoiceRuntime() {
        guard FileManager.default.fileExists(atPath: runtimeArchive.path) else { return }
        stopBridge()
        try? FileManager.default.removeItem(at: runtimeDir)
        try? FileManager.default.createDirectory(at: runtimeDir, withIntermediateDirectories: true)
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/tar")
        process.arguments = ["-xzf", runtimeArchive.path, "-C", runtimeDir.path]
        process.terminationHandler = { [weak self] finished in
            DispatchQueue.main.async {
                if finished.terminationStatus != 0 {
                    let alert = NSAlert()
                    alert.messageText = "Не удалось распаковать голосовой модуль"
                    alert.runModal()
                }
                self?.startBridge()
            }
        }
        do { try process.run() } catch { startBridge() }
    }
    private var resources: URL { Bundle.main.bundleURL.appendingPathComponent("Contents/Resources") }

    /// Where the page and the bridge script come from. Development: when ~/.local/share/claudia/dev-source
    /// names a folder with the working sources, the app runs them directly, so an edit plus ⌘R is enough.
    /// Without that file the app uses its own bundle, as in a release.
    private var sourceDir: URL {
        let marker = home.appendingPathComponent(".local/share/claudia/dev-source")
        if let raw = try? String(contentsOf: marker, encoding: .utf8) {
            let dir = URL(fileURLWithPath: raw.trimmingCharacters(in: .whitespacesAndNewlines), isDirectory: true)
            if FileManager.default.fileExists(atPath: dir.appendingPathComponent("claudia_bridge.py").path) {
                return dir
            }
        }
        return resources
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.regular)
        installMenu()

        let config = WKWebViewConfiguration()
        let controller = WKUserContentController()
        ["bridge", "selectFolder", "selectFiles", "openPath"].forEach { controller.add(self, name: $0) }
        config.userContentController = controller
        config.mediaTypesRequiringUserActionForPlayback = []

        let view = WKWebView(frame: .zero, configuration: config)
        view.navigationDelegate = self
        view.uiDelegate = self
        view.setValue(false, forKey: "drawsBackground")
        webView = view

        let screen = NSScreen.main?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1100, height: 780)
        let width = min(1120, screen.width - 80)
        let height = min(800, screen.height - 60)
        let win = JarvisWindow(contentRect: NSRect(x: 0, y: 0, width: width, height: height),
                               styleMask: [.titled, .closable, .miniaturizable, .resizable],
                               backing: .buffered, defer: false)
        win.title = "Стив-бридж"
        win.isReleasedWhenClosed = false
        win.minSize = NSSize(width: 680, height: 520)
        win.backgroundColor = NSColor(red: 0.03, green: 0.05, blue: 0.11, alpha: 1)
        win.contentView = view
        win.center()
        win.setFrameAutosaveName("ClaudiaMainWindow")
        window = win

        let page = sourceDir.appendingPathComponent("index.html")
        view.loadFileURL(page, allowingReadAccessTo: sourceDir)
        win.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        beginBridgeAfterRuntimeCheck()
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }

    func applicationWillTerminate(_ notification: Notification) {
        stopBridge()
        webView?.configuration.userContentController.removeAllScriptMessageHandlers()
    }

    // MARK: - Web view

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        pageLoaded = true
        let queued = pendingEvents
        pendingEvents.removeAll()
        queued.forEach { deliver($0) }
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        NSLog("Claudia page error: \(error.localizedDescription)")
    }

    // Allow the microphone for voice input without an extra web prompt (macOS still asks once).
    // WKWebView only shows JavaScript dialogs if the app implements these; without them confirm() returns false silently.
    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        let alert = NSAlert()
        alert.messageText = message
        alert.addButton(withTitle: "Да")
        alert.addButton(withTitle: "Отмена")
        completionHandler(alert.runModal() == .alertFirstButtonReturn)
    }

    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        let alert = NSAlert()
        alert.messageText = message
        alert.addButton(withTitle: "OK")
        alert.runModal()
        completionHandler()
    }

    func webView(_ webView: WKWebView, requestMediaCapturePermissionFor origin: WKSecurityOrigin,
                 initiatedByFrame frame: WKFrameInfo, type: WKMediaCaptureType,
                 decisionHandler: @escaping (WKPermissionDecision) -> Void) {
        decisionHandler(.grant)
    }

    // Links from Claude's answers open in the default browser.
    func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        if let url = navigationAction.request.url, ["http", "https"].contains(url.scheme ?? "") {
            NSWorkspace.shared.open(url)
            decisionHandler(.cancel)
            return
        }
        decisionHandler(.allow)
    }

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        switch message.name {
        case "bridge": send(message.body)
        case "selectFolder": selectFolder()
        case "selectFiles": selectFiles()
        case "openPath":
            if let path = message.body as? String, FileManager.default.fileExists(atPath: path) {
                NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: path)])
            }
        default: break
        }
    }

    // MARK: - Panels

    private func selectFolder() {
        let panel = NSOpenPanel()
        panel.title = "Рабочая папка для Claude Code"
        panel.message = "Claude Code сможет читать и менять файлы в этой папке."
        panel.prompt = "Выбрать папку"
        panel.canChooseFiles = false
        panel.canChooseDirectories = true
        panel.allowsMultipleSelection = false
        panel.directoryURL = home.appendingPathComponent("Desktop")
        runPanel(panel) { [weak self] urls in
            guard let url = urls.first else { return }
            self?.send(["type": "set", "cwd": url.path])
        }
    }

    private func selectFiles() {
        let panel = NSOpenPanel()
        panel.title = "Прикрепить файлы для Claude"
        panel.prompt = "Прикрепить"
        panel.canChooseFiles = true
        panel.canChooseDirectories = true
        panel.allowsMultipleSelection = true
        runPanel(panel) { [weak self] urls in
            let paths = urls.map { $0.path }
            guard !paths.isEmpty, let json = try? JSONSerialization.data(withJSONObject: paths),
                  let literal = String(data: json, encoding: .utf8) else { return }
            self?.evaluate("filesSelected(\(literal))")
        }
    }

    private func runPanel(_ panel: NSOpenPanel, completion: @escaping ([URL]) -> Void) {
        NSApp.activate(ignoringOtherApps: true)
        if let window {
            panel.beginSheetModal(for: window) { response in completion(response == .OK ? panel.urls : []) }
        } else {
            completion(panel.runModal() == .OK ? panel.urls : [])
        }
    }

    // MARK: - Bridge

    private func startBridge() {
        guard bridge?.isRunning != true else { return }
        let script = sourceDir.appendingPathComponent("claudia_bridge.py")
        // The bundled runtime, unpacked on first launch. Falls back to the system Python only when it is missing.
        let voicePython = runtimeDir.appendingPathComponent("bin/python3")
        let python: URL = FileManager.default.isExecutableFile(atPath: voicePython.path)
            ? voicePython
            : URL(fileURLWithPath: "/usr/bin/python3")

        let process = Process()
        process.executableURL = python
        process.arguments = ["-u", script.path]
        process.currentDirectoryURL = home
        var environment = ProcessInfo.processInfo.environment
        environment["PATH"] = "\(home.path)/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
        environment["PYTHONUNBUFFERED"] = "1"
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        process.environment = environment

        let input = Pipe()
        let output = Pipe()
        process.standardInput = input
        process.standardOutput = output
        do {
            let logDir = home.appendingPathComponent(".local/share/claudia")
            try FileManager.default.createDirectory(at: logDir, withIntermediateDirectories: true)
            let log = logDir.appendingPathComponent("bridge.log")
            if !FileManager.default.fileExists(atPath: log.path) {
                FileManager.default.createFile(atPath: log.path, contents: nil)
            }
            trimBridgeLog(log)
            let logHandle = try FileHandle(forWritingTo: log)
            try logHandle.seekToEnd()
            process.standardError = logHandle
            try process.run()
            bridge = process
            bridgeInput = input.fileHandleForWriting
            output.fileHandleForReading.readabilityHandler = { [weak self] handle in
                let data = handle.availableData
                if data.isEmpty { handle.readabilityHandler = nil; return }
                self?.receive(data)
            }
            process.terminationHandler = { [weak self] task in
                DispatchQueue.main.async {
                    guard let self, self.bridge === task else { return }
                    self.bridge = nil
                    self.bridgeInput = nil
                    self.deliver("{\"event\":\"bridge_down\"}")
                }
            }
        } catch {
            deliver("{\"event\":\"error\",\"message\":\"Не удалось запустить мост Claude: \(error.localizedDescription)\"}")
        }
    }

    private func send(_ body: Any) {
        if bridge?.isRunning != true { startBridge() }
        guard let input = bridgeInput, JSONSerialization.isValidJSONObject(body),
              let data = try? JSONSerialization.data(withJSONObject: body) else { return }
        do { try input.write(contentsOf: data + Data([0x0a])) } catch {
            NSLog("Claudia bridge write failed: \(error.localizedDescription)")
        }
    }

    private func receive(_ data: Data) {
        bridgeLock.lock()
        bridgeBuffer.append(data)
        var lines: [String] = []
        while let newline = bridgeBuffer.firstIndex(of: 0x0a) {
            if let line = String(data: bridgeBuffer.prefix(upTo: newline), encoding: .utf8) { lines.append(line) }
            bridgeBuffer.removeSubrange(...newline)
        }
        bridgeLock.unlock()
        DispatchQueue.main.async { [weak self] in lines.forEach { self?.deliver($0) } }
    }

    private func deliver(_ jsonLine: String) {
        guard pageLoaded else { pendingEvents.append(jsonLine); return }
        guard let data = try? JSONSerialization.data(withJSONObject: [jsonLine]),
              let array = String(data: data, encoding: .utf8) else { return }
        evaluate("bridgeEvent(\(array.dropFirst().dropLast()))")
    }

    private func evaluate(_ script: String) {
        DispatchQueue.main.async { [weak self] in self?.webView?.evaluateJavaScript(script) }
    }

    /// ⌘R: restart the bridge and reload the page, so edits to the sources show up at once.
    @objc private func reloadApp() {
        stopBridge()
        pageLoaded = false
        pendingEvents.removeAll()
        let page = sourceDir.appendingPathComponent("index.html")
        webView?.loadFileURL(page, allowingReadAccessTo: sourceDir)
        beginBridgeAfterRuntimeCheck()
    }

    private func stopBridge() {
        bridgeInput?.closeFile()
        bridgeInput = nil
        if let bridge, bridge.isRunning {
            let pid = bridge.processIdentifier
            bridge.terminate()
            DispatchQueue.global().asyncAfter(deadline: .now() + 1.0) { _ = kill(pid, SIGKILL) }
        }
        bridge = nil
    }

    private func installMenu() {
        let main = NSMenu()
        let appItem = NSMenuItem()
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "Скрыть Стив-бридж", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        let reloadItem = NSMenuItem(title: "Перезагрузить", action: #selector(reloadApp), keyEquivalent: "r")
        reloadItem.target = self
        appMenu.addItem(reloadItem)
        let unpackItem = NSMenuItem(title: "Распаковать голосовой модуль", action: #selector(unpackVoiceRuntime), keyEquivalent: "")
        unpackItem.target = self
        appMenu.addItem(unpackItem)
        appMenu.addItem(NSMenuItem.separator())
        appMenu.addItem(withTitle: "Выйти из Стив-бриджа", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appItem.submenu = appMenu
        main.addItem(appItem)

        // Edit menu so ⌘C / ⌘V / ⌘A / ⌘Z work inside the text field.
        let editItem = NSMenuItem()
        let editMenu = NSMenu(title: "Правка")
        editMenu.addItem(withTitle: "Отменить", action: Selector(("undo:")), keyEquivalent: "z")
        editMenu.addItem(withTitle: "Повторить", action: Selector(("redo:")), keyEquivalent: "Z")
        editMenu.addItem(NSMenuItem.separator())
        editMenu.addItem(withTitle: "Вырезать", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "Копировать", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "Вставить", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "Выделить всё", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = editMenu
        main.addItem(editItem)
        NSApp.mainMenu = main
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.run()
