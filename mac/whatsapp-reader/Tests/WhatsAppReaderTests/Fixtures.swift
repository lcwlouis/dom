import CryptoKit
import Darwin
import Foundation
import SQLite3
@testable import WhatsAppReader

// A synthetic WhatsApp Mac database: made-up people, addresses without digits, written fresh for these tests.

let direct = "@s.whatsapp.net", group = "@g.us", lid = "@lid"
let schema = """
    CREATE TABLE ZWACHATSESSION (Z_PK INTEGER PRIMARY KEY, ZCONTACTJID VARCHAR, ZPARTNERNAME VARCHAR,
        ZSESSIONTYPE INTEGER, ZLASTMESSAGEDATE TIMESTAMP);
    CREATE TABLE ZWAMESSAGE (Z_PK INTEGER PRIMARY KEY, ZCHATSESSION INTEGER, ZISFROMME INTEGER,
        ZMESSAGEDATE TIMESTAMP, ZTEXT VARCHAR, ZMESSAGETYPE INTEGER, ZSTANZAID VARCHAR, ZFROMJID VARCHAR,
        ZGROUPMEMBER INTEGER, ZMEDIAITEM INTEGER);
    CREATE TABLE ZWAMEDIAITEM (Z_PK INTEGER PRIMARY KEY, ZTITLE VARCHAR, ZMOVIEDURATION INTEGER, ZMETADATA BLOB,
        ZMEDIALOCALPATH VARCHAR, ZMEDIAURL VARCHAR, ZLATITUDE FLOAT);
    CREATE TABLE ZWAGROUPMEMBER (Z_PK INTEGER PRIMARY KEY, ZCHATSESSION INTEGER, ZMEMBERJID VARCHAR,
        ZCONTACTNAME VARCHAR);
    CREATE TABLE ZWAPROFILEPUSHNAME (Z_PK INTEGER PRIMARY KEY, ZJID VARCHAR, ZPUSHNAME VARCHAR);
    CREATE TABLE Z_METADATA (Z_VERSION INTEGER PRIMARY KEY, Z_UUID VARCHAR(255), Z_PLIST BLOB);
    INSERT INTO Z_METADATA (Z_VERSION, Z_UUID) VALUES (1, 'store-one');
    """

func apple(_ ago: Double = 0) -> Double { Date().timeIntervalSince1970 - appleEpoch - ago }

private let transient = unsafeBitCast(-1, to: sqlite3_destructor_type.self)

/// A connection to a database file in WAL mode that never checkpoints by itself, held open as the app holds it.
final class Connection: @unchecked Sendable {
    let handle: OpaquePointer

    init(_ path: String, wal: Bool = true) {
        var handle: OpaquePointer?
        precondition(sqlite3_open(path, &handle) == SQLITE_OK)
        self.handle = handle!
        if wal { exec("PRAGMA journal_mode=WAL; PRAGMA wal_autocheckpoint=0;") }
    }

    func exec(_ sql: String) {
        var message: UnsafeMutablePointer<CChar>?
        let code = sqlite3_exec(handle, sql, nil, nil, &message)
        precondition(code == SQLITE_OK, "\(message.map { String(cString: $0) } ?? "sqlite \(code)"): \(sql)")
    }

    @discardableResult
    func run(_ sql: String, _ values: [Any?] = []) -> Int64 {
        var statement: OpaquePointer?
        precondition(sqlite3_prepare_v2(handle, sql, -1, &statement, nil) == SQLITE_OK, String(cString: sqlite3_errmsg(handle)))
        defer { sqlite3_finalize(statement) }
        for (offset, value) in values.enumerated() {
            let index = Int32(offset + 1)
            switch value {
            case let number as Int: sqlite3_bind_int64(statement, index, Int64(number))
            case let number as Double: sqlite3_bind_double(statement, index, number)
            case let text as String: sqlite3_bind_text(statement, index, text, -1, transient)
            case let data as [UInt8]: sqlite3_bind_blob(statement, index, data, Int32(data.count), transient)
            default: sqlite3_bind_null(statement, index)
            }
        }
        precondition(sqlite3_step(statement) == SQLITE_DONE, String(cString: sqlite3_errmsg(handle)))
        return sqlite3_last_insert_rowid(handle)
    }

    private var open = true

    func close() {
        if open { sqlite3_close_v2(handle) }
        open = false
    }
}

/// The fake WhatsApp app and the reader's folder around it, in a fresh temporary folder.
final class World {
    let root: String
    let paths: Paths
    let app: Connection
    var stanza = 0

