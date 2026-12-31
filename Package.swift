// swift-tools-version: 6.2

import PackageDescription

let package = Package(
    name: "KinakoCollectors",
    platforms: [
        .macOS(.v14),
    ],
    products: [
        .library(
            name: "KinakoEventAppendCore",
            targets: ["KinakoEventAppendCore"]
        ),
        .library(
            name: "KinakoCollectorsKit",
            targets: ["KinakoCollectorsKit"]
        ),
        .executable(
            name: "kinako-collect",
            targets: ["kinako-collect"]
        ),
        .executable(
            name: "kinako-event-append",
            targets: ["kinako-event-append"]
        ),
    ],
    targets: [
        .target(
            name: "KinakoEventAppendCore",
            swiftSettings: [
                .treatAllWarnings(as: .error),
            ]
        ),
        .target(
            name: "KinakoCollectorsKit",
            dependencies: ["KinakoEventAppendCore"],
            swiftSettings: [
                .treatAllWarnings(as: .error),
            ],
            linkerSettings: [
                .linkedLibrary("sqlite3"),
            ]
        ),
        .executableTarget(
            name: "kinako-collect",
            dependencies: ["KinakoCollectorsKit"],
            swiftSettings: [
                .treatAllWarnings(as: .error),
            ]
        ),
        .executableTarget(
            name: "kinako-event-append",
            dependencies: ["KinakoEventAppendCore"],
            swiftSettings: [
                .treatAllWarnings(as: .error),
            ]
        ),
        .testTarget(
            name: "KinakoEventAppendTests",
            dependencies: ["KinakoEventAppendCore"],
            swiftSettings: [
                .treatAllWarnings(as: .error),
            ]
        ),
        .testTarget(
            name: "KinakoCollectorsTests",
            dependencies: ["KinakoCollectorsKit", "KinakoEventAppendCore"],
            swiftSettings: [
                .treatAllWarnings(as: .error),
            ]
        ),
    ]
)
