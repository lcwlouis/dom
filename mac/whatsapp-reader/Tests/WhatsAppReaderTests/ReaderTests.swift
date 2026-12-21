import Darwin
import Foundation
import Testing
@testable import WhatsAppReader

let secret = "canary-in-a-chat-nobody-allowed"

/// Sam (direct) and Family (group) are allowed; the others hold canaries.
func family(level: String = "full") -> World {
    let world = World()
    let sam = world.chat("sam\(direct)", 0, "Sam")
    let family = world.chat("family\(group)", 1, "Canary Group Subject")
    let other = world.chat("other\(direct)", 0, "Canary Other Person")
    let status = world.chat("status@broadcast", 3, "Canary Status")
    let odd = world.chat("odd\(group)", 0, "Canary Mismatch")
    let robin = world.member(family, "robin\(lid)", saved: "Robin")
    let kim = world.member(family, "kim\(lid)")
    world.message(sam, "lunch on friday?")
    world.message(family, "who has the keys", member: robin)
    world.message(family, "me", member: kim)
    for chat in [other, status, odd] { world.message(chat, secret) }
    world.allow([("sam\(direct)", "Sam", "direct", level), ("family\(group)", "Family", "group", level)])
    return world
}

@Suite struct Settings {
    @Test(arguments: [nil, "", "enabled = false\n", "# enabled = true\n"])
    func offByDefaultTouchesNothing(config: String?) {
        let world = World()
        world.chat("sam\(direct)", 0, "Sam")
        if let config { world.write(world.file(Folder.config), config) } else { unlink(world.file(Folder.config)) }
        unlink(world.file(Folder.key))
        for command in Reader.commands + ["send"] {
            var looked = false
            #expect(json(Reader.answer(command, folder: Folder(world.paths.support)!, paths: world.paths, now: 0, between: { looked = true }))
                    == #"{"error":"disabled","ok":false}"#)
            #expect(!looked)
        }
    }

    @Test(arguments: ["enabled = \"yes\"\n", "enabled = 1\n", "enabled = true\nwindow_days = 0\n",
                      "enabled = true\nwindow_days = 91\n", "enabled = true\nother = 1\n", "not toml =",
                      "enabled = true\nenabled = true\n", "enabled = true\nwindow_days = -3\n"])
    func aDoubtfulConfigReadsNothing(config: String) {
        let world = family()
        world.write(world.file(Folder.config), config)
        #expect(world.ask("doctor")["error"] as? String == "settings")
    }

    @Test func theConfigTakesCommentsAndAWindow() throws {
        let world = World()
        world.write(world.file(Folder.config), "# Dom's reader\nenabled = true  # on\nwindow_days = 3\n")
        #expect(try loadConfig(Folder(world.paths.support)!) == Config(enabled: true, windowDays: 3))
    }

