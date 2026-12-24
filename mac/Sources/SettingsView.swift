// Settings, inside the panel. Every change goes to the engine, which checks it and answers
// with the values really in use.

import ServiceManagement
import SwiftUI

struct SettingsView: View {
    @EnvironmentObject var engine: Engine
    @State private var askingApply = false
    @State private var newFolder = ""
    @State private var atLogin = SMAppService.mainApp.status == .enabled
    @State private var loginProblem: String?

    var body: some View {
        ScrollView {
            if let s = engine.settings {
                VStack(alignment: .leading, spacing: 16) {
                    if let text = engine.message, engine.messageIsError { Notice(text: text, isError: true) }
                    sync(s)
                    appearance(s)
                    timings(s)
                    folders(s)
                    files(s)
                }
                .padding(12)
                .frame(maxWidth: .infinity, alignment: .leading)
            } else {
                // The engine sends settings only once the app is set up (or not at all if it stopped).
                Text(engine.stopped ?? "Settings appear once the app is set up. The panel says what is missing.")
                    .foregroundColor(.secondary)
                    .padding(12)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
        }
        .frame(maxHeight: .infinity)
    }

    // MARK: groups

    private func sync(_ s: EngineSettings) -> some View {
        group("Sync") {
            Toggle(s.label("apply"), isOn: Binding(
                get: { s.values.apply },
                set: { on in if on { askingApply = true } else { change("apply", false) } }))
            if askingApply {
                Text("From now on, safe changes are made in your folders and in Notion without asking. "
                     + "Unclear ones still wait for you, and nothing is ever deleted.")
                    .font(.caption).fixedSize(horizontal: false, vertical: true)
                HStack {
                    Button("Turn on") {
                        askingApply = false
                        change("apply", true)
                    }
                    Button("Cancel") { askingApply = false }
                }
                .controlSize(.small)
            }
            toggle(s, "watch_desktop", s.values.watch_desktop)
            toggle(s, "poll_notion", s.values.poll_notion)
        }
    }

    private func appearance(_ s: EngineSettings) -> some View {
        group("App") {
            Picker(s.label("view"), selection: Binding(get: { s.values.view }, set: { change("view", $0) })) {
                Text("One list").tag("list")
                Text("Tabs").tag("tabs")
            }
            .pickerStyle(.segmented)
            toggle(s, "notify", s.values.notify)
            Toggle("Open at login", isOn: Binding(get: { atLogin }, set: setLogin))
            if let problem = loginProblem {
                Text(problem).font(.caption).foregroundColor(.orange)
            }
        }
    }

    private func timings(_ s: EngineSettings) -> some View {
        group("Timings") {
            number(s, "desktop_check_seconds", s.values.desktop_check_seconds)
            number(s, "debounce_seconds", s.values.debounce_seconds)
            number(s, "notion_poll_minutes", s.values.notion_poll_minutes)
            number(s, "full_sync_minutes", s.values.full_sync_minutes)
        }
    }

    private func folders(_ s: EngineSettings) -> some View {
        group(s.label("ignore_top_level")) {
            ForEach(s.always_ignored, id: \.self) { fixed in
                HStack {
                    Text(fixed.name)
                    Spacer()
                    Text(fixed.why).font(.caption).foregroundColor(.secondary)
                }
            }
            ForEach(s.values.ignore_top_level, id: \.self) { name in
                HStack {
                    Text(name)
                    Spacer()
                    Button("Stop ignoring") {
                        change("ignore_top_level", s.values.ignore_top_level.filter { $0 != name })
                    }
                    .buttonStyle(.link).font(.caption)
                }
            }
            HStack {
                TextField("Folder name", text: $newFolder).textFieldStyle(.roundedBorder)
                Button("Ignore") {
                    change("ignore_top_level", s.values.ignore_top_level + [newFolder])
                    newFolder = ""
                }
                .disabled(newFolder.trimmingCharacters(in: .whitespaces).isEmpty)
            }
        }
    }

    private func files(_ s: EngineSettings) -> some View {
        group("Files") {
            HStack(spacing: 12) {
                if let f = s.files.journal { Button("Journal") { engine.openFile(f) } }
                if let f = s.files.config { Button("Config") { engine.openFile(f) } }
                if let f = s.files.state { Button("State folder") { engine.openFile(f) } }
            }
            .buttonStyle(.link)
        }
    }

    // MARK: helpers

    private func group<C: View>(_ title: String, @ViewBuilder _ content: () -> C) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(title).font(.subheadline.weight(.semibold)).foregroundColor(.secondary)
            content()
        }
    }

    private func toggle(_ s: EngineSettings, _ name: String, _ value: Bool) -> some View {
        Toggle(s.label(name), isOn: Binding(get: { value }, set: { change(name, $0) }))
    }

    private func number(_ s: EngineSettings, _ name: String, _ value: Double) -> some View {
        NumberRow(label: s.label(name), unit: s.units[name] ?? "", value: value,
                  limits: s.limits[name]) { change(name, $0) }
    }

    private func change(_ name: String, _ value: Any) {
        engine.send("settings", [name: value])
    }

    private func setLogin(_ on: Bool) {
        loginProblem = nil
        do {
            if on { try SMAppService.mainApp.register() } else { try SMAppService.mainApp.unregister() }
        } catch {
            loginProblem = "macOS refused: \(error.localizedDescription)"
        }
        let status = SMAppService.mainApp.status
        atLogin = status == .enabled
        if on && status == .requiresApproval {
            loginProblem = "Allow it in System Settings > General > Login Items."
        }
    }
}

/// A number you type and confirm with Return. The engine refuses values outside the limits.
struct NumberRow: View {
    let label: String
    let unit: String
    let value: Double
    let limits: [Double]?
    let save: (Double) -> Void
    @State private var text = ""

    var body: some View {
        HStack {
            Text(label)
            Spacer()
            TextField("", text: $text)
                .textFieldStyle(.roundedBorder)
                .multilineTextAlignment(.trailing)
                .frame(width: 60)
                .onSubmit(submit)
                .accessibilityLabel(label)
            Text(unit).foregroundColor(.secondary).frame(width: 28, alignment: .leading)
        }
        .help(limits.map { "From \(show($0[0])) to \(show($0[1])) \(unit). Press Return to save." } ?? "")
        .onAppear { text = show(value) }
        .onChange(of: value) { new in text = show(new) }
    }

    private func submit() {
        if let number = Double(text.replacingOccurrences(of: ",", with: ".")), number.isFinite {
            save(number)
        }
        text = show(value)   // the engine's answer replaces it if the number is accepted
    }

    private func show(_ number: Double) -> String { String(format: "%g", number) }
}
