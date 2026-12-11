import ProjectDescription
import ProjectDescriptionHelpers

let webHost = BrowserTargets.Configuration(
  appTargetName: "WebLayerAppKitExample",
  appProductName: "WebLayerAppKitExample",
  appBundleId: "ai.omnigent.weblayer-appkit-example",
  webLayerPackagePath: "..",
  cefOutPath: "../Vendor/cef/out"
)

let appKitExample = Target.target(
  name: "WebLayerAppKitExample",
  destinations: [.mac],
  product: .app,
  bundleId: "ai.omnigent.weblayer-appkit-example",
  deploymentTargets: .macOS("26.0"),
  infoPlist: .extendingDefault(with: ["NSPrincipalClass": "NSApplication"]),
  sources: ["AppKitExample/*.swift"],
  resources: ["AppKitExample/Page.html"],
  scripts: BrowserTargets.appScripts(webHost),
  dependencies: [.package(product: "OmnigentWebLayer")] + BrowserTargets.appDependencies(webHost),
  settings: .settings(base: BrowserTargets.appSettings.merging(["SWIFT_VERSION": "6.0"]) { _, new in new })
)

let project = Project(
  name: "WebLayerAppKitExample",
  packages: [.package(path: "..")],
  settings: .settings(base: [
    "MACOSX_DEPLOYMENT_TARGET": "26.0",
    "ENABLE_USER_SCRIPT_SANDBOXING": "YES",
  ]),
  targets: [appKitExample] + BrowserTargets.helperTargets(webHost)
)
