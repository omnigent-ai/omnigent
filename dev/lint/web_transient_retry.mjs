#!/usr/bin/env node
/**
 * Flag web code that talks to the Omnigent server without the shared
 * transient-error retry, the canonical web helpers of the retry standard.
 *
 * Helpers are recognized by the module they come from, not by their names:
 * - Writes: `authenticatedFetch` (web/src/lib/identity) with a non-GET
 *   `method` must say `retryRateLimited`.
 * - Reads: TanStack Query options (from @tanstack/react-query) don't override
 *   `retry` or `retryDelay`, unless with a helper from web/src/lib/queryRetry.
 *   Mutations send once: their retry re-sends a write whatever it's built from.
 * - Sockets and streams: a module that opens a `WebSocket`, `EventSource` or
 *   `XMLHttpRequest` takes its wait from web/src/lib/throttleWindow (or
 *   web/src/lib/reconnectBackoff, which applies it).
 *
 * Prints a JSON list of `{path, line, kind, message}` for the files given.
 */
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";
import { fileURLToPath } from "node:url";

const require = createRequire(
  new URL("../../web/package.json", import.meta.url),
);
const ts = require("typescript");

export const RULE = "web-transient-retry";
const WEB_SRC = fileURLToPath(new URL("../../web/src/", import.meta.url));
const TANSTACK = "@tanstack/react-query";
const WRITE_HELPER = { module: "lib/identity", name: "authenticatedFetch" };
const QUERY_RETRY = "lib/queryRetry";
const WAIT_MODULES = new Set(["lib/throttleWindow", "lib/reconnectBackoff"]);
// The transport choke point: its XMLHttpRequest (upload progress) runs under authenticatedFetch.
const TRANSPORT_MODULES = new Set(["lib/host"]);
const OPTION_CALLS = new Set([
  "useQuery",
  "useSuspenseQuery",
  "useInfiniteQuery",
  "useSuspenseInfiniteQuery",
  "useQueries",
  "useSuspenseQueries",
  "useMutation",
  "queryOptions",
  "infiniteQueryOptions",
  "mutationOptions",
]);
const CLIENT_OPTION_METHODS = new Set([
  "fetchQuery",
  "prefetchQuery",
  "ensureQueryData",
  "fetchInfiniteQuery",
  "prefetchInfiniteQuery",
  "ensureInfiniteQueryData",
]);
const CLIENT_DEFAULT_METHODS = new Set([
  "setQueryDefaults",
  "setMutationDefaults",
]);
const OPENERS = new Set(["WebSocket", "EventSource", "XMLHttpRequest"]);
const SAFE_METHODS = new Set(["GET", "HEAD", "OPTIONS"]);
const DISABLE =
  /custom-lint:\s*disable(-next)?=([a-z0-9-]+(?:\s*,\s*[a-z0-9-]+)*)(.*)/s;

const MESSAGES = {
  write: (methods, helper) =>
    `${methods} through ${helper} doesn't say how it rides out a rate limit. ` +
    'Pass retryRateLimited: true, with replaces: "<entity>:<id>:<field>" where a newer write can supersede it ' +
    "(web/src/lib/identity.ts), or retryRateLimited: false where the caller retries 429s itself " +
    "(rateLimitedRetryAt in web/src/lib/rateLimitedRetry.ts).",
  replaces: (method) =>
    `A retried ${method} must name what it replaces (replaces: "<entity>:<id>:<field>"), so a newer ` +
    "write of the same thing supersedes a retry still waiting instead of being undone by it.",
  query: (key) =>
    `A per-query ${key} override bypasses the shared read policy, which honors Retry-After ` +
    "(APP_QUERY_DEFAULTS in web/src/lib/queryRetry.ts). Drop it, or build it from web/src/lib/queryRetry " +
    "(e.g. isRetryableRequestError, where a 4xx means there's nothing to retry).",
  mutation: (key) =>
    `A mutation ${key} re-sends a write without honoring Retry-After. ` +
    "Writes ride out a 429 in authenticatedFetch with retryRateLimited (web/src/lib/identity.ts).",
  socket: (name) =>
    `This module opens a ${name} without the shared rate-limit wait. Reconnect or retry after ` +
    "rateLimitWaitMs() / closeReasonRetryAfterMs() (web/src/lib/throttleWindow.ts), as " +
    "web/src/lib/sessionUpdatesSocket.ts does.",
  request: () =>
    "An XMLHttpRequest bypasses authenticatedFetch's rate-limit handling. Use authenticatedFetch " +
    "(web/src/lib/identity.ts), or wait rateLimitWaitMs() (web/src/lib/throttleWindow.ts) before retrying.",
  reason: () =>
    `An opt-out of ${RULE} needs a reason after "--", e.g. "// custom-lint: disable=${RULE} -- probe must fail fast".`,
};

