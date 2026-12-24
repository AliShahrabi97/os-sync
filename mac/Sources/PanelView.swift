// The drop-down panel: one list of what needs you, or the same sections as tabs.

import SwiftUI

struct PanelView: View {
    @EnvironmentObject var engine: Engine
    @State private var showSettings = false
    @State private var opened: Set<String> = []
    @State private var tab = ""

    var body: some View {
        VStack(spacing: 0) {
            header
            Divider()
            if let why = engine.stopped {
                StoppedView(why: why)
            } else if showSettings {
                SettingsView()
            } else {
                notices
                content
            }
            Divider()
            footer
        }
        .frame(width: 400, height: 520)
    }

    // MARK: parts

    private var header: some View {
        HStack(spacing: 8) {
            VStack(alignment: .leading, spacing: 2) {
                Text(appName).font(.headline)
                Text(engine.panel?.headline ?? "Starting…")
                    .font(.caption).foregroundColor(.secondary).lineLimit(2)
            }
            Spacer()
            if engine.panel?.syncing == true {
                ProgressView().controlSize(.small)
            } else {
                Button { engine.send("sync") } label: { Image(systemName: "arrow.clockwise") }
                    .buttonStyle(.borderless).help("Sync now").accessibilityLabel("Sync now")
                    .disabled(engine.stopped != nil)
            }
            Button { showSettings.toggle() } label: { Image(systemName: showSettings ? "xmark" : "gearshape") }
                .buttonStyle(.borderless)
                .help(showSettings ? "Close settings" : "Settings")
                .accessibilityLabel(showSettings ? "Close settings" : "Settings")
        }
        .padding(12)
    }

    @ViewBuilder private var notices: some View {
        ForEach(engine.panel?.errors ?? [], id: \.self) { Notice(text: $0, isError: true) }
        if let text = engine.message { Notice(text: text, isError: engine.messageIsError) }
    }

    @ViewBuilder private var content: some View {
        let sections = engine.panel?.sections ?? []
        if engine.settings?.values.view == "tabs" && !sections.isEmpty {
            tabs(sections)
        } else {
            ScrollView {
                VStack(alignment: .leading, spacing: 12) {
                    if engine.panel?.badge == 0 { AllClear() }
                    ForEach(sections) { s in
                        SectionView(section: s, isOpen: s.quiet ? opened.contains(s.id) : true, toggle: s.quiet ? { flip(s.id) } : nil)
                    }
                }
                .padding(12)
            }
            .frame(maxHeight: .infinity)
        }
    }

    private func flip(_ id: String) {
        if opened.contains(id) {
            opened.remove(id)
        } else {
            opened.insert(id)
        }
    }

    private func tabs(_ sections: [PanelSection]) -> some View {
        let shown = sections.first { $0.id == tab } ?? sections[0]
        return VStack(spacing: 0) {
            ScrollView(.horizontal, showsIndicators: false) {
                HStack(spacing: 6) {
                    ForEach(sections) { s in
                        Button { tab = s.id } label: {
                            Text("\(s.title) \(s.rows.count)")
                                .font(.caption)
                                .padding(.horizontal, 8).padding(.vertical, 4)
                                .background(Capsule().fill(s.id == shown.id ? Color.accentColor.opacity(0.25) : Color.clear))
                        }
                        .buttonStyle(.plain)
                    }
                }
                .padding(.horizontal, 12).padding(.vertical, 8)
            }
            ScrollView {
                SectionView(section: shown, isOpen: true, toggle: nil).padding(12)
            }
            .frame(maxHeight: .infinity)
        }
    }

    private var footer: some View {
        HStack {
            Spacer()
            Button("Quit") { NSApplication.shared.terminate(nil) }.buttonStyle(.borderless)
        }
        .font(.caption)
        .padding(.horizontal, 12).padding(.vertical, 8)
    }
}

struct SectionView: View {
    let section: PanelSection
    let isOpen: Bool
    let toggle: (() -> Void)?

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(alignment: .top) {
                if let toggle = toggle {
                    Button(action: toggle) {
                        HStack(spacing: 4) {
                            Image(systemName: isOpen ? "chevron.down" : "chevron.right").font(.caption2)
                            title
                        }
                        .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                } else {
                    title
                }
                Spacer()
            }
            if isOpen {
                ForEach(section.buttons, id: \.self) { b in
                    ActionButton(button: b, key: section.id + b.cmd, prominent: true)
                }
                ForEach(section.rows) { RowView(row: $0) }
            }
        }
    }

    private var title: some View {
        Text("\(section.title) (\(section.rows.count))")
            .font(.subheadline.weight(.semibold)).foregroundColor(.secondary)
    }
}

