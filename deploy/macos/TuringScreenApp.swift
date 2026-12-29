import Cocoa
import Darwin
import Foundation

final class CappedLogWriter {
    let fileURL: URL
    let maxBytes: Int
    let trimTargetBytes: Int
    private let queue = DispatchQueue(label: "com.turing.screen.logwriter")
    private let formatter: DateFormatter

    init(fileURL: URL, maxBytes: Int = 500_000) {
        self.fileURL = fileURL
        self.maxBytes = max(10_000, maxBytes)
        self.trimTargetBytes = max(4_096, Int(Double(self.maxBytes) * 0.70))
        let df = DateFormatter()
        df.locale = Locale(identifier: "en_US_POSIX")
        df.dateFormat = "yyyy-MM-dd HH:mm:ss"
        self.formatter = df
        queue.sync {
            ensureDirectoryAndFileLocked()
            enforceLimitLocked()
        }
    }

    func ensureFileExists() {
        queue.sync {
            ensureDirectoryAndFileLocked()
        }
    }

    func clear() {
        queue.sync {
            ensureDirectoryAndFileLocked()
            rewriteLocked(Data())
        }
    }

    func append(_ data: Data) {
        guard !data.isEmpty else { return }
        queue.async { [self] in
            appendLocked(data)
        }
    }

    func appendSync(_ data: Data) {
        guard !data.isEmpty else { return }
        queue.sync {
            appendLocked(data)
        }
    }

    func appendLine(_ text: String, sync: Bool = false) {
        let ts = formatter.string(from: Date())
        let line = "[\(ts)] [launcher] \(text)\n"
        guard let data = line.data(using: .utf8) else { return }
        if sync {
            appendSync(data)
        } else {
            append(data)
        }
    }

    func flush() {
        queue.sync {}
    }

    private func ensureDirectoryAndFileLocked() {
        let dir = fileURL.deletingLastPathComponent()
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        if !FileManager.default.fileExists(atPath: fileURL.path) {
            FileManager.default.createFile(atPath: fileURL.path, contents: nil)
        }
    }

    private func currentFileSizeLocked() -> UInt64 {
        guard let attrs = try? FileManager.default.attributesOfItem(atPath: fileURL.path),
              let num = attrs[.size] as? NSNumber else {
            return 0
        }
        return num.uint64Value
    }

    private func readTailLocked(maxReadBytes: Int) -> Data {
        guard let handle = try? FileHandle(forReadingFrom: fileURL) else {
            return Data()
        }
        defer { try? handle.close() }
        let fileSize = handle.seekToEndOfFile()
        if fileSize == 0 {
            return Data()
        }
        let readLen = UInt64(maxReadBytes)
        let offset = fileSize > readLen ? (fileSize - readLen) : 0
        try? handle.seek(toOffset: offset)
        return handle.readDataToEndOfFile()
    }

    private func rewriteLocked(_ data: Data) {
        ensureDirectoryAndFileLocked()
        guard let handle = try? FileHandle(forUpdating: fileURL) else { return }
        defer { try? handle.close() }
        try? handle.seek(toOffset: 0)
        handle.write(data)
        try? handle.truncate(atOffset: UInt64(data.count))
        try? handle.synchronize()
    }

    private func enforceLimitLocked() {
        let size = currentFileSizeLocked()
        if size <= UInt64(maxBytes) {
            return
        }
        let existingTail = readTailLocked(maxReadBytes: maxBytes)
        let trimmed = trimDataToBoundary(existingTail, maxCount: min(trimTargetBytes, maxBytes))
        rewriteLocked(trimmed)
    }

