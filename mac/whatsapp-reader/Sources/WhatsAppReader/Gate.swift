// The schema gate. Everything here was learned from public readers, not from WhatsApp, so each run proves it again
// before it counts anything, and stops when it no longer holds.

let appleEpoch = 978_307_200.0  // 2001-01-01 UTC, in Unix seconds
let earliest = 8.0 * 365 * 86_400  // about 2009, in Apple seconds: before WhatsApp existed
let sample = 500  // newest rows per chat checked even when they are older than the window
let badRows = 0.01
let unresolvedMembers = 0.5  // "incoming group rows mostly resolve to a member"

/// The kinds Dom understands. Any other type is skipped and counted, never guessed.
let types: [Int64: String] = [
    0: "text", 1: "image", 2: "video", 3: "voice", 4: "contact", 5: "location", 7: "link", 8: "document",
    15: "sticker", 46: "poll",
]
let notMessages: Set<Int64> = [6, 10, 14, 28, 59]  // group event, system, deleted, disappearing notice, video call

enum Affinity {
    case integer, text, number, blob

    var words: [String] {
        switch self {
        case .integer: ["INT"]
        case .text: ["CHAR", "CLOB", "TEXT"]
        case .number: ["INT", "REAL", "FLOA", "DOUB", "TIMESTAMP", "NUMERIC", "DECIMAL"]
        case .blob: ["BLOB"]
        }
    }
}

let required: [(table: String, columns: [(String, Affinity)])] = [
    ("ZWACHATSESSION", [("Z_PK", .integer), ("ZCONTACTJID", .text), ("ZPARTNERNAME", .text),
                        ("ZSESSIONTYPE", .integer), ("ZLASTMESSAGEDATE", .number)]),
    ("ZWAMESSAGE", [("Z_PK", .integer), ("ZCHATSESSION", .integer), ("ZISFROMME", .integer),
                    ("ZMESSAGEDATE", .number), ("ZTEXT", .text), ("ZMESSAGETYPE", .integer), ("ZSTANZAID", .text),
                    ("ZFROMJID", .text), ("ZGROUPMEMBER", .integer), ("ZMEDIAITEM", .integer)]),
    ("ZWAMEDIAITEM", [("Z_PK", .integer), ("ZTITLE", .text), ("ZMOVIEDURATION", .number), ("ZMETADATA", .blob)]),
    ("ZWAGROUPMEMBER", [("Z_PK", .integer), ("ZCHATSESSION", .integer), ("ZMEMBERJID", .text)]),
    ("ZWAPROFILEPUSHNAME", [("ZJID", .text), ("ZPUSHNAME", .text)]),
    ("Z_METADATA", [("Z_VERSION", .integer), ("Z_UUID", .text)]),
]
let requiredTables = required.map(\.table)

struct SchemaChanged: Error {
    let problems: [String]
}

func tableNames(_ database: Database) throws -> Set<String> {
    Set(try database.rows("SELECT name FROM sqlite_master WHERE type = 'table'").compactMap { $0[0].string })
}

/// Column names and their declared types, upper-cased.
func columns(_ database: Database, _ table: String) throws -> [(name: String, type: String)] {
    try database.rows("SELECT name, type FROM pragma_table_info(?)", [.text(table)]).compactMap { row in
        row[0].string.map { ($0, (row[1].string ?? "").uppercased()) }
    }
}

/// Missing or retyped tables and columns, by name.
func structureProblems(_ database: Database) throws -> [String] {
    let tables = try tableNames(database)
    var problems = [String]()
    for (table, wanted) in required {
        guard tables.contains(table) else {
            problems.append("\(table): missing")
            continue
        }
        let found = Dictionary(try columns(database, table).map { ($0.name, $0.type) }) { first, _ in first }
        for (column, affinity) in wanted {
            guard let declared = found[column] else {
                problems.append("\(table).\(column): missing")
                continue
            }
            if !affinity.words.contains(where: declared.contains) {
                problems.append("\(table).\(column): type changed")
            }
        }
    }
    return problems
}

