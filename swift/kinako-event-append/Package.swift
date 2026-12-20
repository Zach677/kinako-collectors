// swift-tools-version: 6.2

import PackageDescription

let package = Package(
    name: "kinako-event-append",
    platforms: [
        .macOS(.v14),
    ],
    products: [
        .library(
            name: "KinakoEventAppendCore",
            targets: ["KinakoEventAppendCore"]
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
    ]
)
