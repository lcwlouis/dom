import CryptoKit
import Foundation
import Darwin
import SQLite3

// What each command answers. Answers carry chat names (for `chats`), table and column names, codes, counts and
// times: never message text, captions, senders or addresses. No message text is read out of SQLite at all.

let maxName = 60
let captioned: Set<String> = ["image", "video", "voice", "document", "poll"]
let withText: Set<String> = ["text", "link"]

func iso(_ value: Value) -> String {
    guard let seconds = value.number, seconds.isFinite, abs(seconds) < 2e11 else { return "" }
    var time = time_t(floor(seconds + appleEpoch))
    var parts = tm()
    guard gmtime_r(&time, &parts) != nil, (1...9999).contains(parts.tm_year + 1900) else { return "" }
    var buffer = [CChar](repeating: 0, count: 32)
    let count = strftime(&buffer, buffer.count, "%Y-%m-%dT%H:%M:%SZ", &parts)
    return String(decoding: buffer.prefix(count).map { UInt8(bitPattern: $0) }, as: UTF8.self)
}

struct Session {
    let pk: Int64
    let kind: String?  // nil for anything that is not a direct chat or a group
    let name: String
    let last: Value
}

/// Every session with an address, by chat id.
func sessions(_ database: Database, _ key: SymmetricKey) throws -> [String: [Session]] {
    var found = [String: [Session]]()
    try database.each("SELECT Z_PK, ZCONTACTJID, ZSESSIONTYPE, ZPARTNERNAME, ZLASTMESSAGEDATE FROM ZWACHATSESSION") {
        guard case .integer(let pk) = $0[0], let jid = $0[1].string else { return }
        // A refused session is still indexed, so an allowed chat whose kind changed is noticed.
        found[chatID(key, jid), default: []].append(
            Session(pk: pk, kind: chatKind($0[2], jid), name: printable($0[3].string ?? "", maxName), last: $0[4]))
    }
    return found
}

/// Aggregate only the groups eligible for listing. Bound the number of SQLite parameters per read.
private func memberCounts(_ database: Database, _ groups: [Int64]) throws -> [Int64: Int] {
    var counts = [Int64: Int]()
    let batch = 500
    for start in stride(from: 0, to: groups.count, by: batch) {
        let ids = groups[start..<min(start + batch, groups.count)]
        let slots = Array(repeating: "?", count: ids.count).joined(separator: ",")
        let query = """
            SELECT ZCHATSESSION, COUNT(DISTINCT ZMEMBERJID) FROM ZWAGROUPMEMBER
            WHERE ZCHATSESSION IN (\(slots)) AND typeof(ZMEMBERJID) = 'text'
            GROUP BY ZCHATSESSION
            """
        try database.each(query, ids.map(Value.integer)) { row in
            if case .integer(let session) = row[0], case .integer(let count) = row[1] {
                counts[session] = Int(count)
            }
        }
    }
    return counts
}

/// The chats that can be allowed: name, kind, members and last activity. No messages are read.
func listing(_ database: Database, _ key: SymmetricKey) throws -> [[String: Any]] {
    var chats = [[String: Any]]()
    let all = try sessions(database, key)
    let counts = try memberCounts(database, all.values.compactMap { matches in
        matches.count == 1 && matches.first?.kind == "group" ? matches.first?.pk : nil
    })
    for (id, matches) in all {
        guard matches.count == 1, let session = matches.first, let kind = session.kind else { continue }
        var chat: [String: Any] = ["id": id, "name": session.name, "kind": kind, "last": iso(session.last)]
        chat["members"] = kind == "group" ? (counts[session.pk] ?? 0) : NSNull()
        chats.append(chat)
    }
    return chats.sorted {
        let left = ($0["last"] as! String, $0["id"] as! String), right = ($1["last"] as! String, $1["id"] as! String)
        return left > right
    }
}

/// Each allowed chat's single session. A chat that matches none, or several, is missing: never guessed between.
func match(_ database: Database, _ key: SymmetricKey, _ allowed: [AllowedChat]) throws
    -> (found: [(chat: AllowedChat, session: Session)], missing: [AllowedChat]) {
    let index = try sessions(database, key)
    var found = [(chat: AllowedChat, session: Session)](), missing = [AllowedChat]()
    for chat in allowed {
        guard let matches = index[chat.id], matches.count == 1 else {
            missing.append(chat)
            continue
        }
        guard matches[0].kind == chat.kind else {
            throw SchemaChanged(problems: ["ZWACHATSESSION.ZSESSIONTYPE: an allowed chat's type no longer matches its address"])
        }
        found.append((chat, matches[0]))
    }
    return (found, missing)
}

/// What a sync of one chat would carry, as counts.
struct Tally {
    var messages = 0
    var byKind = [String: Int]()
    var withText = 0
    var oldest: Double?
    var newest: Double?
    var skippedTypes = 0
    var unreadable = 0
}

