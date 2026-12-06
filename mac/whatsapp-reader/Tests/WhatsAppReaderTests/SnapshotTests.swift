import Darwin
import Foundation
import Testing
@testable import WhatsAppReader

func messages(_ world: World, _ label: String = "Sam") -> Int? {
    chatsOf(world.ask("dry-run"))[label]?["messages"] as? Int
}

/// The database and its log copied elsewhere, so their bytes can be changed without disturbing the writer.
func copied(_ world: World, change: (inout [UInt8]) -> Void) -> World {
    let copy = World()
    copy.app.close()
    for suffix in ["", "-wal"] {
        unlink(copy.paths.database + suffix)
        _ = FileManager.default.createFile(atPath: copy.paths.database + suffix,
                                           contents: FileManager.default.contents(atPath: world.paths.database + suffix))
    }
    unlink(copy.paths.database + "-shm")
    var log = Array(FileManager.default.contents(atPath: copy.paths.log)!)
    change(&log)
    _ = FileManager.default.createFile(atPath: copy.paths.log, contents: Data(log))
    copy.write(copy.file(Folder.allowlist), String(decoding: Array(FileManager.default.contents(atPath: world.file(Folder.allowlist))!), as: UTF8.self))
    return copy
}

@Suite struct Replay {
    @Test func committedTransactionsInTheLogAreRead() {
        let world = family()
        world.app.exec("PRAGMA wal_checkpoint(TRUNCATE)")
        #expect(world.size(world.paths.log) == 0)
        world.message(1, "only in the log")
        world.message(1, "also only in the log")
        #expect(world.size(world.paths.log) > 0)
        #expect(messages(world) == 3)
        let snapshot = world.ask("doctor")["snapshot"] as! [String: Any]
        #expect(snapshot["log_frames"] as! Int > 0 && snapshot["attempts"] as? Int == 1)
    }

    @Test func aDatabaseThatLivesOnlyInTheLogIsRead() {
        let world = family()  // never checkpointed: the main file holds no table yet
        #expect(messages(world) == 1)
    }

    @Test func aTransactionStillBeingWrittenIsLeftOut() {
        let world = family()
        world.app.exec("PRAGMA cache_size=10; PRAGMA cache_spill=10; BEGIN")
        let before = world.size(world.paths.log)
        for _ in 0..<200 { world.message(1, String(repeating: "spill ", count: 200)) }
        #expect(world.size(world.paths.log) > before)  // pages spilled to the log without a commit
        #expect(messages(world) == 1)
        world.app.exec("COMMIT")
        #expect(messages(world) == 201)
    }

    @Test func aTornLastFrameDropsOnlyItsTransaction() {
        let world = family()
        world.message(1, "second")
        world.message(1, "third")
        let torn = copied(world) { $0.removeLast(100) }
        #expect(messages(torn) == 2)
    }

    @Test func aBrokenChecksumEndsTheLogThere() {
        let world = family()
        world.message(1, "second")
        let middle = world.size(world.paths.log)
        world.message(1, "third")
        world.message(1, "fourth")
        #expect(messages(copied(world) { _ in }) == 4)
        #expect(messages(copied(world) { $0[middle + 24 + 100] ^= 0xFF }) == 2)
        #expect(messages(copied(world) { $0[middle + 9] ^= 0xFF }) == 2)  // another salt
    }

    @Test func aDamagedLogHeaderIsIgnoredLikeSQLiteDoes() {
        let world = family()
        world.app.exec("PRAGMA wal_checkpoint(TRUNCATE)")
        world.message(1, "in the log")
        #expect(messages(copied(world) { $0[0] = 0 }) == 1)
    }

    @Test func theLogParserFollowsSQLitesFormat() {
        #expect(committed([]) == Log())
        #expect(committed([UInt8](repeating: 0, count: 64)) == Log())
    }
}

@Suite struct Races {
    @Test func aCheckpointDuringTheReadIsRetried() {
        let world = family()
        world.message(1, "more")
        var first = true
        let body = world.ask("doctor") {
            if first { world.app.exec("PRAGMA wal_checkpoint(TRUNCATE)") }
            first = false
        }
        #expect((body["snapshot"] as! [String: Any])["attempts"] as? Int == 2)
    }

