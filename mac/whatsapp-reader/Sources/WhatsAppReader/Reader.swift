import Darwin
import Foundation

/// Answers one request that `dom-wa` left in the reader's folder, then exits. It has no network code, starts no other
/// program, takes no arguments and never writes anything of WhatsApp's to disk.
public enum Reader {
    public static let version = "1"
    static let commands = ["chats", "doctor", "dry-run"]
    static let requestSeconds = 300.0
    static let maxAnswer = 4 * 1024 * 1024

    static func failed(_ code: String, _ extra: [String: Any] = [:]) -> [String: Any] {
        ["ok": false, "error": code].merging(extra) { first, _ in first }
    }

    /// Run one command. Failures are codes and, for the schema, table and column names: never content.
    static func answer(_ command: String?, paths: Paths, now: Double, between: () -> Void = {}) -> [String: Any] {
        do {
            let config = try loadConfig(paths)
            guard config.enabled else { return failed("disabled") }  // before anything of WhatsApp's is touched
            guard let command, commands.contains(command) else { return failed("unknown_command") }
            let key = try loadKey(paths)
            let allowed = try loadAllowlist(paths)
            let snapshot = try takeSnapshot(paths, between: between)
            var body: [String: Any]
            switch command {
            case "doctor":
                body = try doctor(snapshot, key, allowed, config, now: now)
            case "dry-run":
                body = try dryRun(snapshot.database, key, allowed, config, now: now)
            default:
                try checkStructure(snapshot.database)
                body = ["chats": try listing(snapshot.database, key)]
            }
            body["ok"] = true
            return body
        } catch let error as SnapshotError {
            return failed(error.code)
        } catch let error as SchemaChanged {
            return failed("schema_changed", ["problems": error.problems])
        } catch let error as SettingsError {
            return failed("settings", ["detail": error.detail])
        } catch let error as DatabaseFault {
            return failed("failed", ["detail": "sqlite \(error.code)"])
        } catch {
            return failed("failed")
        }
    }

    static func encode(_ body: [String: Any]) -> [UInt8] {
        guard let data = try? JSONSerialization.data(withJSONObject: body, options: [.sortedKeys]) else {
            return Array(#"{"ok":false,"error":"failed"}"#.utf8)
        }
        return Array(data)
    }

    /// The request, if there is a fresh one. It is deleted either way.
    static func takeRequest(_ paths: Paths, now: Double) -> (id: String, command: String?)? {
        defer { unlink(paths.request) }
        guard let data = try? readPrivate(paths.request, limit: 4096),
              let request = try? JSONSerialization.jsonObject(with: Data(data)) as? [String: Any],
              let id = request["id"] as? String, isHex(id, count: 32),
              let at = request["at"] as? NSNumber, CFGetTypeID(at) != CFBooleanGetTypeID(),
              (0...requestSeconds).contains(now - at.doubleValue) else { return nil }
        return (id, request["command"] as? String)
    }

    /// Answer the waiting request, if any. Never makes the reader's folder: with none, nothing was asked.
    @discardableResult
    public static func run(paths: Paths, now: () -> Double = { Date().timeIntervalSince1970 },
                           between: () -> Void = {}) -> Int32 {
        guard isPrivateFolder(paths.support) else { return 0 }
        let lock = open(paths.lock, O_WRONLY | O_CREAT | O_NOFOLLOW | O_CLOEXEC, 0o600)
        guard lock >= 0 else { return 1 }
        defer { close(lock) }
        guard flock(lock, LOCK_EX | LOCK_NB) == 0 else { return 0 }
        unlink(paths.answer)  // an answer nobody collected can name chats
        guard let request = takeRequest(paths, now: now()) else { return 0 }
        var body = answer(request.command, paths: paths, now: now(), between: between)
        body["id"] = request.id
        var data = encode(body)
        if data.count > maxAnswer { data = encode(failed("too_large", ["id": request.id])) }
        do {
            try writePrivate(paths.answer, data)
        } catch {
            return 1
        }
        return 0
    }
}
