// Starts the Python engine (`ossync serve`) and talks to it in JSON lines.
// No rules live here: the engine decides what to show and what a button does.

import AppKit
import Foundation
import UserNotifications

struct EngineButton: Decodable, Hashable {
    let cmd: String
    let label: String
    let confirm: String?
    let args: [String: String]
}

/// A value the engine sends for a field: text, on/off or a number (nil when empty).
enum FieldValue: Decodable, Hashable {
    case text(String)
    case flag(Bool)
    case number(Double)

    init(from decoder: Decoder) throws {
        let c = try decoder.singleValueContainer()
        if let b = try? c.decode(Bool.self) {
            self = .flag(b)
        } else if let d = try? c.decode(Double.self) {
            self = .number(d)
        } else {
            self = .text(try c.decode(String.self))
        }
    }
}

/// Something to set before a button acts, such as a new page's Status.
/// kind: fixed (shown only), choice, toggle or number. A change is sent as `page_value`.
struct PanelField: Decodable, Identifiable, Hashable {
    let id: String
    let label: String
    let kind: String
    let value: FieldValue?
    let options: [String]
    let unit: String?
}

struct PanelRow: Decodable, Identifiable {
    let id: String
    let title: String
    let detail: String?
    let path: String?
    let url: String?
    let buttons: [EngineButton]
    let fields: [PanelField]?
}

struct PanelSection: Decodable, Identifiable {
    let id: String
    let title: String
    let quiet: Bool
    let rows: [PanelRow]
    let buttons: [EngineButton]
}

struct PanelState: Decodable {
    let headline: String
    let syncing: Bool
    let badge: Int
    let errors: [String]
    let root: String?
    let sections: [PanelSection]
}

struct SettingValues: Decodable {
    var apply: Bool
    var watch_desktop: Bool
    var poll_notion: Bool
    var notify: Bool
    var view: String
    var notion_poll_minutes: Double
    var full_sync_minutes: Double
    var debounce_seconds: Double
    var desktop_check_seconds: Double
    var ignore_top_level: [String]
}

struct EngineFiles: Decodable {
    let config: String?
    let journal: String?
    let state: String?
}

struct AlwaysIgnored: Decodable, Hashable {
    let name: String
    let why: String
}

struct EngineSettings: Decodable {
    let values: SettingValues
    let limits: [String: [Double]]
    let labels: [String: String]
    let units: [String: String]
    let always_ignored: [AlwaysIgnored]
    let files: EngineFiles

    /// The engine's name for a setting; the field name only if the engine sent none.
    func label(_ name: String) -> String { labels[name] ?? name }
}

/// The fields every line may have; tells which kind of line it is.
private struct Envelope: Decodable {
    let event: String?
    let id: Int?
    let ok: Bool?
    let message: String?
    let title: String?
    let body: String?
}

final class Engine: ObservableObject {
    @Published var panel: PanelState?
    @Published var settings: EngineSettings?
    @Published var message: String?          // the answer to the last click
    @Published var messageIsError = false
    @Published var stopped: String?          // why the engine is not running
    @Published var busy: Set<String> = []    // buttons waiting for an answer

    private var process: Process?
    private var input: FileHandle?
    private var buffer = Data()
    private var nextID = 1
    private var waiting: [Int: String] = [:]

    init() {
        signal(SIGPIPE, SIG_IGN)   // writing to an engine that just stopped is an error, not a crash
        start()
    }

    // MARK: process