    @Test func itGivesUpRatherThanReadATornPicture() {
        let world = family()
        let body = world.ask("dry-run") {
            world.message(1, "again")
            world.app.exec("PRAGMA wal_checkpoint(TRUNCATE)")
        }
        #expect(json(body) == #"{"error":"snapshot_busy","ok":false}"#)
    }

    @Test func everyAcceptedPictureHoldsOnlyWholeTransactions() async throws {
        let world = family()
        world.app.exec("PRAGMA wal_checkpoint(TRUNCATE)")
        let writer = Connection(world.paths.database)
        let stop = Flag()
        let thread = Thread {
            var round = 0
            while !stop.value {
                writer.exec("BEGIN; INSERT INTO ZWAMESSAGE (ZCHATSESSION, ZISFROMME, ZMESSAGEDATE, ZTEXT, ZMESSAGETYPE, ZSTANZAID) VALUES (1, 0, \(apple(30)), 'a', 0, 'p\(round)'); INSERT INTO ZWAMESSAGE (ZCHATSESSION, ZISFROMME, ZMESSAGEDATE, ZTEXT, ZMESSAGETYPE, ZSTANZAID) VALUES (1, 0, \(apple(30)), 'b', 0, 'q\(round)'); COMMIT")
                round += 1
                if round % 25 == 0 { writer.exec("PRAGMA wal_checkpoint(PASSIVE)") }
            }
            stop.done = true
        }
        thread.start()
        var accepted = 0
        for _ in 0..<40 {
            let body = world.ask("dry-run")
            if let count = chatsOf(body)["Sam"]?["messages"] as? Int {
                #expect(count % 2 == 1)  // one message before the writer, then pairs
                accepted += 1
            } else {
                #expect(body["error"] as? String == "snapshot_busy")
            }
        }
        stop.value = true
        while !stop.done { usleep(1000) }
        writer.close()
        #expect(accepted > 0)
    }
}

final class Flag: @unchecked Sendable {
    var value = false
    var done = false
}

@Suite struct Damage {
    @Test func aMissingDatabase() {
        let world = World()
        world.app.close()
        for suffix in ["", "-wal", "-shm"] { unlink(world.paths.database + suffix) }
        #expect(world.ask("doctor")["error"] as? String == "db_missing")
    }

    @Test func aLinkInPlaceOfTheDatabaseIsNotFollowed() {
        let source = family()
        let world = World()
        world.app.close()
        for suffix in ["", "-wal", "-shm"] { unlink(world.paths.database + suffix) }
        symlink(source.paths.database, world.paths.database)
        #expect(world.ask("doctor")["error"] as? String == "db_missing")
    }

    @Test(arguments: [[UInt8](), Array("not a database at all, just some text".utf8),
                      Array("SQLite format 3\0".utf8) + [UInt8](repeating: 0xEE, count: 4000)])
    func garbageIsCorrupt(content: [UInt8]) {
        let world = World()
        world.app.close()
        for suffix in ["-wal", "-shm"] { unlink(world.paths.database + suffix) }
        _ = FileManager.default.createFile(atPath: world.paths.database, contents: Data(content))
        #expect(world.ask("doctor")["error"] as? String == "corrupt")
    }

    @Test func aDamagedPageFailsTheCheck() {
        let world = family()
        for _ in 0..<300 { world.message(2, String(repeating: "filler ", count: 30), member: 1) }
        world.app.exec("PRAGMA wal_checkpoint(TRUNCATE)")
        let broken = copied(world) { _ in }
        var bytes = Array(FileManager.default.contents(atPath: broken.paths.database)!)
        let pageSize = 4096
        for page in 2..<(bytes.count / pageSize) { bytes[page * pageSize + 1] = 0x7F; bytes[page * pageSize + 3] = 0xFF }
        _ = FileManager.default.createFile(atPath: broken.paths.database, contents: Data(bytes))
        let error = broken.ask("dry-run")["error"] as? String
        #expect(error == "corrupt" || error == "schema_changed")
    }

    @Test func theConnectionIsHardenedAndReadOnly() throws {
        let world = family()
        let snapshot = try takeSnapshot(world.paths)
        #expect(throws: DatabaseFault.self) { try snapshot.database.rows("CREATE TABLE intruder (a)") }
        #expect(throws: DatabaseFault.self) { try snapshot.database.rows("DELETE FROM ZWAMESSAGE") }
        _ = try? snapshot.database.rows("PRAGMA writable_schema = ON")
        #expect(throws: DatabaseFault.self) { try snapshot.database.rows("UPDATE sqlite_master SET sql = ''") }
        #expect(throws: DatabaseFault.self) { try snapshot.database.rows("ATTACH 'file:other?mode=memory' AS other") }
        #expect(throws: DatabaseFault.self) { try snapshot.database.rows("SELECT load_extension('x')") }
    }
}

