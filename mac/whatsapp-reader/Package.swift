// swift-tools-version:6.0
// The WhatsApp reader: the one program that gets Full Disk Access. It links only system libraries and builds to a
// single executable. Build and install it with scripts/build_whatsapp_reader.py; test it with `swift test`.
import PackageDescription

let package = Package(
    name: "DomWhatsAppReader",
    platforms: [.macOS(.v14)],
    targets: [
        .target(name: "CSQLiteHarden", linkerSettings: [.linkedLibrary("sqlite3")]),
        .target(name: "WhatsAppReader", dependencies: ["CSQLiteHarden"]),
        .executableTarget(name: "DomWhatsAppReader", dependencies: ["WhatsAppReader"]),
        .testTarget(name: "WhatsAppReaderTests", dependencies: ["WhatsAppReader"]),
    ]
)
