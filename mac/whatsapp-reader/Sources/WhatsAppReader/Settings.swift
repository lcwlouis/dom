import CryptoKit
import Foundation

// The reader's own files: the config, the allowlist and the key that hides chat addresses. `dom-wa` writes them, and
// so can other software running as the owner, so they are read without following links, size-capped and checked
// strictly. Anything unreadable or unexpected means "off" or "no chats", never a guess.

let maxFile = 256 * 1024
let defaultWindowDays = 14
let maxWindowDays = 90
let maxChats = 100
let maxLabel = 40

struct Config: Equatable {
    var enabled = false
    var windowDays = defaultWindowDays
}

struct AllowedChat: Equatable {
    let id: String  // the chat key: a keyed hash of the chat's WhatsApp address
    let label: String  // the owner's own name for it
    let kind: String  // direct or group
    let level: String  // full or activity
}

/// The two settings in config.toml, one per line. Anything else in the file turns the reader off.
func loadConfig(_ folder: Folder) throws -> Config {
    guard let data = try folder.read(Folder.config, limit: maxFile) else { return Config() }
    let refused = SettingsError("config.toml takes enabled (true or false) and window_days (1 to \(maxWindowDays))")
    guard let text = String(bytes: data, encoding: .utf8) else { throw refused }
    var config = Config()
    var seen = Set<String>()
    for raw in text.split(separator: "\n", omittingEmptySubsequences: false) {
        let line = raw.prefix { $0 != "#" }.trimmingCharacters(in: .whitespaces)
        if line.isEmpty { continue }
        let parts = line.split(separator: "=", maxSplits: 1).map { $0.trimmingCharacters(in: .whitespaces) }
        guard parts.count == 2, seen.insert(parts[0]).inserted else { throw refused }
        switch (parts[0], parts[1]) {
        case ("enabled", "true"): config.enabled = true
        case ("enabled", "false"): config.enabled = false
        case ("window_days", let days):
            guard (1...2).contains(days.count), days.utf8.allSatisfy({ (48...57).contains($0) }), let number = Int(days),
                  (1...maxWindowDays).contains(number) else { throw refused }
            config.windowDays = number
        default: throw refused
        }
    }
    return config
}

/// A whole number from JSON, never a boolean.
func integer(_ value: Any?) -> Int? {
    guard let number = value as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID() else { return nil }
    let double = number.doubleValue
    guard double.rounded() == double, abs(double) < 9e15 else { return nil }
    return Int(double)
}

func isHex(_ value: String, count: Int) -> Bool {
    value.utf8.count == count && value.utf8.allSatisfy { (48...57).contains($0) || (97...102).contains($0) }
}

func validLabel(_ label: String) -> Bool { !label.isEmpty && printable(label, maxLabel) == label }

func loadAllowlist(_ folder: Folder) throws -> [AllowedChat] {
    guard let data = try folder.read(Folder.allowlist, limit: maxFile) else { return [] }
    let damaged = SettingsError("allowlist.json is damaged")
    guard let table = try? JSONSerialization.jsonObject(with: Data(data)) as? [String: Any],
          Set(table.keys) == ["v", "chats"], integer(table["v"]) == 1,
          let entries = table["chats"] as? [Any], entries.count <= maxChats else { throw damaged }
    var chats = [AllowedChat]()
    for entry in entries {
        guard let fields = entry as? [String: Any], Set(fields.keys) == ["id", "label", "kind", "level"],
              let id = fields["id"] as? String, let label = fields["label"] as? String,
              let kind = fields["kind"] as? String, let level = fields["level"] as? String,
              isHex(id, count: 24), validLabel(label), ["direct", "group"].contains(kind),
              ["full", "activity"].contains(level) else { throw damaged }
        chats.append(AllowedChat(id: id, label: label, kind: kind, level: level))
    }
    let labels = Set(chats.map { $0.label.folding(options: [.caseInsensitive], locale: nil) })
    guard Set(chats.map(\.id)).count == chats.count, labels.count == chats.count else { throw damaged }
    return chats
}

/// The Mac-only secret behind chat ids. `dom-wa setup` makes it; the reader never writes it.
func loadKey(_ folder: Folder) throws -> SymmetricKey {
    guard let data = try folder.read(Folder.key, limit: 256) else {
        throw SettingsError("the key file is missing: run `dom-wa setup`")
    }
    guard let text = String(bytes: data, encoding: .ascii)?.trimmingCharacters(in: .whitespacesAndNewlines),
          isHex(text, count: 64) else { throw SettingsError("the key file is damaged") }
    let bytes = stride(from: 0, to: 64, by: 2).map { offset -> UInt8 in
        let start = text.utf8.index(text.utf8.startIndex, offsetBy: offset)
        return UInt8(Substring(text.utf8[start..<text.utf8.index(start, offsetBy: 2)]), radix: 16)!
    }
    return SymmetricKey(data: bytes)
}

func hex<S: Sequence>(_ bytes: S) -> String where S.Element == UInt8 {
    bytes.map { String(format: "%02x", $0) }.joined()
}

/// A chat's id: a keyed hash of its address, so the address itself never leaves the reader.
func chatID(_ key: SymmetricKey, _ jid: String) -> String {
    let message = Array("chat".utf8) + [0] + Array(jid.utf8)
    return String(hex(HMAC<SHA256>.authenticationCode(for: message, using: key)).prefix(24))
}

/// One line without control, format or unassigned characters, which could redraw a terminal or hide text.
func printable(_ value: String, _ limit: Int) -> String {
    var kept = String.UnicodeScalarView()
    var count = 0
    var space = false
    for scalar in value.unicodeScalars {
        if scalar.properties.isWhitespace {
            space = count > 0
            continue
        }
        switch scalar.properties.generalCategory {
        case .control, .format, .unassigned, .surrogate, .privateUse: continue
        default: break
        }
        if count >= limit { break }
        if space {
            kept.append(" ")
            count += 1
            space = false
            if count >= limit { break }
        }
        kept.append(scalar)
        count += 1
    }
    return String(kept)
}
