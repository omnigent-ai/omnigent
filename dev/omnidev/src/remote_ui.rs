//! `omnidev ui` — run only this checkout's Vite UI in the foreground, proxied
//! to a remote Omnigent server given by `--server` or picked from recent ones.
//! `--prod` builds the production bundle and serves it with `vite preview`.
//! `--https` serves it over TLS, which Vite pairs with HTTP/2.
//!
//! Vite's dev proxy (`web/vite.config.ts`) does the server-specific work: it
//! fills in the workspace API mount, turns a `?o=<org-id>` selector into the
//! org routing header, and mints tokens from the Databricks CLI profile.

use std::fs::OpenOptions;
use std::io::{IsTerminal, Write};
use std::os::unix::fs::{DirBuilderExt, PermissionsExt};
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::Command;

use anyhow::{anyhow, bail, Context, Result};
use crossterm::cursor::MoveUp;
use crossterm::event::{self, Event, KeyCode, KeyEventKind, KeyModifiers};
use crossterm::queue;
use crossterm::terminal::{self, Clear, ClearType};
use serde::{Deserialize, Serialize};

use crate::{paths, pod};

const MAX_RECENT: usize = 10;
const PICKER_TITLE: &str = "Server (↑/↓ select, Enter start, Esc cancel):";
const NEW_URL_ROW: &str = "Enter a new URL…";

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Server {
    pub url: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub databricks_profile: Option<String>,
}

pub fn run(
    server_url: Option<String>,
    databricks_profile: Option<String>,
    prod: bool,
    https: bool,
) -> Result<()> {
    let repo_root = paths::find_repo_root(&std::env::current_dir()?, false)?;
    let recent_path = paths::recent_servers_path()?;
    let mut recent = load_recent(&recent_path);
    let Some(url) = (match server_url {
        Some(url) => Some(url),
        None => pick(&recent)?,
    }) else {
        eprintln!("Cancelled.");
        return Ok(());
    };
    check_url(&url)?;
    // Reuse the profile last paired with this URL unless one is given; "" clears it.
    let databricks_profile = match databricks_profile {
        Some(profile) => Some(profile).filter(|profile| !profile.is_empty()),
        None => recent
            .iter()
            .find(|known| known.url == url)
            .and_then(|known| known.databricks_profile.clone()),
    };
    let server = Server {
        url,
        databricks_profile,
    };
    remember(&mut recent, server.clone());
    if let Err(error) = save_recent(&recent_path, &recent) {
        eprintln!("omnidev: could not remember {}: {error:#}", server.url);
    }

    let web = repo_root.join("web");
    if pod::web_deps_stale(&web, pod::oss_web_manifests(&repo_root)) {
        eprintln!("web deps missing or stale — running pnpm install");
        // Non-fatal like the supervisor's prepare step: Vite reports anything still missing.
        let installed = Command::new("pnpm")
            .arg("install")
            .current_dir(&web)
            .status()
            .is_ok_and(|status| status.success());
        if !installed {
            eprintln!("omnidev: pnpm install failed; starting Vite anyway");
        }
    }

    // A static token left in the shell would be sent to whichever server was picked.
    if std::env::var_os("OMNIGENT_AUTH_TOKEN").is_some() {
        eprintln!("omnidev: ignoring OMNIGENT_AUTH_TOKEN; use --databricks-profile instead");
    }
    // Before any build, so a missing or too-old openssl fails fast.
    let tls = if https {
        Some(dev_tls_files(
            &paths::cache_home()?.join("omnidev").join("dev-tls"),
            "openssl",
        )?)
    } else {
        None
    };
    let mut vite = if prod {
        // Outside omnigent/server/static; per server, since the bundle inlines the workspace flag
        // and a build empties its dir under any preview still serving it.
        let out_dir = paths::default_pod_dir(&repo_root)?.join(format!(
            "web-ui-prod-{}",
            paths::short_hash(server.url.as_bytes())
        ));
        let out_dir = out_dir.to_string_lossy();
        eprintln!(
            "Building this checkout's production UI for {}",
            label(&server)
        );
        // The build must see OMNIGENT_URL too: it inlines the workspace flag.
        let built = pnpm(&web, &server, &["run", "build", "--outDir", &out_dir])
            .status()
            .context("building the UI with pnpm")?;
        if !built.success() {
            bail!("production UI build failed");
        }
        pnpm(
            &web,
            &server,
            &["run", "preview", "--outDir", &out_dir, "--open"],
        )
    } else {
        pnpm(&web, &server, &["run", "dev", "--open"])
    };
    if let Some((cert, key)) = tls {
        vite.env("OMNIGENT_DEV_TLS_CERT", cert)
            .env("OMNIGENT_DEV_TLS_KEY", key);
    }
    eprintln!("Starting this checkout's UI against {}", label(&server));
    // exec so Ctrl-C and Vite's own keyboard shortcuts reach Vite directly.
    Err(vite.exec()).context("starting Vite with pnpm")
}