/** Where an import specifier points, as a path under web/src without extension. */
function moduleOf(filename, specifier) {
  let resolved;
  if (specifier.startsWith("@/"))
    resolved = path.join(WEB_SRC, specifier.slice(2));
  else if (specifier.startsWith("."))
    resolved = path.resolve(path.dirname(path.resolve(filename)), specifier);
  else return specifier;
  return path
    .relative(WEB_SRC, resolved)
    .replace(/\.[cm]?[jt]sx?$/, "")
    .split(path.sep)
    .join("/");
}

const nameOf = (node) =>
  node &&
  (ts.isIdentifier(node) ||
    ts.isStringLiteralLike(node) ||
    ts.isPrivateIdentifier(node))
    ? node.text
    : undefined;

function propertyOf(object, name) {
  return object.properties.find((property) => nameOf(property.name) === name);
}

/** Whether a binding (an identifier or a destructuring pattern) declares `text`. */
function bindsName(name, text) {
  if (ts.isIdentifier(name)) return name.text === text;
  return name.elements.some(
    (element) =>
      !ts.isOmittedExpression(element) && bindsName(element.name, text),
  );
}

/**
 * How a name is bound at a use site, looked up through the enclosing scopes:
 * `undefined` when nothing in scope declares it (an import, or a global);
 * otherwise `{ init }`, with the object literal when it's a `const` holding one.
 * With `local`, the file's top-level statements aren't searched.
 */
function bindingOf(identifier, local = false) {
  const text = identifier.text;
  for (let scope = identifier.parent; scope; scope = scope.parent) {
    if (local && ts.isSourceFile(scope)) return undefined;
    if (
      ts.isFunctionLike(scope) &&
      scope.parameters?.some((parameter) => bindsName(parameter.name, text))
    )
      return {};
    const loop =
      (ts.isForStatement(scope) ||
        ts.isForOfStatement(scope) ||
        ts.isForInStatement(scope)) &&
      scope.initializer;
    if (
      loop &&
      ts.isVariableDeclarationList(loop) &&
      loop.declarations.some((declaration) => bindsName(declaration.name, text))
    )
      return {};
    if (
      ts.isCatchClause(scope) &&
      scope.variableDeclaration &&
      bindsName(scope.variableDeclaration.name, text)
    )
      return {};
    for (const statement of scope.statements ?? []) {
      if (ts.isVariableStatement(statement)) {
        const declaration = statement.declarationList.declarations.find(
          (candidate) => bindsName(candidate.name, text),
        );
        if (!declaration) continue;
        return statement.declarationList.flags & ts.NodeFlags.Const &&
          ts.isIdentifier(declaration.name) &&
          declaration.initializer &&
          ts.isObjectLiteralExpression(declaration.initializer)
          ? { init: declaration.initializer }
          : {};
      }
      if (
        (ts.isFunctionDeclaration(statement) ||
          ts.isClassDeclaration(statement) ||
          ts.isEnumDeclaration(statement)) &&
        statement.name?.text === text
      )
        return {};
    }
  }
  return undefined;
}

/** The object literal a `const` name holds at a use site; anything else is unresolved. */
const constObject = (identifier) => bindingOf(identifier)?.init;

/** The literal strings an expression can be, or undefined when it isn't only literals. */
function literals(node) {
  if (!node) return undefined;
  if (ts.isParenthesizedExpression(node)) return literals(node.expression);
  if (ts.isStringLiteralLike(node)) return [node.text];
  if (ts.isConditionalExpression(node)) {
    const whenTrue = literals(node.whenTrue);
    const whenFalse = literals(node.whenFalse);
    return whenTrue && whenFalse ? [...whenTrue, ...whenFalse] : undefined;
  }
  return undefined;
}