    private func appendLocked(_ incoming: Data) {
        ensureDirectoryAndFileLocked()
        let chunk = incoming.count > maxBytes
            ? trimDataToBoundary(incoming, maxCount: maxBytes)
            : incoming

        let currentSize = currentFileSizeLocked()
        if currentSize + UInt64(chunk.count) <= UInt64(maxBytes) {
            if let handle = try? FileHandle(forWritingTo: fileURL) {
                defer { try? handle.close() }
                _ = try? handle.seekToEnd()
                handle.write(chunk)
                return
            }
        }

        var combined = readTailLocked(maxReadBytes: maxBytes)
        combined.append(chunk)
        let keepLimit = chunk.count > trimTargetBytes ? maxBytes : min(trimTargetBytes, maxBytes)
        let trimmed = trimDataToBoundary(combined, maxCount: keepLimit)
        rewriteLocked(trimmed)
    }

    private func trimDataToBoundary(_ data: Data, maxCount: Int) -> Data {
        guard maxCount > 0, data.count > maxCount else {
            return data
        }
        let startIdx = data.count - maxCount
        var slice = data.subdata(in: startIdx..<data.count)

        let searchLimit = min(4096, slice.count)
        if let nlOffset = slice.prefix(searchLimit).firstIndex(of: 0x0A), nlOffset + 1 < slice.count {
            slice = slice.subdata(in: (nlOffset + 1)..<slice.count)
            return slice
        }

        // Fallback: avoid splitting a multi-byte UTF-8 sequence at the head
        var idx = 0
        while idx < min(4, slice.count), (slice[idx] & 0xC0) == 0x80 {
            idx += 1
        }
        if idx > 0 && idx < slice.count {
            slice = slice.subdata(in: idx..<slice.count)
        }
        return slice
    }

    static func runSelfTest(path: String, maxBytes: Int) -> Int32 {
        let url = URL(fileURLWithPath: path)
        try? FileManager.default.removeItem(at: url)
        let writer = CappedLogWriter(fileURL: url, maxBytes: maxBytes)
        let targetTotal = maxBytes + 250_000
        var written = 0
        var seq = 0
        while written < targetTotal {
            let line = String(
                format: "2026-12-13 20:50:00 [selftest] 序号=%06d 日志截断测试数据 abcdefghijklmnopqrstuvwxyz0123456789\n",
                seq
            )
            if let d = line.data(using: .utf8) {
                writer.append(d)
                written += d.count
            }
            seq += 1
        }
        writer.flush()
        guard let result = try? Data(contentsOf: url) else {
            fputs("SELFTEST FAIL: unable to read \(path)\n", stderr)
            return 1
        }
        guard result.count <= maxBytes else {
            fputs("SELFTEST FAIL: file size \(result.count) exceeds limit \(maxBytes)\n", stderr)
            return 1
        }
        guard let decoded = String(data: result, encoding: .utf8) else {
            fputs("SELFTEST FAIL: truncated output is not valid UTF-8\n", stderr)
            return 1
        }
        let lastSeq = String(format: "序号=%06d", seq - 1)
        guard decoded.contains(lastSeq) else {
            fputs("SELFTEST FAIL: newest line \(lastSeq) missing after truncation\n", stderr)
            return 1
        }
        print("SELFTEST PASS: wrote=\(written)B, kept=\(result.count)B (<= \(maxBytes)B), latest=\(lastSeq)")
        try? FileManager.default.removeItem(at: url)
        return 0
    }
}

final class AppDelegate: NSObject, NSApplicationDelegate {
    private struct Config {
        let repoPath: String
        let bindHost: String
        let webPort: String
        let maxLogBytes: Int
    }

    private lazy var config: Config = loadConfig()
    private lazy var logURL: URL = {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Logs/turing-screen.log")
    }()
    private lazy var logWriter = CappedLogWriter(fileURL: logURL, maxBytes: config.maxLogBytes)

    private var statusItem: NSStatusItem!
    private var statusMenuItem: NSMenuItem!
    private var toggleMenuItem: NSMenuItem!
    private var restartMenuItem: NSMenuItem!
    private var openPreviewMenuItem: NSMenuItem!
    private var openSettingsMenuItem: NSMenuItem!
    private var resetScreenMenuItem: NSMenuItem!
    private var launchAtLoginMenuItem: NSMenuItem!

    private let launchAgentLabel = "com.turing.screen.launcher"
    private lazy var launchAgentURL: URL = {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/LaunchAgents/\(launchAgentLabel).plist")
    }()