    @Test(arguments: ["{", #"{"v": 2, "chats": []}"#, #"{"v": true, "chats": []}"#, #"{"v": 1, "chats": [{"id": "x"}]}"#,
                      #"{"v": 1, "chats": [{"id": "aaaaaaaaaaaaaaaaaaaaaaaa", "label": "a", "kind": "status", "level": "full"}]}"#,
                      #"{"v": 1, "chats": [{"id": "aaaaaaaaaaaaaaaaaaaaaaaa", "label": "a\nb", "kind": "direct", "level": "full"}]}"#,
                      #"{"v": 1, "chats": [{"id": "aaaaaaaaaaaaaaaaaaaaaaaa", "label": "a", "kind": "direct", "level": "full"}, {"id": "bbbbbbbbbbbbbbbbbbbbbbbb", "label": "A", "kind": "direct", "level": "full"}]}"#])
    func aDamagedAllowlistReadsNoChat(content: String) {
        let world = family()
        world.write(world.file(Folder.allowlist), content)
        #expect(world.ask("dry-run")["error"] as? String == "settings")
    }

    @Test func aMissingKeyIsASettingsError() {
        let world = family()
        unlink(world.file(Folder.key))
        #expect(world.ask("chats")["error"] as? String == "settings")
        #expect(world.size(world.file(Folder.key)) == -1)  // the reader never makes it
    }

    @Test func linksInTheReadersFolderAreNotFollowed() {
        let world = family()
        let victim = "\(world.root)/victim"
        world.write(victim, "untouched")
        unlink(world.file(Folder.allowlist))
        symlink(victim, world.file(Folder.allowlist))
        #expect(world.ask("dry-run")["error"] as? String == "settings")
    }

    @Test func labelsAndNamesAreOneClearLine() {
        #expect(printable("Sam\u{1b}[2J\u{202e}  x\ty\u{200b}", 60) == "Sam[2J x y")
        #expect(printable("  a  ", 60) == "a")
        #expect(printable("abcdef", 3) == "abc")
        #expect(validLabel("Family") && !validLabel("") && !validLabel("two\nlines") && !validLabel(String(repeating: "x", count: 41)))
    }
}

@Suite struct Answers {
    @Test func theListingOffersDirectChatsAndGroupsWithoutMessages() {
        let world = family()
        let body = world.ask("chats")
        #expect(body["ok"] as? Bool == true)
        let chats = (body["chats"] as! [[String: Any]]).map { "\($0["name"]!) \($0["kind"]!) \($0["members"]!)" }.sorted()
        #expect(chats == ["Canary Group Subject group 2", "Canary Other Person direct <null>", "Sam direct <null>"])
        let text = json(body)
        #expect(!text.contains(secret) && !text.contains("lunch") && !text.contains("@"))
    }

    @Test func listingCountsDistinctTextMembersOfEachGroupAcrossBatches() {
        let world = World()
        for i in 0...500 {
            let id = world.chat("team\(i)\(group)", 1, "Team \(i)")
            if i != 0 {
                world.member(id, "same\(lid)")
                world.member(id, "same\(lid)")
                world.member(id, nil)
            }
        }
        let result = world.ask("chats")
        let chats = result["chats"] as! [[String: Any]]
        #expect(chats.count == 501)
        for item in chats {
            #expect(item["members"] as? Int == (item["name"] as? String == "Team 0" ? 0 : 1))
        }
    }

    @Test func dryRunAndDoctorNeverReportContentOrNames() {
        let world = family()
        let dry = world.ask("dry-run")
        #expect(chatsOf(dry).mapValues { $0["messages"] as! Int } == ["Sam": 1, "Family": 2])
        #expect(chatsOf(dry)["Family"]?["with_text"] as? Int == 2)
        let doctor = world.ask("doctor")
        #expect((doctor["problems"] as! [String]).isEmpty)
        #expect(doctor["message_types"] as! [String: Int] == ["0": 6])
        #expect((doctor["tables"] as! [String: [String]])["ZWAMESSAGE"]!.contains("ZTEXT"))
        #expect((doctor["allowed"] as! [[String: Any]]).map { $0["message_types"] as! [String: Int] } == [["0": 1], ["0": 2]])
        let text = json([dry, doctor])
        for hidden in ["lunch", "keys", secret, "Canary", "Robin", "Kim", "@", "store-one", "stanza"] {
            #expect(!text.contains(hidden), "\(hidden)")
        }
    }

    @Test func nothingIsAllowedUntilTheOwnerAddsIt() {
        let world = family()
        unlink(world.file(Folder.allowlist))
        let body = world.ask("dry-run")
        #expect(body["ok"] as? Bool == true && (body["chats"] as! [Any]).isEmpty)
    }

    @Test func activityLevelCountsNoText() {
        let world = family(level: "activity")
        #expect(chatsOf(world.ask("dry-run")).mapValues { $0["with_text"] as! Int } == ["Sam": 0, "Family": 0])
    }

    @Test func kindsCaptionsAndTheWindow() {
        let world = family()
        let sam: Int64 = 1
        world.message(sam, nil, kind: 1, media: world.media("a caption"))
        world.message(sam, nil, kind: 2, media: world.media("Media/some/path.mp4"))  // a path is not a caption
        world.message(sam, nil, kind: 99)  // unknown: skipped and counted
        world.message(sam, nil, kind: 10)  // a system row: not a message, not counted
        world.message(sam, "too old", ago: 20 * 86_400.0)
        let chat = chatsOf(world.ask("dry-run"))["Sam"] ?? [:]
        #expect(chat["messages"] as? Int == 3 && chat["with_text"] as? Int == 2)
        #expect(chat["by_kind"] as? [String: Int] == ["text": 1, "image": 1, "video": 1])
        #expect(world.ask("dry-run")["skipped_types"] as? Int == 1)
    }

    @Test func rowsWithIdsThatAreNotTextAreSkippedAndCounted() {
        let world = family()
        world.message(1, "blob stanza", stanza: [UInt8]([1, 2]))
        world.message(2, "blob member", member: world.member(2, [UInt8]([1, 2, 3])))
        let dry = world.ask("dry-run")
        #expect(chatsOf(dry).mapValues { $0["messages"] as! Int } == ["Sam": 1, "Family": 2])
        #expect(dry["unreadable"] as? Int == 2)
    }

    @Test func doctorsOtherCountsAddUp() {
        let world = family()
        world.message(1, "x", kind: "text")
        world.message(1, "y", kind: 1.5)
        world.message(1, "z", kind: nil)
        #expect((world.ask("doctor")["message_types"] as! [String: Int])["other"] == 3)
    }

    @Test func aChatThatVanishedIsReportedAndTheRestGoesOn() {
        let world = family()
        world.app.run("DELETE FROM ZWACHATSESSION WHERE ZCONTACTJID = ?", ["sam\(direct)"])
        let chats = chatsOf(world.ask("dry-run"))
        #expect(chats["Sam"]?["found"] as? Bool == false && chats["Family"]?["found"] as? Bool == true)
    }

    @Test func twoSessionsForOneAddressAreNotGuessedBetween() {
        let world = family()
        world.chat("sam\(direct)", 0, "Sam again")
        #expect(chatsOf(world.ask("dry-run"))["Sam"]?["found"] as? Bool == false)
        #expect(!json(world.ask("chats")).contains("Sam"))
    }

    @Test func anAllowedChatWhoseTypeChangedStopsTheRun() {
        let world = family()
        world.app.run("UPDATE ZWACHATSESSION SET ZSESSIONTYPE = 1 WHERE ZCONTACTJID = ?", ["sam\(direct)"])
        #expect(world.ask("dry-run")["error"] as? String == "schema_changed")
    }
}

@Suite struct Requests {
    func request(_ world: World, id: String = String(repeating: "a", count: 32), command: String = "chats", at: Double? = nil) {
        world.write(world.file(Folder.request), #"{"id": "\#(id)", "command": "\#(command)", "at": \#(at ?? Date().timeIntervalSince1970)}"#)
    }

    func answer(_ world: World) -> [String: Any]? {
        guard let data = FileManager.default.contents(atPath: world.file(Folder.answer)) else { return nil }
        return try? JSONSerialization.jsonObject(with: data) as? [String: Any]
    }

    @Test func aFreshRequestIsAnsweredOnceAndDeleted() {
        let world = family()
        request(world)
        #expect(Reader.run(paths: world.paths) == 0)
        let body = answer(world)!
        #expect(body["ok"] as? Bool == true && body["id"] as? String == String(repeating: "a", count: 32))
        #expect(world.size(world.file(Folder.request)) == -1)
        var info = stat()
        stat(world.file(Folder.answer), &info)
        #expect(info.st_mode & 0o777 == 0o600)
    }

    @Test func onlyAFreshWellFormedRequestIsAnswered() {
        let world = family()
        for bad in ["junk", "[]", #"{"id": "short", "command": "chats", "at": 0}"#] {
            world.write(world.file(Folder.request), bad)
            Reader.run(paths: world.paths)
            #expect(answer(world) == nil && world.size(world.file(Folder.request)) == -1)
        }
        request(world, at: Date().timeIntervalSince1970 - 3600)
        Reader.run(paths: world.paths)
        #expect(answer(world) == nil)
        world.write(world.file(Folder.answer), "left behind")
        Reader.run(paths: world.paths)
        #expect(world.size(world.file(Folder.answer)) == -1)
    }

    @Test func aCommandThatIsNotOneReadsNothing() {
        let world = family()
        #expect(json(world.ask("send")) == #"{"error":"unknown_command","ok":false}"#)
    }

    @Test func anAnswerLinkIsReplacedNotWrittenThrough() {
        let world = family()
        let victim = "\(world.root)/victim"
        world.write(victim, "untouched")
        request(world)
        symlink(victim, world.file(Folder.answer))
        Reader.run(paths: world.paths)
        #expect(String(decoding: Array(FileManager.default.contents(atPath: victim)!), as: UTF8.self) == "untouched")
        #expect(answer(world)?["ok"] as? Bool == true)
    }

    @Test func aFolderSwappedForALinkAfterTheCheckIsNotFollowed() throws {
        let world = family()
        let victim = "\(world.root)/victim"
        mkdir(victim, 0o700)
        world.write("\(victim)/\(Folder.request)", "theirs")
        let moved = "\(world.root)/moved"
        request(world)
        Reader.run(paths: world.paths, pinned: {
            rename(world.paths.support, moved)
            symlink(victim, world.paths.support)
        })
        let left = try FileManager.default.contentsOfDirectory(atPath: victim)
        #expect(left == [Folder.request])  // nothing made, replaced or deleted through the link
        #expect(String(decoding: FileManager.default.contents(atPath: "\(victim)/\(Folder.request)")!, as: UTF8.self) == "theirs")
        let answered = try JSONSerialization.jsonObject(with: FileManager.default.contents(atPath: "\(moved)/\(Folder.answer)")!)
        #expect((answered as? [String: Any])?["ok"] as? Bool == true)  // the folder that was checked got the answer
    }

    @Test func aLockThatIsNotAPlainFileIsRefused() {
        let world = family()
        request(world)
        mkfifo(world.file(Folder.lock), 0o600)
        #expect(Reader.run(paths: world.paths) == 1)
        #expect(answer(world) == nil)
    }

    @Test func aLinkInPlaceOfTheFolderIsRefused() {
        let world = family()
        let moved = "\(world.root)/moved"
        rename(world.paths.support, moved)
        symlink(moved, world.paths.support)
        world.write("\(moved)/\(Folder.request)", #"{"id": "\#(String(repeating: "a", count: 32))", "command": "chats", "at": \#(Date().timeIntervalSince1970)}"#)
        #expect(Reader.run(paths: world.paths) == 0)
        #expect(FileManager.default.contents(atPath: "\(moved)/\(Folder.answer)") == nil)
    }

    @Test func withoutItsFolderTheReaderMakesNothing() {
        let world = family()
        let paths = Paths(database: world.paths.database, support: "\(world.root)/absent")
        #expect(Reader.run(paths: paths) == 0)
        #expect(world.size(paths.support) == -1)
    }

    @Test func aFolderOthersCanWriteIsRefused() {
        let world = family()
        request(world)
        chmod(world.paths.support, 0o777)
        Reader.run(paths: world.paths)
        #expect(answer(world) == nil)
    }

    @Test func noCommandWritesToWhatsAppOrLeavesContentOnDisk() throws {
        let world = family()
        let before = try [world.paths.database, world.paths.log].map { try Data(contentsOf: URL(fileURLWithPath: $0)) }
        for command in Reader.commands {
            request(world, command: command)
            Reader.run(paths: world.paths)
            #expect(answer(world)?["ok"] as? Bool == true)
        }
        let after = try [world.paths.database, world.paths.log].map { try Data(contentsOf: URL(fileURLWithPath: $0)) }
        #expect(before == after)
        #expect(world.ourFiles() == ["support", "support/allowlist.json", "support/answer.json", "support/config.toml",
                                     "support/key", "support/reader.lock"])
        for file in world.ourFiles() {
            let data = (try? Data(contentsOf: URL(fileURLWithPath: "\(world.root)/\(file)"))) ?? Data()
            #expect(data.range(of: Data("lunch".utf8)) == nil && data.range(of: Data("keys".utf8)) == nil)
        }
    }
}