export function analyzeSource(filename, source) {
  const kind = /\.[cm]?[jt]sx$/.test(filename)
    ? ts.ScriptKind.TSX
    : ts.ScriptKind.TS;
  const file = ts.createSourceFile(
    filename,
    source,
    ts.ScriptTarget.Latest,
    true,
    kind,
  );
  if (file.parseDiagnostics.length) {
    const diagnostic = file.parseDiagnostics[0];
    const line =
      file.getLineAndCharacterOfPosition(diagnostic.start ?? 0).line + 1;
    throw new Error(
      `${filename}:${line}: ${ts.flattenDiagnosticMessageText(diagnostic.messageText, " ")}`,
    );
  }
  const self = moduleOf(filename, "./" + path.basename(filename));
  const findings = [];
  const lineOf = (node) =>
    file.getLineAndCharacterOfPosition(node.getStart(file)).line + 1;

  // Imports: local name -> {module, name}; namespace imports -> module.
  const modules = new Set();
  const imported = new Map();
  const namespaces = new Map();
  // Any import of TanStack, type-only included: a client typed as QueryClient still calls it.
  let usesTanstack = false;
  for (const statement of file.statements) {
    if (
      !ts.isImportDeclaration(statement) ||
      !ts.isStringLiteral(statement.moduleSpecifier)
    )
      continue;
    const module = moduleOf(filename, statement.moduleSpecifier.text);
    if (module === TANSTACK) usesTanstack = true;
    if (statement.importClause?.isTypeOnly) continue;
    modules.add(module);
    const bindings = statement.importClause?.namedBindings;
    if (bindings && ts.isNamedImports(bindings)) {
      for (const element of bindings.elements) {
        if (element.isTypeOnly) continue;
        imported.set(element.name.text, {
          module,
          name: (element.propertyName ?? element.name).text,
        });
      }
    } else if (bindings && ts.isNamespaceImport(bindings)) {
      namespaces.set(bindings.name.text, module);
    }
  }
  const helperOf = (node) => {
    if (!node) return undefined;
    // A parameter or local of the same name shadows the import.
    if (ts.isIdentifier(node))
      return bindingOf(node, true) ? undefined : imported.get(node.text);
    if (
      ts.isPropertyAccessExpression(node) &&
      ts.isIdentifier(node.expression) &&
      namespaces.has(node.expression.text) &&
      !bindingOf(node.expression, true)
    )
      return {
        module: namespaces.get(node.expression.text),
        name: node.name.text,
      };
    return undefined;
  };
  const usesModule = (node, module) => {
    let found = false;
    const visit = (child) => {
      if (found) return;
      if (helperOf(child)?.module === module) found = true;
      else ts.forEachChild(child, visit);
    };
    visit(node);
    return found;
  };

  // Comments: opt-outs by the line they apply to, and opt-outs missing a reason.
  const comments = new Map();
  const calls = [];
  const opens = [];
  (function index(node) {
    for (const position of [node.pos, node.end]) {
      for (const range of [
        ...(ts.getLeadingCommentRanges(source, position) ?? []),
        ...(ts.getTrailingCommentRanges(source, position) ?? []),
      ])
        comments.set(range.pos, range);
    }
    if (ts.isCallExpression(node)) calls.push(node);
    if (ts.isNewExpression(node)) opens.push(node);
    ts.forEachChild(node, index);
  })(file);
  const disabled = new Set();
  for (const range of comments.values()) {
    const text = source.slice(range.pos, range.end);
    const match = DISABLE.exec(text);
    if (
      !match?.[2]
        .split(",")
        .map((rule) => rule.trim())
        .includes(RULE)
    )
      continue;
    const line = file.getLineAndCharacterOfPosition(range.pos).line + 1;
    const reason = match[3]
      .replace(/\*\/\s*$/, "")
      .replace(/^\s*(--|:)?\s*/, "")
      .trim();
    if (!reason) {
      findings.push({
        path: filename,
        line,
        kind: "reason",
        message: MESSAGES.reason(),
      });
      continue;
    }
    disabled.add(line + (match[1] ? 1 : 0));
  }
  const report = (node, kind, message) => {
    const line = lineOf(node);
    if (!disabled.has(line))
      findings.push({ path: filename, line, kind, message });
  };
  const objectOf = (node) => {
    if (!node) return undefined;
    if (ts.isParenthesizedExpression(node)) return objectOf(node.expression);
    if (ts.isAsExpression(node) || ts.isSatisfiesExpression?.(node))
      return objectOf(node.expression);
    if (ts.isObjectLiteralExpression(node)) return node;
    if (ts.isIdentifier(node)) return constObject(node);
    return undefined;
  };

  // Writes that don't say retryRateLimited.
  for (const call of calls) {
    const helper = helperOf(call.expression);
    if (
      helper?.module !== WRITE_HELPER.module ||
      helper.name !== WRITE_HELPER.name
    )
      continue;
    const init = objectOf(call.arguments[1]);
    // Spread options may carry the method or the opt-in: only literal options are judged.
    if (!init || init.properties.some(ts.isSpreadAssignment)) continue;
    const method = propertyOf(init, "method");
    if (!method || !ts.isPropertyAssignment(method)) continue;
    const methods = literals(method.initializer)
      ?.map((value) => value.toUpperCase())
      .filter((value) => !SAFE_METHODS.has(value));
    if (!methods?.length) continue;
    const optIn = propertyOf(init, "retryRateLimited");
    if (optIn) {
      // A retried write that sets fields names what it replaces (the retry policy's writes rule).
      const setsFields = methods.filter(
        (value) => value === "PATCH" || value === "PUT",
      );
      if (
        setsFields.length &&
        ts.isPropertyAssignment(optIn) &&
        optIn.initializer.kind === ts.SyntaxKind.TrueKeyword &&
        !propertyOf(init, "replaces")
      )
        report(
          call,
          "replaces",
          MESSAGES.replaces([...new Set(setsFields)].join("/")),
        );
      continue;
    }
    report(
      call,
      "write",
      MESSAGES.write([...new Set(methods)].join("/"), helper.name),
    );
  }

  // TanStack Query options that override retry or retryDelay.
  const valueOf = (property) =>
    ts.isPropertyAssignment(property) ? property.initializer : property;
  // retry: false or 0 is a mutation's default: it sends once, so there's nothing to flag.
  const sendsOnce = (property) => {
    const value = property && valueOf(property);
    return (
      !property ||
      value.kind === ts.SyntaxKind.FalseKeyword ||
      (ts.isNumericLiteral(value) && Number(value.text) === 0)
    );
  };
  const checkOptions = (options, mutation) => {
    const object = objectOf(options);
    if (!object) return;
    if (mutation && sendsOnce(propertyOf(object, "retry"))) return;
    for (const key of ["retry", "retryDelay"]) {
      const property = propertyOf(object, key);
      if (!property) continue;
      const value = valueOf(property);
      if (!mutation && usesModule(value, QUERY_RETRY)) continue;
      report(
        property,
        mutation ? "mutation" : "query",
        (mutation ? MESSAGES.mutation : MESSAGES.query)(key),
      );
    }
  };
  const queriesOf = (options) => {
    const object = objectOf(options);
    const queries = object && propertyOf(object, "queries");
    if (!queries || !ts.isPropertyAssignment(queries)) return [];
    const list = queries.initializer;
    if (ts.isArrayLiteralExpression(list)) return [...list.elements];
    // queries: items.map((item) => ({ ... }))
    if (
      ts.isCallExpression(list) &&
      ts.isPropertyAccessExpression(list.expression) &&
      list.expression.name.text === "map"
    ) {
      const mapper = list.arguments[0];
      if (mapper && ts.isArrowFunction(mapper) && !ts.isBlock(mapper.body))
        return [mapper.body];
    }
    return [];
  };
  for (const call of calls) {
    const helper = helperOf(call.expression);
    if (helper?.module === TANSTACK && OPTION_CALLS.has(helper.name)) {
      if (helper.name === "useQueries" || helper.name === "useSuspenseQueries")
        for (const query of queriesOf(call.arguments[0]))
          checkOptions(query, false);
      else
        checkOptions(
          call.arguments[0],
          helper.name === "useMutation" || helper.name === "mutationOptions",
        );
    } else if (
      usesTanstack &&
      ts.isPropertyAccessExpression(call.expression) &&
      (CLIENT_OPTION_METHODS.has(call.expression.name.text) ||
        CLIENT_DEFAULT_METHODS.has(call.expression.name.text))
    ) {
      const method = call.expression.name.text;
      const options = CLIENT_DEFAULT_METHODS.has(method)
        ? call.arguments[1]
        : call.arguments[0];
      checkOptions(options, method === "setMutationDefaults");
    }
  }
  for (const node of opens) {
    const helper = helperOf(node.expression);
    if (helper?.module !== TANSTACK || helper.name !== "QueryClient") continue;
    const config = objectOf(node.arguments?.[0]);
    const defaults = config && propertyOf(config, "defaultOptions");
    const object =
      defaults && ts.isPropertyAssignment(defaults)
        ? objectOf(defaults.initializer)
        : undefined;
    if (!object) continue;
    for (const key of ["queries", "mutations"]) {
      const property = propertyOf(object, key);
      if (property && ts.isPropertyAssignment(property))
        checkOptions(property.initializer, key === "mutations");
    }
  }

  // Sockets, streams and raw requests in modules without the shared wait.
  const waits =
    WAIT_MODULES.has(self) ||
    TRANSPORT_MODULES.has(self) ||
    [...modules].some((module) => WAIT_MODULES.has(module));
  if (!waits) {
    for (const node of opens) {
      let name = nameOf(node.expression);
      if (
        !name &&
        ts.isPropertyAccessExpression(node.expression) &&
        ["window", "globalThis", "self"].includes(
          nameOf(node.expression.expression),
        )
      )
        name = node.expression.name.text;
      if (!OPENERS.has(name) || imported.has(name)) continue;
      report(
        node,
        name === "XMLHttpRequest" ? "request" : "socket",
        name === "XMLHttpRequest" ? MESSAGES.request() : MESSAGES.socket(name),
      );
    }
  }
  return findings.sort((a, b) => a.line - b.line);
}

if (
  process.argv[1] &&
  path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)
) {
  try {
    const findings = process.argv
      .slice(2)
      .flatMap((filename) =>
        analyzeSource(filename, readFileSync(filename, "utf8")),
      );
    process.stdout.write(`${JSON.stringify(findings)}\n`);
  } catch (error) {
    process.stderr.write(`${error.message}\n`);
    process.exitCode = 1;
  }
}
