// swift-tools-version: 6.2
import PackageDescription

let package = Package(
  name: "OmnigentBrowserWindow",
  platforms: [.macOS("26.0")],
  products: [
    .library(name: "OmnigentBrowserWindow", type: .static, targets: ["OmnigentBrowserWindow"])
  ],
  dependencies: [.package(path: "../../../../apps/apple/Packages/OmnigentWebLayer")],
  targets: [
    .target(
      name: "OmnigentBrowserWindow",
      dependencies: [
        .product(name: "OmnigentWebLayer", package: "OmnigentWebLayer")
      ])
  ]
)
