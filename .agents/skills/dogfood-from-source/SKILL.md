---
name: dogfood-from-source
description: Set up macOS dogfooding from a source checkout — build the Omnigent desktop app from source to replace /Applications/Omnigent.app, then run this checkout's web UI (`just dev ui`) against a remote or Databricks-hosted server over HTTPS so the desktop app can connect to it. Load when the user asks to "build the desktop app from source", "replace my Omnigent.app", "dogfood my branch", "run the local UI against <server>", or hits ERR_CERT_AUTHORITY_INVALID / missing-token errors from `just dev ui`.
---

# Dogfood Omnigent from source (macOS)

Two independent parts; do only what the user asks for:

1. Build the desktop app from this checkout and install it over the released app.
2. Run this checkout's UI against a server the user already uses, over HTTPS.

Ask the user for the server URL if they haven't given one (for a Databricks
workspace: `https://<workspace-host>/?o=<org-id>`).

## 1. Build and install the desktop app

`pnpm run build:mac` makes the **Omnigent Dev** package (`ai.omnigent.desktop-dev`),
which keeps its own app data (see `web/electron/README.md`, "Build a
distributable"). To *replace* the installed app and keep its servers, cookies and
settings, build with the production identity instead. The release identity's
Developer ID certificate is not on contributor machines, so sign with the user's
own certificate:

```sh
ROOT=$(git rev-parse --show-toplevel)   # run from inside the checkout
security find-identity -v -p codesigning   # pick an "Apple Development: …" hash
(cd "$ROOT" && just _ensure-web _ensure-electron)
# Use --x64 instead of --arm64 on Intel Macs. Output goes to the ignored dist/.
(cd "$ROOT/web/electron" && pnpm run build:overlay && \
  pnpm exec electron-builder --mac dir --arm64 \
    -c.mac.identity=<identity-hash> -c.mac.notarize=false)
```

Takes a few minutes; run it in the background. If there is no signing identity,
stop and ask: an unsigned build can't reuse the installed app's keychain items.

Verify, then swap it in. Quitting closes the user's Omnigent windows; tell them
first. Run this as one block: it touches `/Applications/Omnigent.app` only after
the new bundle verifies and has been staged in the backup folder, it moves the
installed app to the backup, and it never overwrites an existing backup.

```sh
ROOT=$(git rev-parse --show-toplevel)
APP="$ROOT/web/electron/dist/mac-arm64/Omnigent.app"   # dist/mac/ on x64
BACKUP_DIR=~/omnigent-app-backup
BACKUP="$BACKUP_DIR/Omnigent-<version>.app"
STAGED="$BACKUP_DIR/staged/Omnigent.app"
if [ "$(defaults read "$APP/Contents/Info.plist" CFBundleIdentifier)" = ai.omnigent.desktop ] &&
   codesign --verify --deep --strict "$APP" &&
   [ ! -e "$BACKUP" ] && [ ! -e "$STAGED" ] &&
   mkdir -p "$BACKUP_DIR/staged" && ditto "$APP" "$STAGED"; then
  osascript -e 'tell application id "ai.omnigent.desktop" to quit'
  while pgrep -f /Applications/Omnigent.app/Contents/MacOS/Omnigent >/dev/null; do sleep 1; done
  { [ ! -e /Applications/Omnigent.app ] || mv /Applications/Omnigent.app "$BACKUP"; } &&
    mv "$STAGED" /Applications/Omnigent.app && open /Applications/Omnigent.app
else
  echo "Not installed: bundle check failed, or the backup or staged path exists." >&2
fi
```

- Name the backup after the version it holds (`codesign -dv` shows whether it
  is an official release or an earlier source build). If a backup by that name
  exists, pick another name; don't delete an official release's backup.
- macOS may ask once whether the new build may use its keychain item: Always Allow.
- Set the app's updates to manual: the update feed serves signed releases that
  won't install over, or will replace, a source build.
- To restore: quit, then move the backup back to `/Applications/Omnigent.app`.

## 2. Run the UI against a server

Use `--https`: plain `just dev ui` serves HTTP/1.1, whose per-origin connection
limit stalls a real session's many streams. `--https` serves HTTP/2 (details in
`dev/omnidev/README.md`, "Remote UI").

The desktop app can't click past an untrusted certificate
(`ERR_CERT_AUTHORITY_INVALID`), so replace omnidev's self-signed pair with a
trusted one, once per machine. `mkcert -install` changes the system trust store
and asks for a password, so the user runs these themselves:

```sh
brew install mkcert
mkcert -install
mkdir -p "${XDG_CACHE_HOME:-$HOME/.cache}/omnidev/dev-tls"
mkcert -cert-file "${XDG_CACHE_HOME:-$HOME/.cache}/omnidev/dev-tls/cert.pem" \
       -key-file  "${XDG_CACHE_HOME:-$HOME/.cache}/omnidev/dev-tls/key.pem" \
       localhost 127.0.0.1 ::1
```

omnidev keeps a pair that matches and has more than a day left, so it won't
overwrite this one. A browser that accepted the old certificate keeps showing
"Not Secure" until it is fully restarted.

`just dev ui` needs a TTY and runs until stopped: start it in a terminal the
user can see, not a background job.

```sh
just dev ui --https --server '<server-url>'
# Databricks workspace whose host has no CLI login:
just dev ui --https --server 'https://<workspace-host>/?o=<org-id>' --databricks-profile <profile>
```

- Add `--prod` to test the production bundle (no hot reload).
- Tokens come from `databricks auth token`. If it reports no login for the host,
  list profiles with `databricks auth profiles` and pass the one for that
  workspace with `--databricks-profile` (remembered with the server), or have the
  user run `databricks auth login --host <workspace-url>`. Don't read
  `~/.databrickscfg`.
- Wait for Vite's `Local: https://localhost:<port>/` line; the port moves up
  from 5173 when others are taken. Check the proxy without a browser:
  `curl -s https://localhost:<port>/health` returns `{"status":"ok"}`.
- `getaddrinfo ENOTFOUND` from the proxy means the server's host doesn't
  resolve (often a dropped VPN), not a UI bug.

To run a Linux host from the latest `main` and keep it updated, use
`dev/dogfood/README.md` instead; it doesn't cover the desktop app.

## Hand-off

Tell the user the commit built, the backup path, and the UI URL, and how to
check it: open Omnigent and confirm their servers and sessions are intact; add
`https://localhost:<port>/` as a server in the desktop app and confirm it
connects and lists the server's sessions; edit a file under `web/src/` and see it
reload (without `--prod`).
