import Darwin
import SQLite3

// A consistent picture of WhatsApp's database, held in memory only. The live files are read with plain reads: never
// opened with SQLite, never locked, never written. The log's committed transactions are replayed onto the main file
// the way SQLite's own recovery does it, and nothing is ever written to disk.

let attemptLimit = 5
let logHeader = 32
let frameHeader = 24
let maxImage = 4 << 30
let maxLog = 1 << 30

public struct SnapshotError: Error {
    public let code: String  // db_missing, no_access, snapshot_busy, corrupt, too_large or failed
}

struct Snapshot {
    let database: Database
    let attempts: Int
    let seconds: Double
    let databaseBytes: Int
    let logBytes: Int
    let logFrames: Int
}

private func failure(_ number: Int32) -> SnapshotError {
    switch number {
    case ENOENT, ENOTDIR, ELOOP: SnapshotError(code: "db_missing")
    case EPERM, EACCES: SnapshotError(code: "no_access")
    default: SnapshotError(code: "failed")
    }
}

/// What changes when a checkpoint or a log reset runs. Appends to the log change neither.
struct Fingerprint: Equatable {
    let inode: UInt64
    let size: Int64
    let seconds: Int
    let nanoseconds: Int
    let logHeader: [UInt8]?
}

func fingerprint(_ paths: Paths) throws -> Fingerprint {
    var info = stat()
    guard lstat(paths.database, &info) == 0 else { throw failure(errno) }
    guard isRegular(info) else { throw SnapshotError(code: "db_missing") }
    var header: [UInt8]?
    let descriptor = open(paths.log, O_RDONLY | O_NOFOLLOW | O_CLOEXEC)
    if descriptor >= 0 {
        defer { close(descriptor) }
        var bytes = [UInt8](repeating: 0, count: logHeader)
        let count = bytes.withUnsafeMutableBytes { read(descriptor, $0.baseAddress, $0.count) }
        header = Array(bytes.prefix(max(count, 0)))
    } else if errno != ENOENT {
        throw failure(errno)
    }
    return Fingerprint(inode: info.st_ino, size: info.st_size, seconds: info.st_mtimespec.tv_sec,
                       nanoseconds: info.st_mtimespec.tv_nsec, logHeader: header)
}

/// A regular file opened without following links.
private func openRegular(_ path: String) throws -> (descriptor: Int32, size: Int)? {
    let descriptor = open(path, O_RDONLY | O_NOFOLLOW | O_CLOEXEC)
    if descriptor < 0 {
        if errno == ENOENT { return nil }
        throw failure(errno)
    }
    var info = stat()
    guard fstat(descriptor, &info) == 0, isRegular(info) else {
        close(descriptor)
        throw SnapshotError(code: "db_missing")
    }
    return (descriptor, Int(info.st_size))
}

private func bigEndian(_ bytes: UnsafeBufferPointer<UInt8>, _ at: Int) -> UInt32 {
    UInt32(bytes[at]) << 24 | UInt32(bytes[at + 1]) << 16 | UInt32(bytes[at + 2]) << 8 | UInt32(bytes[at + 3])
}

/// SQLite's log checksum: pairs of 32-bit words, in the byte order the log's magic number names.
private func checksum(_ bytes: UnsafeBufferPointer<UInt8>, _ from: Int, _ count: Int, _ start: (UInt32, UInt32),
                      bigEndianWords: Bool) -> (UInt32, UInt32) {
    var (first, second) = start
    var at = from
    while at < from + count {
        let x0 = bigEndianWords ? bigEndian(bytes, at) : bigEndian(bytes, at).byteSwapped
        let x1 = bigEndianWords ? bigEndian(bytes, at + 4) : bigEndian(bytes, at + 4).byteSwapped
        first = first &+ x0 &+ second
        second = second &+ x1 &+ first
        at += 8
    }
    return (first, second)
}

/// The frames of every committed transaction in a write-ahead log, in order. A frame that does not continue the
/// checksum chain or carries other salts ends the log, as in SQLite's recovery, so a transaction still being written
/// (or torn by a concurrent write) is left out whole.
struct Frame: Equatable {
    let page: Int
    let offset: Int  // where the page's bytes start in the log
}

struct Log: Equatable {
    var pageSize = 0
    var pages = 0  // the database's size in pages after the last commit
    var frames: [Frame] = []
}