/// `pnpm <args>` in `web/` with the proxy env for `server`; TLS is off unless the caller adds it.
fn pnpm(web: &Path, server: &Server, args: &[&str]) -> Command {
    let mut command = Command::new("pnpm");
    command
        .args(args)
        .current_dir(web)
        .env("OMNIGENT_URL", &server.url)
        .env_remove("OMNIGENT_AUTH_TOKEN")
        .env_remove("OMNIGENT_DEV_TLS_CERT")
        .env_remove("OMNIGENT_DEV_TLS_KEY");
    match &server.databricks_profile {
        Some(profile) => command.env("OMNIGENT_DATABRICKS_PROFILE", profile),
        None => command.env_remove("OMNIGENT_DATABRICKS_PROFILE"),
    };
    command
}

/// Self-signed localhost certificate and key in `dir`, created with `openssl` on first use.
fn dev_tls_files(dir: &Path, openssl: &str) -> Result<(PathBuf, PathBuf)> {
    let (cert, key) = (dir.join("cert.pem"), dir.join("key.pem"));
    let parent = dir.parent().context("certificate dir has no parent")?;
    let name = dir.file_name().context("certificate dir has no name")?;
    std::fs::create_dir_all(parent).with_context(|| format!("creating {}", parent.display()))?;
    // Runs queue here, so only one at a time generates or publishes; released on drop.
    let lock_path = dir.with_extension("lock");
    let lock = OpenOptions::new()
        .create(true)
        .write(true)
        .truncate(false)
        .open(&lock_path)
        .with_context(|| format!("opening {}", lock_path.display()))?;
    match lock.try_lock() {
        Ok(()) => {}
        Err(std::fs::TryLockError::WouldBlock) => {
            eprintln!("Waiting for another omnidev to finish creating the localhost certificate…");
            lock.lock()
                .with_context(|| format!("locking {}", lock_path.display()))?;
        }
        Err(std::fs::TryLockError::Error(error)) => {
            return Err(error).with_context(|| format!("locking {}", lock_path.display()));
        }
    }
    // Reuse only a pair Vite can serve: the cert matches the key and has a day to spare, so it
    // never expires mid-session. Anything else (corrupt, swapped, expiring) is regenerated.
    let stdout_of = |args: &[&str], file: &Path| {
        Command::new(openssl)
            .args(args)
            .arg(file)
            .output()
            .ok()
            .filter(|output| output.status.success())
            .map(|output| output.stdout)
    };
    if cert.exists() || key.exists() {
        let cert_key = stdout_of(&["x509", "-noout", "-pubkey", "-in"], &cert);
        let usable = cert_key.is_some()
            && cert_key == stdout_of(&["pkey", "-pubout", "-in"], &key)
            && stdout_of(&["x509", "-noout", "-checkend", "86400", "-in"], &cert).is_some();
        if usable {
            restrict_permissions(dir, &key)?;
            return Ok((cert, key));
        }
        eprintln!(
            "Replacing the incomplete, mismatched or expiring certificate in {}",
            dir.display()
        );
    }

    // Each attempt gets its own dir, so an openssl orphaned by a killed omnidev writes only
    // there and never into a pair a later run publishes. Under the lock, leftovers are stale.
    let staging_prefix = format!("{}.staging-", name.to_string_lossy());
    for entry in std::fs::read_dir(parent)
        .with_context(|| format!("reading {}", parent.display()))?
        .flatten()
    {
        if entry
            .file_name()
            .to_string_lossy()
            .starts_with(&staging_prefix)
        {
            let _ = std::fs::remove_dir_all(entry.path());
        }
    }
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap_or_default()
        .as_nanos();
    let staging = parent.join(format!("{staging_prefix}{}-{nanos}", std::process::id()));
    std::fs::DirBuilder::new()
        .mode(0o700)
        .create(&staging)
        .with_context(|| format!("creating {}", staging.display()))?;
    let output = Command::new(openssl)
        .args([
            "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "825",
        ])
        .args(["-subj", "/CN=localhost"])
        .args(["-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1"])
        // macOS rejects even trusted server certs valid over 825 days or without this usage.
        .args(["-addext", "extendedKeyUsage=serverAuth"])
        .arg("-keyout")
        .arg(staging.join("key.pem"))
        .arg("-out")
        .arg(staging.join("cert.pem"))
        .output();
    if !matches!(&output, Ok(output) if output.status.success()) {
        let _ = std::fs::remove_dir_all(&staging);
        return Err(match output {
            Ok(output) => anyhow!(
                "openssl could not create a localhost certificate:\n{}",
                String::from_utf8_lossy(&output.stderr)
            ),
            Err(error) => anyhow::Error::new(error)
                .context("running openssl to create a localhost certificate"),
        });
    }

    std::fs::DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(dir)
        .with_context(|| format!("creating {}", dir.display()))?;
    restrict_permissions(dir, &staging.join("key.pem"))?;
    // Drop any old cert first, so an interruption below leaves no cert rather than a stale one.
    match std::fs::remove_file(&cert) {
        Err(error) if error.kind() != std::io::ErrorKind::NotFound => {
            return Err(error).with_context(|| format!("removing {}", cert.display()));
        }
        _ => {}
    }
    for (from, to) in [
        (staging.join("key.pem"), &key),
        (staging.join("cert.pem"), &cert),
    ] {
        std::fs::rename(&from, to).with_context(|| format!("saving {}", to.display()))?;
    }
    let _ = std::fs::remove_dir(&staging);
    eprintln!(
        "Created a self-signed localhost certificate in {}",
        dir.display()
    );
    Ok((cert, key))
}

