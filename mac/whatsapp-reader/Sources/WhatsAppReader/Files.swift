import Darwin

/// A reader file that cannot be trusted as written. The detail names the file, never its content.
public struct SettingsError: Error {
    public let detail: String
    init(_ detail: String) { self.detail = detail }
}

func isRegular(_ info: stat) -> Bool { (info.st_mode & S_IFMT) == S_IFREG }

/// Read up to `limit` bytes from an open file; nil when it holds more.
func readAll(_ descriptor: Int32, limit: Int) -> [UInt8]? {
    var data = [UInt8]()
    var chunk = [UInt8](repeating: 0, count: 65_536)
    while true {
        let count = chunk.withUnsafeMutableBytes { read(descriptor, $0.baseAddress, $0.count) }
        if count < 0 && errno == EINTR { continue }
        if count <= 0 { break }
        data += chunk[0..<count]
        if data.count > limit { return nil }
    }
    return data
}

/// The reader's own folder, opened once and checked through the open descriptor. Every file in it is reached through
/// that descriptor and never through a path, so swapping the folder for a link after the check changes nothing: the
/// reader, which holds the grant, can never be steered into creating, replacing or deleting files elsewhere.
final class Folder {
    static let config = "config.toml"
    static let allowlist = "allowlist.json"
    static let key = "key"
    static let request = "request.json"
    static let answer = "answer.json"
    static let lock = "reader.lock"

    let descriptor: Int32

    /// Nil unless `path` is a real folder of ours that nobody else can write. The reader never makes it.
    init?(_ path: String) {
        let descriptor = open(path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
        guard descriptor >= 0 else { return nil }
        var info = stat()
        guard fstat(descriptor, &info) == 0, (info.st_mode & S_IFMT) == S_IFDIR, info.st_uid == getuid(),
              info.st_mode & 0o022 == 0 else {
            close(descriptor)
            return nil
        }
        self.descriptor = descriptor
    }

    deinit {
        close(descriptor)
    }

    /// The bytes of a regular file of ours in the folder, or nil when there is none. Links are never followed.
    func read(_ name: String, limit: Int) throws -> [UInt8]? {
        let file = openat(descriptor, name, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC)
        if file < 0 {
            if errno == ENOENT { return nil }
            throw SettingsError("\(name) cannot be opened")
        }
        defer { close(file) }
        var info = stat()
        guard fstat(file, &info) == 0, isRegular(info), info.st_uid == getuid(), info.st_size <= limit,
              let data = readAll(file, limit: limit) else {
            throw SettingsError("\(name) is not a plain file of yours within \(limit) bytes")
        }
        return data
    }

    /// Replace `name` atomically with a 0600 file. A link at `name` is replaced, never written through.
    func write(_ name: String, _ data: [UInt8]) throws {
        var random = [UInt8](repeating: 0, count: 12)
        arc4random_buf(&random, random.count)
        let temporary = ".new-" + random.map { String($0, radix: 16) }.joined()
        let file = openat(descriptor, temporary, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0o600)
        guard file >= 0 else { throw SettingsError("\(name) cannot be written") }
        var written = 0
        while written < data.count {
            let count = data[written...].withUnsafeBytes { Darwin.write(file, $0.baseAddress, $0.count) }
            if count < 0 && errno == EINTR { continue }
            if count <= 0 { break }
            written += count
        }
        let closed = close(file) == 0
        guard written == data.count, closed, renameat(descriptor, temporary, descriptor, name) == 0 else {
            unlinkat(descriptor, temporary, 0)
            throw SettingsError("\(name) cannot be written")
        }
    }

    func remove(_ name: String) {
        unlinkat(descriptor, name, 0)
    }

    /// The lock file, opened without following a link or waiting on a pipe. Nil if it is anything but a plain file.
    func openLock() -> Int32? {
        let file = openat(descriptor, Folder.lock, O_WRONLY | O_CREAT | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC, 0o600)
        guard file >= 0 else { return nil }
        var info = stat()
        guard fstat(file, &info) == 0, isRegular(info), info.st_uid == getuid() else {
            close(file)
            return nil
        }
        return file
    }
}