func checkStructure(_ database: Database) throws {
    let problems = try structureProblems(database)
    if !problems.isEmpty { throw SchemaChanged(problems: problems) }
}

func schemaVersion(_ database: Database) throws -> Int64 {
    guard case .integer(let version) = try database.rows("SELECT Z_VERSION FROM Z_METADATA LIMIT 1").first?[0],
          version >= 0 else { throw SchemaChanged(problems: ["Z_METADATA: no version"]) }
    return version
}

/// `direct` or `group` when the session type and the address agree; anything else is not a chat Dom reads.
func chatKind(_ sessionType: Value, _ jid: String) -> String? {
    switch sessionType.number {
    case 0 where jid.hasSuffix("@s.whatsapp.net") || jid.hasSuffix("@lid"): "direct"
    case 1 where jid.hasSuffix("@g.us"): "group"
    default: nil
    }
}

private let typeList = types.keys.sorted().map(String.init).joined(separator: ",")

/// Check that columns still mean what we think, on the chats the owner allowed. Only flags and counts are read.
func meaningProblems(_ database: Database, _ chats: [(session: Int64, kind: String)], windowStart: Double,
                     now: Double) throws -> [String] {
    var rows = 0.0, badFlag = 0.0, badDate = 0.0, badText = 0.0, incoming = 0.0, unresolved = 0.0
    let latest = now - appleEpoch + 86_400
    let query = """
        SELECT COUNT(*),
          TOTAL(typeof(m.ZISFROMME) NOT IN ('integer', 'real') OR m.ZISFROMME NOT IN (0, 1)
                OR typeof(m.ZMESSAGETYPE) != 'integer'),
          TOTAL(typeof(m.ZMESSAGEDATE) NOT IN ('integer', 'real') OR m.ZMESSAGEDATE < ?1 OR m.ZMESSAGEDATE > ?2),
          TOTAL(m.ZMESSAGETYPE = 0 AND typeof(m.ZTEXT) != 'text'),
          TOTAL(?3 AND m.ZISFROMME = 0 AND m.ZMESSAGETYPE IN (\(typeList))),
          TOTAL(?3 AND m.ZISFROMME = 0 AND m.ZMESSAGETYPE IN (\(typeList))
                AND (typeof(g.ZMEMBERJID) != 'text' OR g.ZMEMBERJID = ''))
        FROM ZWAMESSAGE m
        LEFT JOIN ZWAGROUPMEMBER g ON g.Z_PK = m.ZGROUPMEMBER AND g.ZCHATSESSION = m.ZCHATSESSION
        WHERE m.ZCHATSESSION = ?4 AND (m.ZMESSAGEDATE >= ?5 OR m.Z_PK IN
          (SELECT Z_PK FROM ZWAMESSAGE WHERE ZCHATSESSION = ?4 ORDER BY Z_PK DESC LIMIT ?6))
        """
    for (session, kind) in chats {
        let found = try database.rows(query, [
            .real(earliest), .real(latest), .integer(kind == "group" ? 1 : 0), .integer(session),
            .real(windowStart - appleEpoch), .integer(Int64(sample)),
        ])[0].map { $0.number ?? 0 }
        rows += found[0]
        badFlag += found[1]
        badDate += found[2]
        badText += found[3]
        incoming += found[4]
        unresolved += found[5]
    }
    var problems = [
        ("ZWAMESSAGE.ZISFROMME or ZMESSAGETYPE: unexpected values", badFlag),
        ("ZWAMESSAGE.ZMESSAGEDATE: not a date we understand", badDate),
        ("ZWAMESSAGE.ZTEXT: text messages without text", badText),
    ].filter { $0.1 > rows * badRows }.map(\.0)
    if unresolved > incoming * unresolvedMembers {
        problems.append("ZWAMESSAGE.ZGROUPMEMBER: group senders no longer resolve")
    }
    return problems
}