    init(enabled: Bool = true, createSchema: Bool = true) {
        var template = Array("\(NSTemporaryDirectory())wa-test-XXXXXX".utf8CString)
        root = template.withUnsafeMutableBufferPointer { String(cString: mkdtemp($0.baseAddress!)!) }
        let container = "\(root)/container"
        mkdir(container, 0o700)
        mkdir("\(root)/support", 0o700)
        paths = Paths(database: "\(container)/ChatStorage.sqlite", support: "\(root)/support")
        app = Connection(paths.database)
        if createSchema { app.exec(schema) }
        write(file(Folder.config), "enabled = \(enabled)\n")
        write(file(Folder.key), String(repeating: "ab", count: 32))
    }

    deinit {
        app.close()
        try? FileManager.default.removeItem(atPath: root)
    }

    var key: SymmetricKey { try! loadKey(Folder(paths.support)!) }

    func file(_ name: String) -> String { "\(paths.support)/\(name)" }

    /// Replace a file, or a link in its place, with a 0600 file.
    func write(_ path: String, _ text: String) {
        unlink(path)
        precondition(FileManager.default.createFile(atPath: path, contents: Data(text.utf8), attributes: [.posixPermissions: 0o600]))
    }

    @discardableResult
    func chat(_ jid: String, _ type: Int, _ name: String) -> Int64 {
        app.run("INSERT INTO ZWACHATSESSION (ZCONTACTJID, ZPARTNERNAME, ZSESSIONTYPE, ZLASTMESSAGEDATE) VALUES (?, ?, ?, ?)",
                [jid, name, type, apple()])
    }

    @discardableResult
    func member(_ chat: Int64, _ jid: Any?, saved: String? = nil) -> Int64 {
        app.run("INSERT INTO ZWAGROUPMEMBER (ZCHATSESSION, ZMEMBERJID, ZCONTACTNAME) VALUES (?, ?, ?)",
                [Int(chat), jid, saved])
    }

    @discardableResult
    func media(_ title: String?) -> Int64 {
        app.run("INSERT INTO ZWAMEDIAITEM (ZTITLE, ZMEDIALOCALPATH, ZMEDIAURL) VALUES (?, 'Media/canary-path', 'https://media.example.com/canary')",
                [title])
    }

    @discardableResult
    func message(_ chat: Int64, _ text: Any? = "hello", kind: Any? = 0, fromMe: Any? = 0, ago: Any? = 60.0,
                 stanza: Any? = nil, member: Int64? = nil, media: Int64? = nil) -> Int64 {
        self.stanza += 1
        let date: Any? = (ago as? Double).map { apple($0) } ?? ago
        return app.run("INSERT INTO ZWAMESSAGE (ZCHATSESSION, ZISFROMME, ZMESSAGEDATE, ZTEXT, ZMESSAGETYPE, ZSTANZAID, ZGROUPMEMBER, ZMEDIAITEM) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       [Int(chat), fromMe, date, text, kind, stanza ?? "stanza-\(self.stanza)", member.map { Int($0) }, media.map { Int($0) }])
    }

    /// Allow `(jid, label, kind[, level])` chats.
    func allow(_ chats: [(String, String, String, String)]) {
        let entries = chats.map { #"{"id": "\#(chatID(key, $0.0))", "label": "\#($0.1)", "kind": "\#($0.2)", "level": "\#($0.3)"}"# }
        write(file(Folder.allowlist), #"{"v": 1, "chats": [\#(entries.joined(separator: ", "))]}"#)
    }

    /// The answer as `dom-wa` would get it: through JSON.
    func ask(_ command: String, between: () -> Void = {}) -> [String: Any] {
        let body = Reader.answer(command, folder: Folder(paths.support)!, paths: paths, now: Date().timeIntervalSince1970,
                                 between: between)
        return try! JSONSerialization.jsonObject(with: Data(Reader.encode(body))) as! [String: Any]
    }

    func size(_ path: String) -> Int {
        var info = stat()
        return stat(path, &info) == 0 ? Int(info.st_size) : -1
    }

    /// Every file under the temporary folder, except WhatsApp's own.
    func ourFiles() -> [String] {
        let all = FileManager.default.enumerator(atPath: root)!.allObjects as! [String]
        return all.filter { !$0.hasPrefix("container") }.sorted()
    }
}

func json(_ value: Any) -> String {
    String(decoding: try! JSONSerialization.data(withJSONObject: value, options: [.sortedKeys]), as: UTF8.self)
}

func chatsOf(_ body: [String: Any]) -> [String: [String: Any]] {
    let chats = body["chats"] as? [[String: Any]] ?? []
    return Dictionary(uniqueKeysWithValues: chats.compactMap { chat in (chat["label"] as? String).map { ($0, chat) } })
}
