import Darwin

/// The reader's fixed locations. They are compiled in: no argument or environment variable can point it elsewhere.
public struct Paths: Sendable {
    public static let container = "Library/Group Containers/group.net.whatsapp.WhatsApp.shared"
    public static let databaseName = "ChatStorage.sqlite"
    public static let supportFolder = "Library/Application Support/DomWhatsApp"

    public let database: String
    public let support: String

    public init(database: String, support: String) {
        self.database = database
        self.support = support
    }

    /// From the password database, which `HOME` cannot override.
    public static func forUser() -> Paths? {
        guard let entry = getpwuid(getuid()), let directory = entry.pointee.pw_dir else { return nil }
        let home = String(cString: directory)
        guard home.hasPrefix("/") else { return nil }
        return Paths(database: "\(home)/\(container)/\(databaseName)", support: "\(home)/\(supportFolder)")
    }

    var log: String { database + "-wal" }
    var config: String { support + "/config.toml" }
    var allowlist: String { support + "/allowlist.json" }
    var key: String { support + "/key" }
    var request: String { support + "/request.json" }
    var answer: String { support + "/answer.json" }
    var lock: String { support + "/reader.lock" }
}