/// Owner-only access to the private key and its dir, whatever openssl, the umask or a
/// user-supplied pair left behind.
fn restrict_permissions(dir: &Path, key: &Path) -> Result<()> {
    for (path, mode) in [(dir, 0o700), (key, 0o600)] {
        std::fs::set_permissions(path, std::fs::Permissions::from_mode(mode))
            .with_context(|| format!("restricting {}", path.display()))?;
    }
    Ok(())
}

/// Accept only what the dev proxy uses, so no credentials or typos land in the
/// history file: http(s), a host, an optional path and an optional `?o=<org-id>`.
fn check_url(url: &str) -> Result<()> {
    let rest = url
        .strip_prefix("https://")
        .or_else(|| url.strip_prefix("http://"));
    let valid = rest.is_some_and(|rest| {
        let (before_query, query) = rest.split_once('?').unwrap_or((rest, ""));
        let host = before_query.split('/').next().unwrap_or_default();
        let digits = |text: &str| !text.is_empty() && text.bytes().all(|b| b.is_ascii_digit());
        // `name[:port]`, where only a bracketed IPv6 name may itself contain ':'.
        let host_ok = match host.rsplit_once(':') {
            Some((name, port)) if digits(port) => !name.is_empty(),
            _ => {
                !host.is_empty()
                    && (!host.contains(':') || (host.starts_with('[') && host.ends_with(']')))
            }
        };
        let org_selector = query.strip_prefix("o=").is_some_and(digits);
        host_ok
            && !host.contains('@')
            && (query.is_empty() || org_selector)
            && !rest.contains('#')
            && !rest.chars().any(|c| c.is_whitespace() || c.is_control())
    });
    if !valid {
        // Not echoed: a rejected URL may hold credentials.
        bail!("server URL must look like http(s)://host[:port][/path][?o=<org-id>], without credentials");
    }
    Ok(())
}

/// Most recent first, each URL once; reusing a URL moves it to the front.
fn remember(recent: &mut Vec<Server>, server: Server) {
    recent.retain(|known| known.url != server.url);
    recent.insert(0, server);
    recent.truncate(MAX_RECENT);
}

