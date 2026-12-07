#!/bin/bash
# Build the opt-in macOS browser window for the unpackaged Electron shell.
set -euo pipefail
cd "$(dirname "$0")"
bridge_dir="$PWD"
sdk_dir="$(cd ../../../../apps/apple/Packages/OmnigentWebLayer && pwd)"
node_include="$(node -p 'require("path").resolve(require("path").dirname(process.execPath), "../include/node")')"
test -f "$node_include/node_api.h" || { echo "Install Node.js with its development headers." >&2; exit 1; }

bash "$sdk_dir/Scripts/fetch-cef.sh"
(cd "$sdk_dir/Example" && mise exec tuist@4.214.1 -- tuist generate --no-open)
xcodebuild -workspace "$sdk_dir/Example/WebLayerAppKitExample.xcworkspace" \
  -scheme WebLayerAppKitExampleWebHost -configuration Debug \
  -destination "platform=macOS,arch=$(uname -m)" -derivedDataPath "$bridge_dir/.build/host" \
  CODE_SIGN_IDENTITY=- CODE_SIGN_STYLE=Manual DEVELOPMENT_TEAM= build

swift build --product OmnigentBrowserWindow
swift_products="$(swift build --show-bin-path)"
target="$(uname -m)-apple-macosx26.0"
xcrun clang -target "$target" -Wall -Wextra -Werror -I "$node_include" \
  -c bridge.c -o .build/bridge.o
xcrun swiftc -target "$target" -emit-library -Xlinker -undefined -Xlinker dynamic_lookup \
  .build/bridge.o "$swift_products/libOmnigentBrowserWindow.a" -o .build/omnigent_browser.node
codesign --force --sign - .build/omnigent_browser.node