func tally(_ database: Database, _ chat: AllowedChat, _ session: Session, windowStart: Double) throws -> Tally {
    var result = Tally()
    let query = """
        SELECT m.ZMESSAGETYPE, m.ZISFROMME, m.ZMESSAGEDATE,
          typeof(m.ZSTANZAID) IN ('text', 'null') AND typeof(g.ZMEMBERJID) IN ('text', 'null'),
          typeof(m.ZTEXT) = 'text' AND length(m.ZTEXT) > 0,
          typeof(i.ZTITLE) = 'text' AND length(i.ZTITLE) > 0 AND substr(i.ZTITLE, 1, 1) != '/'
            AND substr(i.ZTITLE, 1, 6) != 'Media/' AND substr(i.ZTITLE, 1, 5) != 'file:'
        FROM ZWAMESSAGE m
        LEFT JOIN ZWAGROUPMEMBER g ON g.Z_PK = m.ZGROUPMEMBER AND g.ZCHATSESSION = m.ZCHATSESSION
        LEFT JOIN ZWAMEDIAITEM i ON i.Z_PK = m.ZMEDIAITEM
        WHERE m.ZCHATSESSION = ? AND m.ZMESSAGEDATE >= ?
        """
    try database.each(query, [.integer(session.pk), .real(windowStart - appleEpoch)]) { row in
        guard case .integer(let code) = row[0], let kind = types[code] else {
            if case .integer(let code) = row[0], notMessages.contains(code) { return }
            result.skippedTypes += 1
            return
        }
        guard let fromMe = row[1].number, fromMe == 0 || fromMe == 1, let date = row[2].number, !iso(row[2]).isEmpty
        else { return }
        guard row[3] == .integer(1) else {  // an id that is not text: skipped and counted, never fails the chat
            result.unreadable += 1
            return
        }
        result.messages += 1
        result.byKind[kind, default: 0] += 1
        let text = withText.contains(kind) && row[4] == .integer(1)
        let caption = captioned.contains(kind) && row[5] == .integer(1)
        if chat.level == "full" && (text || caption) { result.withText += 1 }
        result.oldest = min(result.oldest ?? date, date)
        result.newest = max(result.newest ?? date, date)
    }
    return result
}

func dryRun(_ database: Database, _ key: SymmetricKey, _ allowed: [AllowedChat], _ config: Config, now: Double) throws
    -> [String: Any] {
    try checkStructure(database)
    let version = try schemaVersion(database)
    let (found, missing) = try match(database, key, allowed)
    let windowStart = now - Double(config.windowDays) * 86_400
    let problems = try meaningProblems(database, found.map { ($0.session.pk, $0.chat.kind) }, windowStart: windowStart,
                                       now: now)
    if !problems.isEmpty { throw SchemaChanged(problems: problems) }
    var chats = [[String: Any]](), skipped = 0, unreadable = 0
    for (chat, session) in found {
        let counted = try tally(database, chat, session, windowStart: windowStart)
        skipped += counted.skippedTypes
        unreadable += counted.unreadable
        chats.append([
            "label": chat.label, "kind": chat.kind, "level": chat.level, "found": true, "messages": counted.messages,
            "by_kind": counted.byKind, "with_text": counted.withText,
            "oldest": iso(counted.oldest.map(Value.real) ?? .null), "newest": iso(counted.newest.map(Value.real) ?? .null),
        ])
    }
    chats += missing.map { ["label": $0.label, "kind": $0.kind, "level": $0.level, "found": false] }
    return ["chats": chats, "window_days": config.windowDays, "skipped_types": skipped, "unreadable": unreadable,
            "schema_version": Int(version)]
}

func safeName(_ name: String) -> Bool {
    (1...64).contains(name.utf8.count) && name.utf8.allSatisfy { $0 == 95 || (48...57).contains($0) || (65...90).contains($0) || (97...122).contains($0) }
}

/// Counts by type code. A code that is not a whole number goes in "other", and those add up.
func counts(_ database: Database, _ table: String, _ column: String, session: Int64? = nil) throws -> [String: Int] {
    var found = [String: Int]()
    let filter = session == nil ? "" : " WHERE ZCHATSESSION = ?"
    let query = "SELECT CASE WHEN typeof(\(column)) = 'integer' THEN \(column) END AS code, COUNT(*) FROM \(table)\(filter) GROUP BY code"
    try database.each(query, session.map { [.integer($0)] } ?? []) { row in
        let name = if case .integer(let code) = row[0] { String(code) } else { "other" }
        if case .integer(let count) = row[1] { found[name, default: 0] += Int(count) }
    }
    return found
}

/// Table and column names, type-code counts and snapshot timings. Never content or names of people or chats.
func doctor(_ snapshot: Snapshot, _ key: SymmetricKey, _ allowed: [AllowedChat], _ config: Config, now: Double) throws
    -> [String: Any] {
    let database = snapshot.database
    var tables = [String: [String]]()
    for table in try tableNames(database) where safeName(table) && table.hasPrefix("Z") {
        tables[table] = try columns(database, table).map(\.name).filter(safeName).sorted()
    }
    var report: [String: Any] = [
        "snapshot": [
            "seconds": (snapshot.seconds * 1000).rounded() / 1000, "attempts": snapshot.attempts,
            "database_bytes": snapshot.databaseBytes, "log_bytes": snapshot.logBytes, "log_frames": snapshot.logFrames,
        ] as [String: Any],
        "sqlite": String(cString: sqlite3_libversion()), "reader": Reader.version, "tables": tables,
        "problems": try structureProblems(database),
    ]
    if !(report["problems"] as! [String]).isEmpty { return report }
    report["schema_version"] = Int(try schemaVersion(database))
    report["message_types"] = try counts(database, "ZWAMESSAGE", "ZMESSAGETYPE")
    report["session_types"] = try counts(database, "ZWACHATSESSION", "ZSESSIONTYPE")
    let index = try sessions(database, key)
    let windowStart = now - Double(config.windowDays) * 86_400
    report["allowed"] = try allowed.map { chat -> [String: Any] in
        guard let matches = index[chat.id], matches.count == 1 else { return ["label": chat.label, "found": false] }
        return [
            "label": chat.label, "found": true,
            "message_types": try counts(database, "ZWAMESSAGE", "ZMESSAGETYPE", session: matches[0].pk),
            "problems": try meaningProblems(database, [(matches[0].pk, chat.kind)], windowStart: windowStart, now: now),
        ]
    }
    return report
}