struct RowView: View {
    @EnvironmentObject var engine: Engine
    let row: PanelRow

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(row.title).fixedSize(horizontal: false, vertical: true)
            if let detail = row.detail {
                Text(detail).font(.caption).foregroundColor(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            if let fields = row.fields, !fields.isEmpty {
                VStack(alignment: .leading, spacing: 4) {
                    ForEach(fields) { FieldView(field: $0, path: row.path ?? "") }
                }
                .padding(.vertical, 2)
            }
            HStack(alignment: .top, spacing: 12) {
                ForEach(row.buttons, id: \.self) { b in
                    ActionButton(button: b, key: row.id + b.cmd, prominent: false)
                }
                if let path = row.path {
                    Button("Finder") { engine.showInFinder(path) }.buttonStyle(.link)
                }
                if let url = row.url {
                    Button("Notion") { engine.open(url) }.buttonStyle(.link)
                }
            }
            .font(.caption)
        }
        .padding(8)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(RoundedRectangle(cornerRadius: 6).fill(Color.primary.opacity(0.05)))
    }
}

/// One property of a new page. Every change goes to the engine, which checks and keeps it,
/// then sends the panel again with what is really kept.
struct FieldView: View {
    @EnvironmentObject var engine: Engine
    let field: PanelField
    let path: String

    var body: some View {
        HStack(spacing: 8) {
            Text(field.label).foregroundColor(.secondary).frame(width: 130, alignment: .leading)
            control
            Spacer(minLength: 0)
        }
        .font(.caption)
    }

    @ViewBuilder private var control: some View {
        switch field.kind {
        case "choice":
            Picker(field.label, selection: Binding(get: { text }, set: { set($0) })) {
                ForEach(field.options, id: \.self) { Text($0).tag($0) }
            }
            .labelsHidden().pickerStyle(.menu).controlSize(.small).fixedSize()
        case "toggle":
            Toggle(field.label, isOn: Binding(get: { flag }, set: { set($0) }))
                .labelsHidden().toggleStyle(.switch).controlSize(.mini)
        case "number":
            NumberField(field: field, path: path)
                .id(path + field.id + text)   // a new value from the engine starts the box again
        default:
            Text(text)
        }
    }

    private var text: String {
        switch field.value {
        case .text(let t): return t
        case .number(let d): return d == d.rounded() ? String(Int(d)) : String(d)
        case .flag(let b): return b ? "on" : "off"
        case nil: return ""
        }
    }

    private var flag: Bool {
        if case .flag(let b) = field.value { return b }
        return false
    }

    private func set(_ value: Any) {
        engine.send("page_value", ["path": path, "field": field.id, "value": value])
    }
}

/// A whole number, sent on Return or when the box loses focus; empty clears it.
struct NumberField: View {
    @EnvironmentObject var engine: Engine
    let field: PanelField
    let path: String
    @State private var text = ""
    @FocusState private var focused: Bool

    var body: some View {
        HStack(spacing: 4) {
            TextField("none", text: $text)
                .textFieldStyle(.roundedBorder).frame(width: 60).controlSize(.small)
                .focused($focused)
                .onSubmit(send)
            if let unit = field.unit { Text(unit).foregroundColor(.secondary) }
        }
        .onAppear { text = shown }
        .onChange(of: focused) { isFocused in
            if !isFocused && text != shown { send() }
        }
    }

    private var shown: String {
        if case .number(let d) = field.value { return String(Int(d)) }
        return ""
    }

    private func send() {
        let t = text.trimmingCharacters(in: .whitespaces)
        let value: Any = t.isEmpty ? NSNull() : (Int(t).map { $0 as Any } ?? t)
        engine.send("page_value", ["path": path, "field": field.id, "value": value])
        text = shown   // the engine answers with the kept value (or says why not)
    }
}

/// A button from the engine. If it changes something, the first click asks and the second one acts.
struct ActionButton: View {
    @EnvironmentObject var engine: Engine
    let button: EngineButton
    let key: String
    let prominent: Bool
    @State private var asking = false

    var body: some View {
        if engine.busy.contains(key) {
            ProgressView().controlSize(.small)
        } else if asking, let question = button.confirm {
            VStack(alignment: .leading, spacing: 4) {
                Text(question).font(.caption).fixedSize(horizontal: false, vertical: true)
                HStack {
                    Button(button.label) {
                        asking = false
                        engine.press(button, key: key)
                    }
                    Button("Cancel") { asking = false }
                }
                .controlSize(.small)
            }
        } else if prominent {
            Button(button.label, action: click).controlSize(.small)
        } else {
            Button(button.label, action: click).buttonStyle(.link)
        }
    }

    private func click() {
        if button.confirm == nil { engine.press(button, key: key) } else { asking = true }
    }
}

struct Notice: View {
    let text: String
    let isError: Bool

    var body: some View {
        HStack(alignment: .top, spacing: 6) {
            Image(systemName: isError ? "exclamationmark.triangle" : "checkmark.circle")
            Text(text).fixedSize(horizontal: false, vertical: true)
            Spacer()
        }
        .font(.caption)
        .padding(8)
        .background(isError ? Color.orange.opacity(0.18) : Color.green.opacity(0.15))
    }
}

struct AllClear: View {
    var body: some View {
        HStack {
            Image(systemName: "checkmark.circle")
            Text("Nothing needs you.")
            Spacer()
        }
        .foregroundColor(.secondary)
        .padding(.vertical, 8)
    }
}

struct StoppedView: View {
    @EnvironmentObject var engine: Engine
    let why: String

    var body: some View {
        VStack(spacing: 12) {
            Text(why).multilineTextAlignment(.center)
            Button("Start again") { engine.start() }
        }
        .padding(24)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }
}
