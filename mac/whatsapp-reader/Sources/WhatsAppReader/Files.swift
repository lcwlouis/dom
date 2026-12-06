import Darwin

/// A reader file that cannot be trusted as written. The detail names the file, never its content.
public struct SettingsError: Error {
    public let detail: String
    init(_ detail: String) { self.detail = detail }
}

func baseName(_ path: String) -> String {
    path.split(separator: "/").last.map(String.init) ?? path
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

/// The bytes of a regular file of ours, or nil when there is none. Links are never followed.
func readPrivate(_ path: String, limit: Int) throws -> [UInt8]? {
    let descriptor = open(path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC)
    if descriptor < 0 {
        if errno == ENOENT { return nil }
        throw SettingsError("\(baseName(path)) cannot be opened")
    }
    defer { close(descriptor) }
    var info = stat()
    guard fstat(descriptor, &info) == 0, isRegular(info), info.st_uid == getuid(), info.st_size <= limit,
          let data = readAll(descriptor, limit: limit) else {
        throw SettingsError("\(baseName(path)) is not a plain file of yours within \(limit) bytes")
    }
    return data
}

/// Replace `path` atomically with a 0600 file. A link at `path` is replaced, never written through.
func writePrivate(_ path: String, _ data: [UInt8]) throws {
    let folder = String(path[..<(path.lastIndex(of: "/") ?? path.startIndex)])
    var template = Array("\(folder)/.new-XXXXXX".utf8CString)
    let descriptor = template.withUnsafeMutableBufferPointer { mkstemp($0.baseAddress!) }
    guard descriptor >= 0 else { throw SettingsError("\(baseName(path)) cannot be written") }
    let temporary = template.withUnsafeBufferPointer { String(cString: $0.baseAddress!) }
    var written = 0
    while written < data.count {
        let count = data[written...].withUnsafeBytes { write(descriptor, $0.baseAddress, $0.count) }
        if count < 0 && errno == EINTR { continue }
        if count <= 0 { break }
        written += count
    }
    let closed = close(descriptor) == 0
    guard written == data.count, closed, rename(temporary, path) == 0 else {
        unlink(temporary)
        throw SettingsError("\(baseName(path)) cannot be written")
    }
}

/// Whether `path` is a folder of ours that nobody else can write. The reader never makes it: `dom-wa setup` does.
func isPrivateFolder(_ path: String) -> Bool {
    var info = stat()
    return lstat(path, &info) == 0 && (info.st_mode & S_IFMT) == S_IFDIR && info.st_uid == getuid()
        && info.st_mode & 0o022 == 0
}