fn load_recent(path: &Path) -> Vec<Server> {
    std::fs::read_to_string(path)
        .ok()
        .and_then(|text| serde_json::from_str(&text).ok())
        .unwrap_or_default()
}

fn save_recent(path: &Path, recent: &[Server]) -> Result<()> {
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent)
            .with_context(|| format!("creating {}", parent.display()))?;
    }
    let text = serde_json::to_string_pretty(recent)?;
    // Write then rename, so an interrupted or concurrent run never leaves a partial file.
    let temporary = path.with_extension(format!("{}.tmp", std::process::id()));
    std::fs::write(&temporary, text).with_context(|| format!("writing {}", temporary.display()))?;
    std::fs::rename(&temporary, path).with_context(|| format!("replacing {}", path.display()))
}

fn label(server: &Server) -> String {
    match &server.databricks_profile {
        Some(profile) => format!("{}  (profile {profile})", server.url),
        None => server.url.clone(),
    }
}

/// URL of a recent server or of a new one typed in; `None` when cancelled.
fn pick(recent: &[Server]) -> Result<Option<String>> {
    if !std::io::stdin().is_terminal() || !std::io::stderr().is_terminal() {
        bail!("no terminal for the server picker; pass --server <URL>");
    }
    if recent.is_empty() {
        return prompt_url();
    }
    let mut rows: Vec<String> = recent.iter().map(label).collect();
    rows.push(NEW_URL_ROW.into());
    match select(&rows)? {
        Some(index) if index < recent.len() => Ok(Some(recent[index].url.clone())),
        Some(_) => prompt_url(),
        None => Ok(None),
    }
}

/// Line prompt for a new server; an empty answer cancels.
fn prompt_url() -> Result<Option<String>> {
    eprint!("Server URL (Databricks workspaces: keep ?o=<org-id>): ");
    std::io::stderr().flush()?;
    let mut line = String::new();
    std::io::stdin().read_line(&mut line)?;
    let url = line.trim();
    Ok((!url.is_empty()).then(|| url.to_string()))
}

/// Leaves raw mode on drop, so a panic or early return can't strand the terminal.
struct RawMode;

impl Drop for RawMode {
    fn drop(&mut self) {
        let _ = terminal::disable_raw_mode();
    }
}

/// Arrow-key list drawn inline on stderr; erased once a row is chosen.
fn select(rows: &[String]) -> Result<Option<usize>> {
    // Lines are truncated so none wraps, which keeps the MoveUp redraw exact.
    let width = match terminal::size() {
        Ok((columns, _)) if columns > 0 => usize::from(columns),
        _ => 80,
    } - 1;
    let lines = u16::try_from(rows.len() + 1).unwrap_or(u16::MAX);
    // stderr is unbuffered, so queued erases reach the terminal without a flush.
    let mut out = std::io::stderr();
    terminal::enable_raw_mode()?;
    let _raw_mode = RawMode;
    let mut selected = 0;
    loop {
        draw(&mut out, rows, selected, width)?;
        let key = loop {
            if let Event::Key(key) = event::read()? {
                if key.kind == KeyEventKind::Press {
                    break key;
                }
            }
        };
        queue!(out, MoveUp(lines), Clear(ClearType::FromCursorDown))?;
        match key.code {
            KeyCode::Up | KeyCode::Char('k') => {
                selected = selected.checked_sub(1).unwrap_or(rows.len() - 1)
            }
            KeyCode::Down | KeyCode::Char('j') | KeyCode::Tab => {
                selected = (selected + 1) % rows.len()
            }
            KeyCode::Enter => return Ok(Some(selected)),
            KeyCode::Esc | KeyCode::Char('q') => return Ok(None),
            KeyCode::Char('c') if key.modifiers.contains(KeyModifiers::CONTROL) => return Ok(None),
            _ => {}
        }
    }
}

