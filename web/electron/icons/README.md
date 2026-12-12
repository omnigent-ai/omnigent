# App icons

- `../../platform-assets/AppIcon.icon` — source of truth for the Apple
  platform icon: an Apple Icon Composer bundle (layered artwork + gradient
  background), shared by Electron and iOS.
- `Assets.car` + `icon.icns` — compiled from `AppIcon.icon` by `actool`
  (checked in so builds don't require Xcode 26+). `Assets.car` gives the
  native dynamic icon on macOS 26+ (liquid glass, light/dark/tinted);
  `icon.icns` is the static fallback used by older macOS and as
  electron-builder's `mac.icon`. The `build/afterPack.js` hook copies
  `Assets.car` into the app bundle, and `CFBundleIconName=AppIcon`
  (in `mac.extendInfo`) tells macOS to look for it. electron-builder
  has no native `.icon` support yet — see
  https://github.com/electron-userland/electron-builder/issues/9254.
- `icon.ico` / `icon.png` — Windows installer icon, and the PNG used at
  runtime for Electron windows/dialogs.
- `icon.svg` — Linux launcher icon (`linux.icon` in `package.json`), a
  copy of the square `docs/images/omnigent-logo.svg`. electron-builder
  installs it as
  `/usr/share/icons/hicolor/scalable/apps/<executableName>.svg` so
  desktop environments that ignore a lone 1024×1024 PNG still resolve
  `Icon=<executableName>` from the `.desktop` file.

## Regenerating after editing AppIcon.icon

Requires Xcode 26+ (Icon Composer `.icon` support in actool):

```bash
cd web/electron/icons
TMP=$(mktemp -d)
DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer xcrun actool ../../platform-assets/AppIcon.icon \
  --compile "$TMP" --platform macosx --minimum-deployment-target 11.0 \
  --app-icon AppIcon --output-partial-info-plist "$TMP/partial.plist"
cp "$TMP/Assets.car" Assets.car
cp "$TMP/AppIcon.icns" icon.icns
rm -rf "$TMP"
```

## Dev icon

`dev/icon.png` is an amber variant that dev builds (`just electron-dev`,
`just electron-run`) set as their Dock icon at runtime, so they stand apart
from an installed Omnigent. Its source, `dev/AppIcon.icon`, is `AppIcon.icon`
with only the background fill changed. To re-render it with the same margins
as `icon.png` (Xcode 26+):

```bash
cd web/electron/icons/dev
TMP=$(mktemp -d)
"/Applications/Xcode.app/Contents/Applications/Icon Composer.app/Contents/Executables/ictool" \
  AppIcon.icon --export-image --output-file "$TMP/full.png" \
  --platform macOS --rendition Default --width 1024 --height 1024 --scale 1
sips -Z 824 "$TMP/full.png" --out "$TMP/small.png"
sips -p 1024 1024 "$TMP/small.png" --out icon.png
rm -rf "$TMP"
```
