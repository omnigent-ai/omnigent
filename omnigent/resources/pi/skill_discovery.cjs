// Discover enabled Pi host skills using the installed Pi package's own offline loaders.
const fs = require("node:fs");
const path = require("node:path");
const { pathToFileURL } = require("node:url");

const MAX_CONTENT_BYTES = 256 * 1024;
const MAX_READ_BYTES = MAX_CONTENT_BYTES + 64 * 1024;
const FALSEY_FLAGS = new Set(["false", "no", "0", "off"]);

function isFalseyFlag(value) {
  if (value === false) {
    return true;
  }
  if (typeof value === "string") {
    return FALSEY_FLAGS.has(value.trim().toLowerCase());
  }
  return false;
}

function mapSkillPath(resource) {
  if (
    !resource ||
    typeof resource.path !== "string" ||
    !resource.metadata ||
    (resource.metadata.source !== "auto" && resource.metadata.origin !== "package")
  ) {
    return resource?.path;
  }
  try {
    if (!fs.statSync(resource.path).isDirectory()) {
      return resource.path;
    }
  } catch {
    return resource.path;
  }
  const skillFile = path.join(resource.path, "SKILL.md");
  return fs.existsSync(skillFile) ? skillFile : resource.path;
}

function trimToUtf8Bytes(text, maxBytes) {
  const buf = Buffer.from(text, "utf8");
  if (buf.length <= maxBytes) {
    return text;
  }
  // Step back from any split multi-byte UTF-8 sequence.
  let end = maxBytes;
  while (end > 0 && (buf[end] & 0xc0) === 0x80) {
    end -= 1;
  }
  return buf.subarray(0, end).toString("utf8");
}

function readSkillFile(filePath, parseFrontmatter, stripFrontmatter) {
  if (typeof filePath !== "string" || !filePath) {
    return { ok: false, content: "", userInvocable: true };
  }
  try {
    const fd = fs.openSync(filePath, fs.constants.O_RDONLY);
    try {
      const stat = fs.fstatSync(fd);
      if (!stat.isFile()) {
        return { ok: false, content: "", userInvocable: true };
      }
      const cap = Math.min(stat.size, MAX_READ_BYTES);
      const buffer = Buffer.alloc(cap);
      const bytesRead = fs.readSync(fd, buffer, 0, cap, 0);
      const raw = buffer.subarray(0, bytesRead).toString("utf8");

      let frontmatter = {};
      let body = "";
      if (typeof parseFrontmatter === "function") {
        const parsed = parseFrontmatter(raw);
        if (parsed && typeof parsed.frontmatter === "object" && parsed.frontmatter !== null) {
          frontmatter = parsed.frontmatter;
        }
        body = typeof parsed?.body === "string" ? parsed.body.trim() : "";
      } else if (typeof stripFrontmatter === "function") {
        body = stripFrontmatter(raw).trim();
      } else {
        body = raw.replace(/^---\r?\n[\s\S]*?\r?\n---\r?\n?/, "").trim();
      }

      const userInvocable = !isFalseyFlag(frontmatter["user-invocable"]);
      // Keep slightly over MAX_CONTENT_BYTES so callers can detect truncation accurately.
      const bounded = trimToUtf8Bytes(body, MAX_CONTENT_BYTES + 16);
      return { ok: true, content: bounded, userInvocable };
    } finally {
      fs.closeSync(fd);
    }
  } catch {
    return { ok: false, content: "", userInvocable: true };
  }
}