fn draw(out: &mut impl Write, rows: &[String], selected: usize, width: usize) -> Result<()> {
    let fit = |text: String| text.chars().take(width).collect::<String>();
    write!(out, "{}\r\n", fit(PICKER_TITLE.into()))?;
    for (index, row) in rows.iter().enumerate() {
        let marker = if index == selected { '>' } else { ' ' };
        write!(out, "{}\r\n", fit(format!("{marker} {row}")))?;
    }
    Ok(out.flush()?)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn server(url: &str, profile: Option<&str>) -> Server {
        Server {
            url: url.into(),
            databricks_profile: profile.map(Into::into),
        }
    }

    #[test]
    fn remember_moves_a_reused_url_to_the_front_and_caps_the_list() {
        let mut recent: Vec<Server> = (0..MAX_RECENT)
            .map(|index| server(&format!("https://{index}.example.com"), None))
            .collect();

        remember(&mut recent, server("https://3.example.com", Some("dev")));
        assert_eq!(recent.len(), MAX_RECENT);
        assert_eq!(recent[0], server("https://3.example.com", Some("dev")));
        assert_eq!(
            recent
                .iter()
                .filter(|known| known.url == "https://3.example.com")
                .count(),
            1
        );

        remember(&mut recent, server("https://new.example.com", None));
        assert_eq!(recent.len(), MAX_RECENT);
        assert_eq!(recent[0].url, "https://new.example.com");
        assert_eq!(recent[MAX_RECENT - 1].url, "https://8.example.com");
    }

    #[test]
    fn recent_servers_round_trip_and_tolerate_missing_or_corrupt_files() {
        let dir = std::env::temp_dir().join(format!(
            "omnidev-recent-servers-test-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let path = dir.join("omnidev/recent-servers.json");
        assert!(load_recent(&path).is_empty());

        let recent = vec![
            server("https://a.example.com/?o=1", Some("dev")),
            server("http://localhost:6767", None),
        ];
        save_recent(&path, &recent).unwrap();
        assert_eq!(load_recent(&path), recent);

        std::fs::write(&path, "not json").unwrap();
        assert!(load_recent(&path).is_empty());
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn pnpm_gives_build_and_preview_the_server_env_without_a_static_token() {
        let command = pnpm(
            Path::new("/web"),
            &server("https://a.example.com/?o=1", None),
            &["run", "build"],
        );
        let envs: Vec<_> = command.get_envs().collect();
        assert!(envs.contains(&(
            "OMNIGENT_URL".as_ref(),
            Some("https://a.example.com/?o=1".as_ref())
        )));
        assert!(envs.contains(&("OMNIGENT_AUTH_TOKEN".as_ref(), None)));
        assert!(envs.contains(&("OMNIGENT_DATABRICKS_PROFILE".as_ref(), None)));
        assert!(envs.contains(&("OMNIGENT_DEV_TLS_CERT".as_ref(), None)));
        assert!(envs.contains(&("OMNIGENT_DEV_TLS_KEY".as_ref(), None)));
    }

    /// A fresh dir under the system temp dir, unique to this test run.
    fn unique_temp_dir(label: &str) -> PathBuf {
        std::env::temp_dir().join(format!(
            "omnidev-{label}-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ))
    }

    fn openssl(args: &[&str]) -> String {
        String::from_utf8(Command::new("openssl").args(args).output().unwrap().stdout).unwrap()
    }

    /// Fails unless `key` is a private key and `cert` is a certificate for it.
    fn assert_matching_pair(cert: &Path, key: &Path) {
        let public_key = openssl(&["pkey", "-pubout", "-in", key.to_str().unwrap()]);
        assert!(public_key.contains("BEGIN PUBLIC KEY"));
        assert_eq!(
            openssl(&["x509", "-noout", "-pubkey", "-in", cert.to_str().unwrap()]),
            public_key
        );
    }

    /// Entries in `root` other than the cert dir and its lock file.
    fn leftovers(root: &Path) -> Vec<String> {
        let mut names: Vec<String> = std::fs::read_dir(root)
            .unwrap()
            .map(|entry| entry.unwrap().file_name().to_string_lossy().into_owned())
            .filter(|name| name != "dev-tls" && name != "dev-tls.lock")
            .collect();
        names.sort();
        names
    }

    #[test]
    fn dev_tls_files_creates_reuses_and_repairs_a_localhost_certificate() {
        let root = unique_temp_dir("dev-tls-test");
        let dir = root.join("dev-tls");
        let (cert, key) = dev_tls_files(&dir, "openssl").unwrap();
        assert_eq!(
            std::fs::metadata(&dir).unwrap().permissions().mode() & 0o777,
            0o700
        );
        assert_eq!(
            std::fs::metadata(&key).unwrap().permissions().mode() & 0o777,
            0o600
        );
        let extensions = openssl(&[
            "x509",
            "-noout",
            "-ext",
            "subjectAltName,extendedKeyUsage",
            "-in",
            cert.to_str().unwrap(),
        ]);
        assert!(extensions.contains("DNS:localhost, IP Address:127.0.0.1"));
        assert!(extensions.contains("TLS Web Server Authentication"));
        // Within macOS's 825-day limit for trusted server certs.
        let expires_within = |days: u32| {
            !Command::new("openssl")
                .args([
                    "x509",
                    "-noout",
                    "-checkend",
                    &(days * 86400).to_string(),
                    "-in",
                ])
                .arg(&cert)
                .status()
                .unwrap()
                .success()
        };
        assert!(expires_within(826) && !expires_within(824));
        assert_matching_pair(&cert, &key);
        assert!(leftovers(&root).is_empty());

        // A second run reuses the files, so the browser's certificate exception survives restarts.
        let created = std::fs::read(&cert).unwrap();
        dev_tls_files(&dir, "openssl").unwrap();
        assert_eq!(std::fs::read(&cert).unwrap(), created);

        // An incomplete pair is replaced instead of blocking every later run.
        std::fs::remove_file(&key).unwrap();
        dev_tls_files(&dir, "openssl").unwrap();
        assert_ne!(std::fs::read(&cert).unwrap(), created);
        assert_matching_pair(&cert, &key);
        assert!(leftovers(&root).is_empty());

        // A pair that expires within a day is renewed.
        let expiring = Command::new("openssl")
            .args([
                "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
            ])
            .args(["-subj", "/CN=localhost", "-keyout"])
            .arg(&key)
            .arg("-out")
            .arg(&cert)
            .output()
            .unwrap();
        assert!(expiring.status.success());
        let expiring_cert = std::fs::read(&cert).unwrap();
        dev_tls_files(&dir, "openssl").unwrap();
        assert_ne!(std::fs::read(&cert).unwrap(), expiring_cert);
        assert!(!expires_within(824));
        assert_matching_pair(&cert, &key);

        // A corrupt key, or a valid key that isn't the cert's, is replaced with a fresh pair.
        let other_key = root.join("other-key.pem");
        let generated = Command::new("openssl")
            .args(["genpkey", "-algorithm", "RSA", "-out"])
            .arg(&other_key)
            .output()
            .unwrap();
        assert!(generated.status.success());
        for replacement in [b"not a key".to_vec(), std::fs::read(&other_key).unwrap()] {
            let before = std::fs::read(&cert).unwrap();
            std::fs::write(&key, replacement).unwrap();
            dev_tls_files(&dir, "openssl").unwrap();
            assert_ne!(std::fs::read(&cert).unwrap(), before);
            assert_matching_pair(&cert, &key);
        }
        std::fs::remove_file(other_key).unwrap();

        // A usable pair, e.g. one swapped in by hand, is kept but made owner-only.
        let kept = std::fs::read(&cert).unwrap();
        std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(0o755)).unwrap();
        std::fs::set_permissions(&key, std::fs::Permissions::from_mode(0o644)).unwrap();
        dev_tls_files(&dir, "openssl").unwrap();
        assert_eq!(std::fs::read(&cert).unwrap(), kept);
        let mode = |path: &Path| std::fs::metadata(path).unwrap().permissions().mode() & 0o777;
        assert_eq!((mode(&dir), mode(&key)), (0o700, 0o600));
        assert!(leftovers(&root).is_empty());
        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn dev_tls_files_waits_for_the_lock_and_keeps_the_winners_pair() {
        let root = unique_temp_dir("dev-tls-lock-test");
        let dir = root.join("dev-tls");
        let (cert, key) = dev_tls_files(&dir, "openssl").unwrap();
        let (winner_cert, winner_key) =
            (std::fs::read(&cert).unwrap(), std::fs::read(&key).unwrap());
        // Play the run that holds the lock: the cache is incomplete when the waiter arrives,
        // and complete again by the time the lock is released.
        std::fs::remove_file(&key).unwrap();
        let lock = std::fs::File::create(dir.with_extension("lock")).unwrap();
        lock.lock().unwrap();
        let (done_tx, done_rx) = std::sync::mpsc::channel();
        std::thread::spawn({
            let dir = dir.clone();
            move || {
                done_tx
                    .send(dev_tls_files(&dir, "openssl").map(|_| ()))
                    .unwrap()
            }
        });
        // Without the lock the waiter would see the incomplete cache now and regenerate.
        assert!(matches!(
            done_rx.recv_timeout(std::time::Duration::from_millis(300)),
            Err(std::sync::mpsc::RecvTimeoutError::Timeout)
        ));
        std::fs::write(&key, &winner_key).unwrap();
        drop(lock);
        done_rx
            .recv_timeout(std::time::Duration::from_secs(30))
            .expect("the waiter never finished after the lock was released")
            .unwrap();
        // The waiter checked completeness under the lock, so it reused the pair untouched.
        assert_eq!(std::fs::read(&cert).unwrap(), winner_cert);
        assert_eq!(std::fs::read(&key).unwrap(), winner_key);
        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn an_orphaned_openssl_cannot_corrupt_a_later_published_pair() {
        let root = unique_temp_dir("dev-tls-orphan-test");
        let dir = root.join("dev-tls");
        std::fs::create_dir_all(&root).unwrap();
        let (started, go, done) = (root.join("started"), root.join("go"), root.join("done"));
        // Stands in for an openssl whose omnidev was killed: it fails the run, but a detached
        // child keeps going and writes to its -keyout path later.
        let fake = root.join("fake-openssl");
        std::fs::write(
            &fake,
            format!(
                "#!/bin/sh\n\
                 : > '{started}'\n\
                 while [ $# -gt 0 ]; do [ \"$1\" = -keyout ] && key=$2; shift; done\n\
                 (i=0; while [ ! -e '{go}' ] && [ $i -lt 200 ]; do sleep 0.05; i=$((i+1)); done; \
                 [ -e '{go}' ] || exit 0; printf orphan > \"$key\" 2>/dev/null; \
                 touch '{done}') >/dev/null 2>&1 &\n\
                 exit 1\n",
                started = started.display(),
                go = go.display(),
                done = done.display()
            ),
        )
        .unwrap();
        std::fs::set_permissions(&fake, std::fs::Permissions::from_mode(0o755)).unwrap();

        // Running a just-written script fails with "Text file busy" while another test
        // thread's fork still holds it open, so retry until the fake has actually run.
        for _ in 0..50 {
            assert!(dev_tls_files(&dir, fake.to_str().unwrap()).is_err());
            if started.exists() {
                break;
            }
            std::thread::sleep(std::time::Duration::from_millis(20));
        }
        assert!(started.exists(), "the fake openssl never ran");
        let (cert, key) = dev_tls_files(&dir, "openssl").unwrap();
        std::fs::write(&go, "").unwrap();
        for _ in 0..200 {
            if done.exists() {
                break;
            }
            std::thread::sleep(std::time::Duration::from_millis(50));
        }
        assert!(done.exists(), "the orphan never ran");

        assert_matching_pair(&cert, &key);
        assert_eq!(leftovers(&root), ["done", "fake-openssl", "go", "started"]);
        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn check_url_accepts_only_what_the_dev_proxy_uses() {
        for good in [
            "https://a.example.com/?o=1",
            "https://a.example.com/custom/mount",
            "http://localhost:6767",
            "http://[::1]:6767/",
            "http://[::1]",
        ] {
            assert!(check_url(good).is_ok(), "{good:?} should be accepted");
        }
        for bad in [
            "",
            "a.example.com",
            "ftp://a.example.com",
            "https://",
            "https:///path",
            "https://:443",
            "https://a.example.com:invalid",
            "https://a.example.com:",
            "https://a.example.com /",
            "https://user:secret@a.example.com",
            "https://a.example.com/?token=secret",
            "https://a.example.com/?o=1&token=secret",
            "https://a.example.com/?o=abc",
            "https://a.example.com/#token=secret",
        ] {
            assert!(check_url(bad).is_err(), "{bad:?} should be rejected");
        }
    }
}