func committed(_ log: [UInt8]) -> Log {
    log.withUnsafeBufferPointer { bytes in
        var result = Log()
        guard bytes.count >= logHeader else { return result }
        let magic = bigEndian(bytes, 0)
        let pageSize = Int(bigEndian(bytes, 8))
        guard magic & 0xFFFF_FFFE == 0x377F_0682, bigEndian(bytes, 4) == 3_007_000,
              (512...65_536).contains(pageSize), pageSize & (pageSize - 1) == 0 else { return result }
        let bigEndianWords = magic & 1 == 1
        var sum = checksum(bytes, 0, 24, (0, 0), bigEndianWords: bigEndianWords)
        guard sum == (bigEndian(bytes, 24), bigEndian(bytes, 28)) else { return result }
        let salts = (bigEndian(bytes, 16), bigEndian(bytes, 20))
        result.pageSize = pageSize
        var pending: [Frame] = []
        var at = logHeader
        while at + frameHeader + pageSize <= bytes.count {
            let page = Int(bigEndian(bytes, at))
            let size = Int(bigEndian(bytes, at + 4))
            guard page > 0, (bigEndian(bytes, at + 8), bigEndian(bytes, at + 12)) == salts else { break }
            sum = checksum(bytes, at, 8, sum, bigEndianWords: bigEndianWords)
            sum = checksum(bytes, at + frameHeader, pageSize, sum, bigEndianWords: bigEndianWords)
            guard sum == (bigEndian(bytes, at + 16), bigEndian(bytes, at + 20)) else { break }
            pending.append(Frame(page: page, offset: at + frameHeader))
            if size > 0 {
                result.frames += pending
                result.pages = size
                pending = []
            }
            at += frameHeader + pageSize
        }
        return result
    }
}

private func pageSize(_ image: UnsafeMutablePointer<UInt8>, count: Int) -> Int? {
    guard count >= 100 else { return nil }
    let size = Int(image[16]) << 8 | Int(image[17])
    return size == 1 ? 65_536 : size
}

/// Read both files and replay the log onto the main file. The result is an `sqlite3_malloc` buffer.
private func readImage(_ paths: Paths) throws -> (image: UnsafeMutablePointer<UInt8>, count: Int, log: Int, frames: Int) {
    var logBytes = [UInt8]()
    if let (descriptor, size) = try openRegular(paths.log) {
        defer { close(descriptor) }
        guard size <= maxLog, let data = readAll(descriptor, limit: maxLog) else { throw SnapshotError(code: "too_large") }
        logBytes = data
    }
    guard let (descriptor, fileSize) = try openRegular(paths.database) else { throw SnapshotError(code: "db_missing") }
    defer { close(descriptor) }
    // SQLite ignores a log beside an empty database, and so does this.
    let log = fileSize > 0 ? committed(logBytes) : Log()
    let count = log.frames.isEmpty ? fileSize : log.pages * log.pageSize
    guard count > 0 else { throw SnapshotError(code: "corrupt") }
    guard count <= maxImage, fileSize <= maxImage else { throw SnapshotError(code: "too_large") }
    guard let memory = sqlite3_malloc64(UInt64(count)) else { throw SnapshotError(code: "too_large") }
    let image = memory.bindMemory(to: UInt8.self, capacity: count)
    var done = 0
    while done < min(fileSize, count) {
        let got = read(descriptor, image + done, min(fileSize, count) - done)
        if got < 0 && errno == EINTR { continue }
        if got <= 0 { break }
        done += got
    }
    if done < count { (image + done).initialize(repeating: 0, count: count - done) }
    if !log.frames.isEmpty {
        if done >= 100, pageSize(image, count: count) != log.pageSize {
            sqlite3_free(memory)
            throw SnapshotError(code: "corrupt")
        }
        logBytes.withUnsafeBufferPointer { bytes in
            for frame in log.frames where frame.page <= log.pages {
                (image + (frame.page - 1) * log.pageSize).update(from: bytes.baseAddress! + frame.offset,
                                                                 count: log.pageSize)
            }
        }
    }
    // The image has no log of its own: mark it as a rollback-journal database, or SQLite would look for one.
    if count >= 100 && image[18] == 2 && image[19] == 2 {
        image[18] = 1
        image[19] = 1
    }
    return (image, count, logBytes.count, log.frames.count)
}

private func monotonic() -> Double { Double(clock_gettime_nsec_np(CLOCK_UPTIME_RAW)) / 1e9 }

/// Take a picture of the database. `between` runs after the reads, before the second look: tests use it.
func takeSnapshot(_ paths: Paths, between: () -> Void = {}) throws -> Snapshot {
    let started = monotonic()
    for attempt in 1...attemptLimit {
        let before = try fingerprint(paths)
        let read = try readImage(paths)
        between()
        if try fingerprint(paths) == before {
            let seconds = monotonic() - started
            let database = try openImage(read.image, count: read.count)
            return Snapshot(database: database, attempts: attempt, seconds: seconds, databaseBytes: Int(before.size),
                            logBytes: read.log, logFrames: read.frames)
        }
        sqlite3_free(read.image)  // a checkpoint or a log reset ran while reading: try again
        usleep(UInt32(50_000 * attempt))
    }
    throw SnapshotError(code: "snapshot_busy")
}