async function loadPiModules(distDir) {
  const settingsMod = path.join(distDir, "core", "settings-manager.js");
  const pkgMgrMod = path.join(distDir, "core", "package-manager.js");
  const skillsMod = path.join(distDir, "core", "skills.js");
  const frontmatterMod = path.join(distDir, "utils", "frontmatter.js");
  const indexMod = path.join(distDir, "index.js");

  if (fs.existsSync(settingsMod) && fs.existsSync(pkgMgrMod) && fs.existsSync(skillsMod)) {
    const [sm, pm, sk, fm] = await Promise.all([
      import(pathToFileURL(settingsMod).href),
      import(pathToFileURL(pkgMgrMod).href),
      import(pathToFileURL(skillsMod).href),
      fs.existsSync(frontmatterMod)
        ? import(pathToFileURL(frontmatterMod).href).catch(() => ({}))
        : Promise.resolve({}),
    ]);
    return {
      SettingsManager: sm.SettingsManager,
      DefaultPackageManager: pm.DefaultPackageManager,
      loadSkills: sk.loadSkills,
      parseFrontmatter: fm.parseFrontmatter,
      stripFrontmatter: fm.stripFrontmatter,
    };
  }

  if (fs.existsSync(indexMod)) {
    const mod = await import(pathToFileURL(indexMod).href);
    return {
      SettingsManager: mod.SettingsManager,
      DefaultPackageManager: mod.DefaultPackageManager,
      loadSkills: mod.loadSkills,
      parseFrontmatter: mod.parseFrontmatter,
      stripFrontmatter: mod.stripFrontmatter,
    };
  }

  throw new Error("Pi package does not expose skill discovery modules");
}

function collectWarnings(settingsErrors, diagnostics, unreadSkillCount) {
  const warnings = [];
  const seen = new Set();
  const addWarning = (message) => {
    if (!seen.has(message)) {
      seen.add(message);
      warnings.push(message);
    }
  };

  for (const err of settingsErrors ?? []) {
    const scope = err?.scope === "project" ? "project" : "global";
    addWarning(`Pi ${scope} settings could not be read`);
  }

  let skillLoadErrors = 0;
  for (const diag of diagnostics ?? []) {
    if (!diag || diag.type === "collision") {
      continue;
    }
    const msg = typeof diag.message === "string" ? diag.message.toLowerCase() : "";
    if (
      msg.includes("failed to read") ||
      msg.includes("failed to parse") ||
      msg.includes("does not exist")
    ) {
      skillLoadErrors += 1;
    }
  }
  if (skillLoadErrors > 0 || unreadSkillCount > 0) {
    addWarning("one or more Pi skill sources could not be read");
  }
  return warnings;
}

async function main() {
  const distDir = process.argv[2];
  if (!distDir) {
    throw new Error("missing Pi dist directory");
  }
  const { cwd, agentDir } = JSON.parse(fs.readFileSync(0, "utf8"));
  const {
    SettingsManager,
    DefaultPackageManager,
    loadSkills,
    parseFrontmatter,
    stripFrontmatter,
  } = await loadPiModules(distDir);
  if (
    typeof SettingsManager?.create !== "function" ||
    typeof DefaultPackageManager !== "function" ||
    typeof loadSkills !== "function"
  ) {
    throw new Error(
      "Pi package does not expose SettingsManager, DefaultPackageManager, and loadSkills",
    );
  }

  const settingsManager = SettingsManager.create(cwd, agentDir);
  const settingsErrors =
    typeof settingsManager.drainErrors === "function" ? settingsManager.drainErrors() : [];
  const manager = new DefaultPackageManager({ cwd, agentDir, settingsManager });
  const resolved = await manager.resolve(async () => "skip");
  const skillPaths = (resolved?.skills ?? [])
    .filter((resource) => resource && resource.enabled)
    .map((resource) => mapSkillPath(resource))
    .filter((p) => typeof p === "string" && p.length > 0);

  const loaded = loadSkills({
    cwd,
    agentDir,
    skillPaths,
    includeDefaults: false,
  });

  let unreadSkillCount = 0;
  const skills = [];
  for (const skill of loaded?.skills ?? []) {
    const fileResult = readSkillFile(skill.filePath, parseFrontmatter, stripFrontmatter);
    if (!fileResult.ok) {
      unreadSkillCount += 1;
      continue;
    }
    skills.push({
      name: skill.name,
      description: skill.description,
      filePath: skill.filePath,
      baseDir: skill.baseDir,
      content: fileResult.content,
      userInvocable: fileResult.userInvocable,
    });
  }

  const warnings = collectWarnings(settingsErrors, loaded?.diagnostics, unreadSkillCount);
  process.stdout.write(JSON.stringify({ skills, warnings }));
}

main().catch((error) => {
  process.stderr.write(`${error instanceof Error ? error.message : String(error)}\n`);
  process.exitCode = 1;
});