    func start() {
        stopped = nil
        buffer = Data()
        guard let resources = Bundle.main.resourceURL else {
            stopped = "The app is incomplete. Build it again."
            return
        }
        // A build from the project folder names its config file; a downloaded app names none
        // and uses ~/.config/ossync/config.toml, which may not be there yet ("Not set up yet").
        let config = (Bundle.main.object(forInfoDictionaryKey: "OSSyncConfig") as? String) ?? ""
        // A Python inside the app if there is one, else the one from Apple's developer tools.
        let bundled = resources.appendingPathComponent("python/bin/python3")
        let python = FileManager.default.isExecutableFile(atPath: bundled.path)
            ? bundled : URL(fileURLWithPath: "/usr/bin/python3")

        let p = Process()
        p.executableURL = python
        p.arguments = config.isEmpty ? ["-m", "ossync", "serve"] : ["-m", "ossync", "--config", config, "serve"]
        p.currentDirectoryURL = FileManager.default.homeDirectoryForCurrentUser
        var env = ProcessInfo.processInfo.environment
        env["PYTHONPATH"] = resources.appendingPathComponent("engine").path
        env["PYTHONDONTWRITEBYTECODE"] = "1"   // writing into the app would break its signature
        env["PYTHONUTF8"] = "1"
        env["PYTHONNOUSERSITE"] = "1"          // never load packages from the person's own Python
        if config.isEmpty {
            env["OSSYNC_CONFIG"] = FileManager.default.homeDirectoryForCurrentUser
                .appendingPathComponent(".config/ossync/config.toml").path
        }
        p.environment = env

        let toEngine = Pipe()
        let fromEngine = Pipe()
        p.standardInput = toEngine
        p.standardOutput = fromEngine
        p.standardError = Engine.openLog() ?? FileHandle.nullDevice

        fromEngine.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let data = handle.availableData
            if data.isEmpty {
                handle.readabilityHandler = nil
            } else {
                DispatchQueue.main.async { self?.receive(data) }
            }
        }
        p.terminationHandler = { [weak self] ended in
            DispatchQueue.main.async {
                guard let self = self, self.process === ended else { return }
                self.process = nil
                self.input = nil
                self.waiting = [:]
                self.busy = []
                if self.stopped == nil { self.stopped = "The sync engine stopped. Details: Library/Logs/\(appName).log in your home folder." }
            }
        }
        do {
            try p.run()
            process = p
            input = toEngine.fileHandleForWriting
        } catch {
            stopped = "The sync engine could not start: \(error.localizedDescription)"
        }
    }

    /// What the engine reports goes to ~/Library/Logs/<app name>.log, started fresh each time.
    private static func openLog() -> FileHandle? {
        let logs = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Logs")
        let file = logs.appendingPathComponent("\(appName).log")
        guard FileManager.default.createFile(atPath: file.path, contents: nil) else { return nil }
        return try? FileHandle(forWritingTo: file)
    }

    /// Closing its input tells the engine to finish what it is doing and stop.
    func shutDown() {
        try? input?.close()
        input = nil
    }

    // MARK: messages

    private func receive(_ data: Data) {
        buffer.append(data)
        while let end = buffer.firstIndex(of: 0x0A) {
            let line = Data(buffer[buffer.startIndex..<end])
            buffer = Data(buffer[buffer.index(after: end)...])
            handle(line)
        }
    }

    private func handle(_ line: Data) {
        let decoder = JSONDecoder()
        guard let e = try? decoder.decode(Envelope.self, from: line) else { return }
        switch e.event {
        case "view":
            if let v = try? decoder.decode(PanelState.self, from: line) { panel = v }
        case "settings":
            if let s = try? decoder.decode(EngineSettings.self, from: line) { settings = s }
        case "notify":
            notify(e.title ?? "OS Sync", e.body ?? "")
        case "fatal":
            stopped = e.message ?? "The sync engine stopped."
        default:
            if let id = e.id, let key = waiting.removeValue(forKey: id) { busy.remove(key) }
            if let text = e.message {
                message = text
                messageIsError = !(e.ok ?? false)
            }
        }
    }

    func send(_ cmd: String, _ args: [String: Any] = [:], key: String? = nil) {
        guard let input = input else { return }
        let id = nextID
        nextID += 1
        message = nil
        guard var data = try? JSONSerialization.data(withJSONObject: ["id": id, "cmd": cmd, "args": args]) else { return }
        data.append(0x0A)
        do {
            try input.write(contentsOf: data)
            if let key = key {
                waiting[id] = key
                busy.insert(key)
            }
        } catch {
            stopped = "The sync engine is not answering."
        }
    }

    func press(_ button: EngineButton, key: String) {
        send(button.cmd, button.args, key: key)
    }

    // MARK: things only the Mac side can do

    func showInFinder(_ path: String) {
        guard let root = panel?.root else { return }
        let rootURL = URL(fileURLWithPath: root)
        var url = rootURL.appendingPathComponent(path)
        while !FileManager.default.fileExists(atPath: url.path) && url.path.count > rootURL.path.count {
            url.deleteLastPathComponent()
        }
        NSWorkspace.shared.activateFileViewerSelecting([url])
    }

    func open(_ link: String) {
        if let url = URL(string: link), url.scheme == "https" { NSWorkspace.shared.open(url) }
    }

    func openFile(_ path: String) {
        NSWorkspace.shared.open(URL(fileURLWithPath: path))
    }

    private func notify(_ title: String, _ body: String) {
        let center = UNUserNotificationCenter.current()
        center.requestAuthorization(options: [.alert]) { allowed, _ in
            guard allowed else { return }
            let content = UNMutableNotificationContent()
            content.title = title
            content.body = body
            center.add(UNNotificationRequest(identifier: UUID().uuidString, content: content, trigger: nil))
        }
    }
}