@Suite struct Hostile {
    func world(_ sql: String) -> World {
        let world = World(createSchema: false)
        world.app.exec(schema.replacingOccurrences(of: "CREATE TABLE ZWAMESSAGE", with: "CREATE TABLE ZWAMESSAGE_REAL"))
        world.app.exec(sql)
        world.chat("sam\(direct)", 0, "Sam")
        world.allow([("sam\(direct)", "Sam", "direct", "full")])
        return world
    }

    @Test func aViewCannotStandInForATable() {
        let world = world("CREATE VIEW ZWAMESSAGE AS SELECT * FROM ZWAMESSAGE_REAL")
        let body = world.ask("dry-run")
        #expect(body["error"] as? String == "schema_changed")
        #expect((body["problems"] as? [String] ?? []).contains("ZWAMESSAGE: missing"), "\(json(body))")
    }

    @Test func aSchemaThatCallsFunctionsIsNotTrusted() {
        let world = world("""
            CREATE TABLE ZWAMESSAGE (Z_PK INTEGER PRIMARY KEY, ZCHATSESSION INTEGER, ZISFROMME INTEGER,
              ZMESSAGEDATE TIMESTAMP, ZTEXT VARCHAR, ZMESSAGETYPE INTEGER, ZSTANZAID VARCHAR, ZFROMJID VARCHAR,
              ZGROUPMEMBER INTEGER, ZMEDIAITEM INTEGER, ZEVIL TEXT GENERATED ALWAYS AS (zeroblob(1 << 30)) VIRTUAL);
            CREATE TRIGGER noisy AFTER INSERT ON ZWAMESSAGE BEGIN SELECT zeroblob(1); END;
            """)
        world.message(1, "hello")
        let body = world.ask("dry-run")
        #expect(body["ok"] as? Bool == true || body["error"] as? String == "failed")
        #expect(!json(body).contains("hello"))
    }

    @Test func aRenamedColumnIsReportedByName() {
        let world = World()
        world.app.exec("ALTER TABLE ZWAMESSAGE RENAME COLUMN ZTEXT TO ZBODY")
        let body = world.ask("dry-run")
        #expect(body["error"] as? String == "schema_changed" && body["problems"] as! [String] == ["ZWAMESSAGE.ZTEXT: missing"])
    }
}

@Suite struct Gate {
    @Test(arguments: requiredTables)
    func aMissingTableStopsTheRun(table: String) {
        let world = family()
        world.app.exec("DROP TABLE \(table)")
        let body = world.ask("dry-run")
        #expect(body["error"] as? String == "schema_changed" && (body["problems"] as! [String]).contains("\(table): missing"))
        #expect(world.ask("chats")["error"] as? String == "schema_changed")
    }

    @Test func aRetypedColumnStopsTheRun() {
        let world = World()
        world.app.exec("DROP TABLE ZWAPROFILEPUSHNAME; CREATE TABLE ZWAPROFILEPUSHNAME (Z_PK INTEGER PRIMARY KEY, ZJID BLOB, ZPUSHNAME VARCHAR)")
        #expect(world.ask("chats")["problems"] as! [String] == ["ZWAPROFILEPUSHNAME.ZJID: type changed"])
    }

    @Test(arguments: ["UPDATE ZWAMESSAGE SET ZISFROMME = 7", "UPDATE ZWAMESSAGE SET ZMESSAGEDATE = 5",
                      "UPDATE ZWAMESSAGE SET ZTEXT = NULL", "UPDATE ZWAMESSAGE SET ZGROUPMEMBER = NULL"])
    func aColumnThatChangedMeaningStopsTheRun(change: String) {
        let world = family()
        world.app.exec(change)
        let body = world.ask("dry-run")
        #expect(body["error"] as? String == "schema_changed" && body["chats"] == nil)
        let allowed = world.ask("doctor")["allowed"] as! [[String: Any]]
        #expect(allowed.contains { !($0["problems"] as! [String]).isEmpty })
    }
}
