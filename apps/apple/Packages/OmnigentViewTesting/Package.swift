// swift-tools-version: 6.2
import PackageDescription

let strictSwiftSettings: [SwiftSetting] = [
  .treatAllWarnings(as: .error),
  .strictMemorySafety(),
  .enableUpcomingFeature("ExistentialAny"),
  .enableUpcomingFeature("InternalImportsByDefault"),
  .enableUpcomingFeature("MemberImportVisibility"),
  .enableUpcomingFeature("InferIsolatedConformances"),
  .enableUpcomingFeature("NonisolatedNonsendingByDefault"),
]

let package = Package(
  name: "OmnigentViewTesting",
  platforms: [.macOS("26.0")],
  products: [.library(name: "OmnigentViewTesting", targets: ["OmnigentViewTesting"])],
  targets: [
    .target(name: "OmnigentViewTestingBootstrap"),
    .target(
      name: "OmnigentViewTesting", dependencies: ["OmnigentViewTestingBootstrap"],
      swiftSettings: strictSwiftSettings),
  ],
  swiftLanguageModes: [.v6]
)