    private var childProcess: Process?
    private var childPipe: Pipe?
    private var resetScreenProcess: Process?
    private var resetStreamDeckProcess: Process?
    private var expectedStop = false
    private var isStopping = false
    private var isTerminating = false
    private var powerObserver: NSObjectProtocol?

    private func loadConfig() -> Config {
        let info = Bundle.main.infoDictionary ?? [:]
        let defaultRepo = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Documents/git/turing-screen-mcp").path
        let repoPath = (info["TuringRepoPath"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
        let bindHost = (info["TuringBindHost"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
        let webPort = (info["TuringWebPort"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
        let maxLog = (info["TuringMaxLogBytes"] as? NSNumber)?.intValue ?? 500_000
        return Config(
            repoPath: (repoPath?.isEmpty == false ? repoPath! : defaultRepo),
            bindHost: (bindHost?.isEmpty == false ? bindHost! : "0.0.0.0"),
            webPort: (webPort?.isEmpty == false ? webPort! : "8765"),
            maxLogBytes: maxLog
        )
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        if let bundleId = Bundle.main.bundleIdentifier {
            let currentPid = ProcessInfo.processInfo.processIdentifier
            let others = NSRunningApplication.runningApplications(withBundleIdentifier: bundleId)
                .filter { $0.processIdentifier != currentPid }
            if !others.isEmpty {
                NSApp.terminate(nil)
                return
            }
        }

        setupStatusBar()
        powerObserver = NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.willPowerOffNotification,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            self?.stopDaemon(waitSync: true)
        }

        logWriter.appendLine("Turing Screen launcher started (repo=\(config.repoPath), maxLogBytes=\(config.maxLogBytes))")
        startDaemon()
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        DispatchQueue.main.async { [weak self] in
            self?.statusItem?.button?.performClick(nil)
        }
        return false
    }

    func applicationWillTerminate(_ notification: Notification) {
        isTerminating = true
        if let obs = powerObserver {
            NSWorkspace.shared.notificationCenter.removeObserver(obs)
            powerObserver = nil
        }
        if let proc = resetScreenProcess, proc.isRunning {
            proc.terminate()
        }
        stopDaemon(waitSync: true)
        logWriter.appendLine("Turing Screen launcher exited.", sync: true)
    }

    private func setupStatusBar() {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        if let button = statusItem.button {
            if let img = NSImage(systemSymbolName: "display", accessibilityDescription: "Turing Screen") {
                img.isTemplate = true
                button.image = img
                button.imagePosition = .imageOnly
            } else {
                button.title = "TS"
            }
            button.toolTip = "Turing Screen 3.5\""
        }

        let menu = NSMenu()
        statusMenuItem = NSMenuItem(title: "状态：准备启动…", action: nil, keyEquivalent: "")
        statusMenuItem.isEnabled = false
        menu.addItem(statusMenuItem)
        menu.addItem(NSMenuItem.separator())

        openPreviewMenuItem = NSMenuItem(
            title: "打开网页预览",
            action: #selector(openPreview),
            keyEquivalent: "o"
        )
        openPreviewMenuItem.target = self
        menu.addItem(openPreviewMenuItem)

        openSettingsMenuItem = NSMenuItem(
            title: "功能设置",
            action: #selector(openSettings),
            keyEquivalent: ","
        )
        openSettingsMenuItem.target = self
        menu.addItem(openSettingsMenuItem)

        toggleMenuItem = NSMenuItem(
            title: "停止主程序",
            action: #selector(toggleDaemon),
            keyEquivalent: ""
        )
        toggleMenuItem.target = self
        menu.addItem(toggleMenuItem)

        restartMenuItem = NSMenuItem(
            title: "重启主程序",
            action: #selector(restartDaemon),
            keyEquivalent: "r"
        )
        restartMenuItem.target = self
        menu.addItem(restartMenuItem)

        resetScreenMenuItem = NSMenuItem(
            title: "重置小屏硬件",
            action: #selector(resetTuringScreenHardware),
            keyEquivalent: ""
        )
        resetScreenMenuItem.target = self
        menu.addItem(resetScreenMenuItem)

        let resetStreamDeckItem = NSMenuItem(
            title: "重置 Stream Deck USB",
            action: #selector(resetStreamDeckUSB),
            keyEquivalent: ""
        )
        resetStreamDeckItem.target = self
        menu.addItem(resetStreamDeckItem)

        menu.addItem(NSMenuItem.separator())

        launchAtLoginMenuItem = NSMenuItem(
            title: "开机自动启动",
            action: #selector(toggleLaunchAtLogin),
            keyEquivalent: ""
        )
        launchAtLoginMenuItem.target = self
        menu.addItem(launchAtLoginMenuItem)
        updateLaunchAtLoginState()

        menu.addItem(NSMenuItem.separator())

        let openLogItem = NSMenuItem(
            title: "查看运行日志",
            action: #selector(openLogFile),
            keyEquivalent: "l"
        )
        openLogItem.target = self
        menu.addItem(openLogItem)

        let clearLogItem = NSMenuItem(
            title: "清空运行日志",
            action: #selector(clearLogFile),
            keyEquivalent: ""
        )
        clearLogItem.target = self
        menu.addItem(clearLogItem)

        let quitItem = NSMenuItem(
            title: "退出 Turing Screen",
            action: #selector(quitApp),
            keyEquivalent: "q"
        )
        quitItem.target = self
        menu.addItem(quitItem)

        statusItem.menu = menu
        updateMenuState(statusText: "状态：准备启动…", running: false)
    }

    private func updateMenuState(statusText: String, running: Bool) {
        statusMenuItem.title = statusText
        toggleMenuItem.title = running ? "停止主程序" : "启动主程序"
        restartMenuItem.isEnabled = true
        openPreviewMenuItem.isEnabled = running
        openSettingsMenuItem.isEnabled = running
        statusItem.button?.appearsDisabled = !running
    }

    private func cleanupStaleRunPreview() {
        let pgrep = Process()
        pgrep.executableURL = URL(fileURLWithPath: "/usr/bin/pgrep")
        pgrep.arguments = ["-f", "scripts/run_preview.py"]
        let pipe = Pipe()
        pgrep.standardOutput = pipe
        pgrep.standardError = FileHandle.nullDevice
        do {
            try pgrep.run()
        } catch {
            return
        }
        let out = pipe.fileHandleForReading.readDataToEndOfFile()
        pgrep.waitUntilExit()
        guard pgrep.terminationStatus == 0,
              let text = String(data: out, encoding: .utf8) else {
            return
        }
        let myPid = ProcessInfo.processInfo.processIdentifier
        let pids = text.split(whereSeparator: \.isNewline)
            .compactMap { Int32($0.trimmingCharacters(in: .whitespaces)) }
            .filter { $0 > 0 && $0 != myPid }
        guard !pids.isEmpty else { return }

        logWriter.appendLine("Cleaning up stale run_preview.py PID(s): \(pids.map(String.init).joined(separator: ", "))")
        for pid in pids {
            kill(pid, SIGTERM)
        }
        for _ in 0..<20 {
            let alive = pids.filter { kill($0, 0) == 0 }
            if alive.isEmpty {
                return
            }
            usleep(100_000)
        }
        for pid in pids where kill(pid, 0) == 0 {
            kill(pid, SIGKILL)
        }
        usleep(150_000)
    }

    private func startDaemon() {
        if let proc = childProcess, proc.isRunning {
            return
        }

        let repoURL = URL(fileURLWithPath: config.repoPath)
        let pythonURL = repoURL.appendingPathComponent(".venv/bin/python")
        let scriptURL = repoURL.appendingPathComponent("scripts/run_preview.py")
        guard FileManager.default.isExecutableFile(atPath: pythonURL.path) else {
            let msg = "Missing executable: \(pythonURL.path)"
            logWriter.appendLine("ERROR: \(msg)")
            updateMenuState(statusText: "状态：未找到 .venv Python", running: false)
            return
        }
        guard FileManager.default.fileExists(atPath: scriptURL.path) else {
            let msg = "Missing script: \(scriptURL.path)"
            logWriter.appendLine("ERROR: \(msg)")
            updateMenuState(statusText: "状态：未找到主程序脚本", running: false)
            return
        }

        cleanupStaleRunPreview()

        let proc = Process()
        proc.executableURL = pythonURL
        proc.arguments = [
            scriptURL.path,
            "--host", config.bindHost,
            "--web-port", config.webPort,
        ]
        proc.currentDirectoryURL = repoURL

        var env = ProcessInfo.processInfo.environment
        let extraPath = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        if let curPath = env["PATH"], !curPath.isEmpty {
            env["PATH"] = "\(extraPath):\(curPath)"
        } else {
            env["PATH"] = extraPath
        }
        env["PYTHONUNBUFFERED"] = "1"
        proc.environment = env

        let pipe = Pipe()
        proc.standardOutput = pipe
        proc.standardError = pipe

        let writer = logWriter
        pipe.fileHandleForReading.readabilityHandler = { handle in
            let data = handle.availableData
            if data.isEmpty {
                handle.readabilityHandler = nil
                return
            }
            writer.append(data)
        }

        expectedStop = false
        proc.terminationHandler = { [weak self] terminated in
            pipe.fileHandleForReading.readabilityHandler = nil
            try? pipe.fileHandleForReading.close()
            DispatchQueue.main.async {
                guard let self = self else { return }
                guard self.childProcess === terminated else { return }
                self.childProcess = nil
                self.childPipe = nil
                let code = terminated.terminationStatus
                if self.expectedStop || terminated.terminationReason == .exit && code == 0 {
                    self.logWriter.appendLine("Daemon stopped (exit code \(code)).")
                    self.updateMenuState(statusText: "状态：已停止", running: false)
                } else {
                    self.logWriter.appendLine("Daemon exited unexpectedly (code \(code)).")
                    self.updateMenuState(statusText: "状态：异常退出 (code \(code))", running: false)
                }
            }
        }

        do {
            try proc.run()
            childProcess = proc
            childPipe = pipe
            logWriter.appendLine("Started run_preview.py (PID \(proc.processIdentifier)) on \(config.bindHost):\(config.webPort)")
            updateMenuState(statusText: "状态：运行中 (127.0.0.1:\(config.webPort))", running: true)
        } catch {
            pipe.fileHandleForReading.readabilityHandler = nil
            try? pipe.fileHandleForReading.close()
            logWriter.appendLine("ERROR: Failed to launch daemon: \(error.localizedDescription)")
            updateMenuState(statusText: "状态：启动失败", running: false)
        }
    }

    private func stopDaemon(waitSync: Bool) {
        guard !isStopping else { return }
        isStopping = true
        defer { isStopping = false }

        guard let proc = childProcess else {
            updateMenuState(statusText: "状态：已停止", running: false)
            return
        }

        expectedStop = true
        let pid = proc.processIdentifier
        if proc.isRunning {
            logWriter.appendLine("Stopping run_preview.py (PID \(pid))...", sync: waitSync)
            proc.terminate()
            if waitSync {
                for _ in 0..<30 {
                    if !proc.isRunning {
                        break
                    }
                    usleep(100_000)
                }
                if proc.isRunning {
                    logWriter.appendLine("Force killing run_preview.py (PID \(pid)) after timeout.", sync: true)
                    kill(pid, SIGKILL)
                    proc.waitUntilExit()
                }
            }
        }

        if waitSync {
            childPipe?.fileHandleForReading.readabilityHandler = nil
            try? childPipe?.fileHandleForReading.close()
            childProcess = nil
            childPipe = nil
            updateMenuState(statusText: "状态：已停止", running: false)
        }
    }

    @objc private func toggleDaemon() {
        if resetScreenProcess != nil {
            logWriter.appendLine("Display hardware reset in progress; ignoring toggle request.")
            return
        }
        if let proc = childProcess, proc.isRunning {
            stopDaemon(waitSync: true)
        } else {
            startDaemon()
        }
    }

    @objc private func restartDaemon() {
        if resetScreenProcess != nil {
            logWriter.appendLine("Display hardware reset in progress; ignoring restart request.")
            return
        }
        logWriter.appendLine("Restart requested from menu bar.")
        stopDaemon(waitSync: true)
        startDaemon()
    }

    @objc private func resetTuringScreenHardware() {
        if resetScreenProcess != nil {
            logWriter.appendLine("Display hardware reset already in progress; skipping duplicate request.")
            return
        }
        logWriter.appendLine("Turing screen hardware reset requested from menu bar.")
        stopDaemon(waitSync: true)
        cleanupStaleRunPreview()
        updateMenuState(statusText: "状态：正在复位小屏硬件…", running: false)
        toggleMenuItem.isEnabled = false
        restartMenuItem.isEnabled = false
        resetScreenMenuItem.isEnabled = false

        let repoURL = URL(fileURLWithPath: config.repoPath)
        let proc = Process()
        proc.executableURL = repoURL.appendingPathComponent(".venv/bin/python")
        proc.arguments = [
            repoURL.appendingPathComponent("scripts/reset_turing_screen.py").path,
        ]
        proc.currentDirectoryURL = repoURL

        var env = ProcessInfo.processInfo.environment
        let extraPath = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        if let curPath = env["PATH"], !curPath.isEmpty {
            env["PATH"] = "\(extraPath):\(curPath)"
        } else {
            env["PATH"] = extraPath
        }
        env["PYTHONUNBUFFERED"] = "1"
        proc.environment = env

        let pipe = Pipe()
        proc.standardOutput = pipe
        proc.standardError = pipe
        pipe.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let data = handle.availableData
            if data.isEmpty {
                handle.readabilityHandler = nil
                return
            }
            if let text = String(data: data, encoding: .utf8) {
                let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
                if !trimmed.isEmpty {
                    self?.logWriter.appendLine("[reset-screen] \(trimmed)")
                }
            }
        }
        proc.terminationHandler = { [weak self] finished in
            pipe.fileHandleForReading.readabilityHandler = nil
            try? pipe.fileHandleForReading.close()
            DispatchQueue.main.async {
                guard let self = self else { return }
                self.resetScreenProcess = nil
                self.toggleMenuItem.isEnabled = true
                self.restartMenuItem.isEnabled = true
                self.resetScreenMenuItem.isEnabled = true
                self.logWriter.appendLine(
                    "Turing screen hardware reset finished (exit \(finished.terminationStatus))."
                )
                if !self.isTerminating {
                    self.startDaemon()
                }
            }
        }
        resetScreenProcess = proc
        do {
            try proc.run()
        } catch {
            pipe.fileHandleForReading.readabilityHandler = nil
            try? pipe.fileHandleForReading.close()
            resetScreenProcess = nil
            toggleMenuItem.isEnabled = true
            restartMenuItem.isEnabled = true
            resetScreenMenuItem.isEnabled = true
            logWriter.appendLine("ERROR: Failed to run Turing screen reset: \(error.localizedDescription)")
            if !isTerminating {
                startDaemon()
            }
        }
    }

    @objc private func resetStreamDeckUSB() {
        if resetStreamDeckProcess != nil {
            logWriter.appendLine("Stream Deck USB reset already in progress; skipping duplicate request.")
            return
        }
        logWriter.appendLine("Stream Deck USB reset requested from menu bar.")
        let repoURL = URL(fileURLWithPath: config.repoPath)
        let proc = Process()
        proc.executableURL = repoURL.appendingPathComponent(".venv/bin/python")
        proc.arguments = [
            repoURL.appendingPathComponent("scripts/reset_streamdeck_usb.py").path,
            "--force",
        ]
        proc.currentDirectoryURL = repoURL
        let pipe = Pipe()
        proc.standardOutput = pipe
        proc.standardError = pipe
        pipe.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let data = handle.availableData
            if data.isEmpty {
                handle.readabilityHandler = nil
                return
            }
            if let text = String(data: data, encoding: .utf8) {
                let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
                if !trimmed.isEmpty {
                    self?.logWriter.appendLine("[reset-streamdeck] \(trimmed)")
                }
            }
        }
        proc.terminationHandler = { [weak self] finished in
            pipe.fileHandleForReading.readabilityHandler = nil
            try? pipe.fileHandleForReading.close()
            DispatchQueue.main.async {
                self?.resetStreamDeckProcess = nil
            }
            self?.logWriter.appendLine(
                "Stream Deck USB reset finished (exit \(finished.terminationStatus))."
            )
        }
        resetStreamDeckProcess = proc
        do {
            try proc.run()
        } catch {
            resetStreamDeckProcess = nil
            logWriter.appendLine("ERROR: Failed to run Stream Deck reset: \(error.localizedDescription)")
        }
    }

    @objc private func openPreview() {
        if let url = URL(string: "http://127.0.0.1:\(config.webPort)") {
            NSWorkspace.shared.open(url)
        }
    }

    @objc private func openSettings() {
        if let url = URL(string: "http://127.0.0.1:\(config.webPort)/settings") {
            NSWorkspace.shared.open(url)
        }
    }

    private func isLaunchAtLoginEnabled() -> Bool {
        FileManager.default.fileExists(atPath: launchAgentURL.path)
    }

    private func updateLaunchAtLoginState() {
        launchAtLoginMenuItem?.state = isLaunchAtLoginEnabled() ? .on : .off
    }

    @objc private func toggleLaunchAtLogin() {
        if isLaunchAtLoginEnabled() {
            disableLaunchAtLogin()
        } else {
            enableLaunchAtLogin()
        }
        updateLaunchAtLoginState()
    }

    private func enableLaunchAtLogin() {
        let appPath = Bundle.main.bundleURL.path.hasSuffix(".app")
            ? Bundle.main.bundleURL.path
            : "/Applications/Turing Screen.app"
        let plist: [String: Any] = [
            "Label": launchAgentLabel,
            "ProgramArguments": ["/usr/bin/open", "-a", appPath],
            "RunAtLoad": true,
            "LimitLoadToSessionType": "Aqua",
        ]
        do {
            try FileManager.default.createDirectory(
                at: launchAgentURL.deletingLastPathComponent(),
                withIntermediateDirectories: true
            )
            let data = try PropertyListSerialization.data(
                fromPropertyList: plist,
                format: .xml,
                options: 0
            )
            try data.write(to: launchAgentURL, options: .atomic)
            logWriter.appendLine("Enabled launch at login (\(launchAgentURL.path)).")
        } catch {
            logWriter.appendLine("ERROR: Failed to enable launch at login: \(error.localizedDescription)")
        }
    }

    private func disableLaunchAtLogin() {
        guard isLaunchAtLoginEnabled() else { return }
        do {
            try FileManager.default.removeItem(at: launchAgentURL)
            logWriter.appendLine("Disabled launch at login.")
        } catch {
            logWriter.appendLine("ERROR: Failed to disable launch at login: \(error.localizedDescription)")
        }
    }

    @objc private func openLogFile() {
        logWriter.ensureFileExists()
        NSWorkspace.shared.open(logURL)
    }

    @objc private func clearLogFile() {
        logWriter.clear()
    }

    @objc private func quitApp() {
        NSApp.terminate(nil)
    }
}

let cliArgs = CommandLine.arguments
if cliArgs.count >= 3 && cliArgs[1] == "--selftest-log-cap" {
    let targetPath = cliArgs[2]
    let limit = cliArgs.count >= 4 ? (Int(cliArgs[3]) ?? 500_000) : 500_000
    exit(CappedLogWriter.runSelfTest(path: targetPath, maxBytes: limit))
}

let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let delegate = AppDelegate()
app.delegate = delegate
app.run()
