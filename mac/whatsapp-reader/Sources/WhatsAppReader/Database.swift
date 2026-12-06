import CSQLiteHarden
import SQLite3

/// An SQLite failure. Only its code is kept: a message can quote a row.
public struct DatabaseFault: Error {
    public let code: Int32
}

enum Value: Equatable {
    case null
    case integer(Int64)
    case real(Double)
    case text(String)
    case blob

    var number: Double? {
        switch self {
        case .integer(let value): Double(value)
        case .real(let value): value
        default: nil
        }
    }

    var string: String? {
        if case .text(let value) = self { value } else { nil }
    }
}

private let transient = unsafeBitCast(-1, to: sqlite3_destructor_type.self)

/// A read-only connection to the in-memory image of WhatsApp's database.
final class Database {
    let handle: OpaquePointer

    init(handle: OpaquePointer) {
        self.handle = handle
    }

    deinit {
        sqlite3_close_v2(handle)  // frees the image too
    }

    /// Run `sql` and hand each row to `body`. Values never leave as anything but numbers, flags and short strings.
    func each(_ sql: String, _ values: [Value] = [], _ body: ([Value]) throws -> Void) throws {
        var statement: OpaquePointer?
        guard sqlite3_prepare_v3(handle, sql, -1, 0, &statement, nil) == SQLITE_OK, let statement else {
            sqlite3_finalize(statement)
            throw DatabaseFault(code: sqlite3_errcode(handle))
        }
        defer { sqlite3_finalize(statement) }
        for (offset, value) in values.enumerated() {
            let index = Int32(offset + 1)
            switch value {
            case .integer(let number): sqlite3_bind_int64(statement, index, number)
            case .real(let number): sqlite3_bind_double(statement, index, number)
            case .text(let text): sqlite3_bind_text(statement, index, text, -1, transient)
            case .null, .blob: sqlite3_bind_null(statement, index)
            }
        }
        while true {
            let step = sqlite3_step(statement)
            if step == SQLITE_DONE { return }
            guard step == SQLITE_ROW else { throw DatabaseFault(code: step) }
            try body((0..<sqlite3_column_count(statement)).map { column in
                switch sqlite3_column_type(statement, column) {
                case SQLITE_INTEGER: return .integer(sqlite3_column_int64(statement, column))
                case SQLITE_FLOAT: return .real(sqlite3_column_double(statement, column))
                case SQLITE_TEXT:
                    let count = Int(sqlite3_column_bytes(statement, column))
                    guard let bytes = sqlite3_column_text(statement, column) else { return .text("") }
                    return .text(String(decoding: UnsafeBufferPointer(start: bytes, count: count), as: UTF8.self))
                case SQLITE_BLOB: return .blob
                default: return .null
                }
            })
        }
    }

    func rows(_ sql: String, _ values: [Value] = []) throws -> [[Value]] {
        var found = [[Value]]()
        try each(sql, values) { found.append($0) }
        return found
    }
}

/// Open an image of a database in memory, read-only and hardened. The image is SQLite's from here on: it is freed
/// with the connection, or at once when this fails.
func openImage(_ image: UnsafeMutablePointer<UInt8>, count: Int) throws -> Database {
    var handle: OpaquePointer?
    guard sqlite3_open_v2(":memory:", &handle, SQLITE_OPEN_READWRITE | SQLITE_OPEN_CREATE, nil) == SQLITE_OK,
          let handle else {
        sqlite3_close_v2(handle)
        sqlite3_free(image)
        throw SnapshotError(code: "failed")
    }
    let database = Database(handle: handle)
    guard dom_harden(handle) == SQLITE_OK else {
        sqlite3_free(image)
        throw SnapshotError(code: "failed")
    }
    let flags = UInt32(SQLITE_DESERIALIZE_FREEONCLOSE | SQLITE_DESERIALIZE_READONLY)
    guard sqlite3_deserialize(handle, "main", image, Int64(count), Int64(count), flags) == SQLITE_OK else {
        throw SnapshotError(code: "corrupt")
    }
    do {
        for pragma in ["temp_store=MEMORY", "query_only=ON", "trusted_schema=OFF"] {
            try database.each("PRAGMA \(pragma)") { _ in }
        }
        let tables = try tableNames(database)
        for table in requiredTables where tables.contains(table) {  // names from our own list
            guard try database.rows("PRAGMA quick_check(\(table))") == [[.text("ok")]] else {
                throw SnapshotError(code: "corrupt")
            }
        }
    } catch is DatabaseFault {
        throw SnapshotError(code: "corrupt")
    }
    return database
}
