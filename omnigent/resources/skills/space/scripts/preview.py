#!/usr/bin/env python3
"""Render a space page locally, before publishing it, and check how it behaves.

The page is built into the same frame the app uses: the same Content Security Policy, the same
sandbox (`allow-scripts` only), the design kit's stylesheet and the SDK's bootstrap. The SDK is
the real `window.omnigent` runtime. Its host side is `fake_host.js`, which answers the calls
from in-memory records seeded from a JSON file. Headless Chromium runs the page through
Python Playwright.

Usage (from any directory):

    python3 preview.py PAGE.html [--seed SEED.json] [--steps STEPS.json] [--out DIR]
        [--scheme light,dark] [--width 1440,390] [--height 900] [--latency-ms N]
        [--fail METHOD:CODE[:COUNT]] [--read-only] [--browser PATH]
        [--allow-console-errors] [--skip-sandbox-check]

It writes DIR/report.json and one PNG per scheme and width. The exit status is 0 only when every
step expectation, the sandbox check and the error checks pass.

Requirements: Python 3.9+, Python Playwright (`python3 -m pip install playwright`), and a
Chromium build (`python3 -m playwright install chromium`), or an installed Chrome passed with
`--browser`. Nothing is installed automatically.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import secrets
import sys
import time
from pathlib import Path
from typing import Any

PREVIEW_DIR = Path(__file__).resolve().parent
SKILL_DIR = PREVIEW_DIR.parent
# Loaded by file path, as setup.py does: `python3 -I` leaves the script's directory off sys.path.
_ASSETS_SPEC = importlib.util.spec_from_file_location(
    "space_preview_assets", PREVIEW_DIR / "preview_assets.py"
)
assert _ASSETS_SPEC is not None and _ASSETS_SPEC.loader is not None
_assets_module = importlib.util.module_from_spec(_ASSETS_SPEC)
# Keep the skill directory free of __pycache__, which would ship with the skill.
_previous_dont_write_bytecode = sys.dont_write_bytecode
sys.dont_write_bytecode = True
try:
    _ASSETS_SPEC.loader.exec_module(_assets_module)
finally:
    sys.dont_write_bytecode = _previous_dont_write_bytecode
GENERATED_FILE_NAMES = _assets_module.GENERATED_FILE_NAMES
render_assets = _assets_module.render_assets

FRAME_ID = "space"
EXAMPLE_PAGE = SKILL_DIR / "references" / "example-page.html"
FAILING_REPORT_CATEGORIES = ("script_error", "policy_blocked", "leaving")
# Chrome's wording for the probe's refused fetch and storage access; matched anywhere in a message.
EXPECTED_SANDBOX_REFUSALS = (
    "Refused to connect",
    "Fetch API cannot load",
    "violates the following Content Security Policy directive: \"connect-src 'none'\"",
    "Failed to fetch",
    "Access is denied",
)
BROWSER_UNAVAILABLE = "Chromium is not available to Playwright"
CHECK_FRAME_SCRIPT = """async () => {
  const result = { origin: location.origin };
  try {
    await fetch('__PROBE_URL__');
    result.fetch = 'ok';
  } catch (error) {
    result.fetch = 'rejected:' + error.name;
  }
  try {
    window.localStorage.setItem('preview', '1');
    result.localStorage = 'ok';
  } catch (error) {
    result.localStorage = 'threw:' + error.name;
  }
  return result;
}"""
MEASURE_FRAME_SCRIPT = """() => {
  const root = document.documentElement;
  const body = document.body;
  return {
    height: Math.max(root.scrollHeight, body ? body.scrollHeight : 0),
    overflowX: root.scrollWidth - root.clientWidth,
  };
}"""


class PreviewError(Exception):
    """A setup problem the caller should see as a message, not a traceback."""


class BrowserUnavailable(Exception):
    """Chromium could not be launched; the only failure that exits with the install hint."""


def unexpected_console_errors(messages: list[str], probe_token: str) -> list[str]:
    """The console errors that are not the sandbox probe's own refusals.

    The probe's request URL carries ``probe_token``, so only a refusal that names that URL is
    exempt. An application failure, even one with the same wording, is counted.
    """
    return [
        text
        for text in messages
        if not (
            probe_token in text and any(phrase in text for phrase in EXPECTED_SANDBOX_REFUSALS)
        )
    ]


def unexpected_reports(
    reports: list[dict[str, Any]], window_start: int, window_end: int
) -> list[dict[str, Any]]:
    """The failing frame reports, excluding the one connect-src refusal the probe produced.

    The probe makes one fetch, so it produces at most one connect-src report, and that report
    falls inside ``[window_start, window_end)``. Only the first such report is exempt; any other
    connect-src report, in the window or outside it, counts.
    """
    probe_index = next(
        (
            index
            for index in range(window_start, min(window_end, len(reports)))
            if reports[index].get("category") == "policy_blocked"
            and reports[index].get("detail") == "connect-src"
        ),
        None,
    )
    return [
        report
        for index, report in enumerate(reports)
        if report.get("category") in FAILING_REPORT_CATEGORIES and index != probe_index
    ]


def resolve_assets() -> dict[str, str]:
    """The generated SDK files: the copies in an installed wheel, or rendered from a checkout.

    A checkout has no copies, so they are rendered in memory from ``web/src/spaces`` and nothing is
    written into the source tree.
    """
    if all((PREVIEW_DIR / name).is_file() for name in GENERATED_FILE_NAMES):
        return {name: (PREVIEW_DIR / name).read_text() for name in GENERATED_FILE_NAMES}
    # In a checkout the skill is at <repo>/omnigent/resources/skills/space.
    checkout_root = SKILL_DIR.parents[3] if len(SKILL_DIR.parents) > 3 else SKILL_DIR
    spaces_web = checkout_root / "web" / "src" / "spaces"
    if not (spaces_web / "sdk" / "omnigentSdkRuntimeSource.ts").is_file():
        raise PreviewError(
            "This install has no space preview assets: sdk_runtime.js, design_kit.css and "
            "frame_contract.json are generated from the web app's sources when the package is "
            "built, and this build did not have them. Use a source checkout or a wheel built "
            "from one."
        )
    return render_assets(spaces_web)


def effective_seed(seed: dict[str, Any], read_only: bool) -> dict[str, Any]:
    """The seed with its effective permissions. The context and the stand-in host both use it.

    Missing flags take the defaults; ``--read-only`` withdraws the record writes.
    """
    permissions = {"writeData": True, "writeOwnData": True, "publish": False}
    permissions.update(seed.get("permissions", {}))
    if read_only:
        permissions["writeData"] = False
        permissions["writeOwnData"] = False
    return {**seed, "permissions": permissions}


def build_context(seed: dict[str, Any], scheme: str, palette: dict[str, Any]) -> dict:
    """The SDK's init context. ``seed`` must already be the effective seed."""
    permissions = seed["permissions"]
    return {
        "protocol": 1,
        "app": seed.get("app", {"id": "preview-app", "name": "Preview"}),
        "revisionId": "preview-revision",
        "viewer": seed.get("viewer", {"id": "viewer-preview", "displayName": "Preview Viewer"}),
        "capabilities": seed.get("capabilities", ["data.read", "data.write"]),
        "permissions": permissions,
        "colorScheme": scheme,
        "preview": False,
        "ticketsAvailable": seed.get("ticketsAvailable", "tickets" in seed),
        "ticketProjectsAvailable": seed.get("ticketProjectsAvailable", False),
        "hidden": seed.get("hidden", False),
        "theme": {"colorScheme": scheme, "tokens": palette[scheme]},
    }


def frame_document(html: str, assets: dict[str, str], nonce: str) -> str:
    """The frame's document, built as the app's buildSpaceFrameDocument does."""
    contract = json.loads(assets["frame_contract.json"])
    doctype_match = re.match(r"\s*<!doctype[^>]*>", html, re.IGNORECASE)
    doctype = doctype_match.group(0).strip() if doctype_match else "<!DOCTYPE html>"
    body = html[doctype_match.end() :] if doctype_match else html
    policy = contract["contentSecurityPolicy"].replace('"', "&quot;")
    config = dict(contract["bootstrapConfig"], frameId=FRAME_ID, nonce=nonce)
    runtime = assets["sdk_runtime.js"]
    # Same inline-JSON escaping as the app: `<` cannot close the script element.
    config_json = json.dumps(config).replace("<", "\\u003c")
    kit = assets["design_kit.css"]
    return (
        f'{doctype}<meta http-equiv="Content-Security-Policy" content="{policy}">'
        '<meta http-equiv="x-dns-prefetch-control" content="off">'
        f'<style id="omni-kit">{kit}</style><style id="omni-theme"></style>'
        f"<script>{runtime}({config_json});</script>\n{body}"
    )


def host_page(host_policy: str) -> str:
    """The parent document: it carries the app's policy, so the space cannot navigate its frame."""
    fake_host = (PREVIEW_DIR / "fake_host.js").read_text()
    return (
        '<!DOCTYPE html><html><head><meta charset="utf-8"><title>Local space preview</title>'
        f'<meta http-equiv="Content-Security-Policy" content="{host_policy}">'
        "<style>html,body{margin:0;padding:0}</style></head>"
        f"<body><script>{fake_host}</script></body></html>"
    )


LOCAL_URL_PREFIXES = ("about:", "data:", "blob:")
PROBE_REPORT_TIMEOUT_MS = 3000
SCREENSHOT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")


def apply_host_settings(page: Any, settings: dict[str, Any], pin: dict[str, bool]) -> None:
    """Applies one ``host`` step. An explicit ``height`` stays until ``"auto"`` is requested again.

    ``release`` delivers held answers and resumes normal replies; ``"keep-holding"`` delivers them
    but keeps the hold on for later requests.
    """
    settings = dict(settings)
    if "failures" in settings:
        settings["failures"] = checked_failures(settings["failures"])
    release = settings.pop("release", False)
    if "height" in settings:
        if settings["height"] == "auto":
            pin["height"] = False
            settings.pop("height")
        elif isinstance(settings["height"], (int, float)) and not isinstance(
            settings["height"], bool
        ):
            pin["height"] = True
        else:
            raise PreviewError(
                f'height is a number of pixels or "auto", got {settings["height"]!r}'
            )
    if settings:
        page.evaluate("s => window.OmnigentPreviewHost.configure(s)", settings)
    if release:
        keep = release == "keep-holding"
        page.evaluate("keep => window.OmnigentPreviewHost.release({ keepHolding: keep })", keep)


def probe_report_arrived(reports: list[dict[str, Any]], window_start: int) -> bool:
    """Whether the probe's own connect-src refusal is among the reports since ``window_start``."""
    return any(
        report.get("category") == "policy_blocked" and report.get("detail") == "connect-src"
        for report in reports[window_start:]
    )


def checked_failures(rules: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Failure rules with a positive count; zero or negative would be silently one failure."""
    for rule in rules:
        if not isinstance(rule.get("count", 1), int) or rule.get("count", 1) < 1:
            raise PreviewError(
                f"a failure rule's count must be at least 1, got {rule.get('count')!r}"
            )
    return rules


def parse_failures(values: list[str]) -> list[dict[str, Any]]:
    failures = []
    for value in values:
        parts = value.split(":")
        if len(parts) not in (2, 3):
            raise PreviewError(f"--fail expects METHOD:CODE[:COUNT], got {value!r}")
        count = 1
        if len(parts) == 3:
            try:
                count = int(parts[2])
            except ValueError as error:
                raise PreviewError(
                    f"--fail COUNT must be a whole number, got {parts[2]!r}"
                ) from error
        rule = {"method": parts[0], "code": parts[1], "count": count}
        failures.append(rule)
    return checked_failures(failures)


class Check:
    """One named expectation, with its result for the report."""

    def __init__(self, name: str, ok: bool, detail: str = "") -> None:
        self.name = name
        self.ok = ok
        self.detail = detail

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "ok": self.ok, "detail": self.detail}


def poll_bounds(value: dict[str, Any], default_interval_ms: int) -> tuple[int, int]:
    """The timeout and interval of a polling step; each must be a positive whole number."""
    timeout_ms = value.get("timeout_ms", 6000)
    interval_ms = value.get("interval_ms", default_interval_ms)
    for name, number in (("timeout_ms", timeout_ms), ("interval_ms", interval_ms)):
        if isinstance(number, bool) or not isinstance(number, int) or number < 1:
            raise PreviewError(
                f"{name} must be a positive whole number of milliseconds, got {number!r}"
            )
    return timeout_ms, interval_ms


def wait_until(
    read: Any,
    satisfied: Any,
    wait: Any,
    timeout_ms: int,
    interval_ms: int,
    clock: Any = time.monotonic,
) -> Any:
    """Reads until ``satisfied`` holds or the deadline passes; returns the last reading.

    The deadline is on ``clock``, so it bounds the wait however long each read takes.
    """
    if interval_ms < 1:
        raise PreviewError(f"interval_ms must be a positive whole number, got {interval_ms!r}")
    deadline = clock() + timeout_ms / 1000
    while True:
        value = read()
        if satisfied(value) or clock() >= deadline:
            return value
        wait(interval_ms)


def wait_for_text(
    read: Any,
    wait: Any,
    timeout_ms: int,
    interval_ms: int,
    contains: str,
    clock: Any = time.monotonic,
) -> str:
    """Returns the first text that contains ``contains``, or the last text read at timeout.

    Reads are spaced out: back-to-back evaluations in the frame stalled its own timers, so a watch
    never saw the action finish. Returning on the first match lets a transient state (such as
    "Pending") satisfy the expectation even when a later state replaces it.
    """
    return wait_until(read, lambda text: contains in text, wait, timeout_ms, interval_ms, clock)


def read_text(frame: Any, selector: str) -> str:
    """The first matching element's text, read inside the frame (no locator waits)."""
    return frame.evaluate(
        "selector => { const el = document.querySelector(selector);"
        " return el ? el.textContent : ''; }",
        selector,
    )


def run_step(step: dict[str, Any], index: int, page: Any, frame: Any, ctx: dict) -> list[Check]:
    """Runs one step from the steps file; returns the checks it made (none for actions)."""
    kind = next(iter(step))
    value = step[kind]
    checks: list[Check] = []
    if kind == "click":
        frame.locator(value).click()
    elif kind == "fill":
        frame.locator(value["selector"]).fill(value["text"])
    elif kind == "press":
        frame.locator(value["selector"]).press(value["key"])
    elif kind == "wait_ms":
        page.wait_for_timeout(int(value))
    elif kind == "expect_text":
        timeout_ms, interval_ms = poll_bounds(value, 1000)
        text = wait_for_text(
            lambda: read_text(frame, value["selector"]),
            page.wait_for_timeout,
            timeout_ms,
            interval_ms,
            value["contains"],
            clock=ctx.get("clock", time.monotonic),
        )
        ok = value["contains"] in text
        checks.append(Check(f"step {index}: text in {value['selector']}", ok, text[:200]))
    elif kind == "expect_count":
        # Polls like expect_text: a list that a watch fills after the first read passes once full.
        low, high = value.get("min", 0), value.get("max", 10**9)
        timeout_ms, interval_ms = poll_bounds(value, 250)
        count = wait_until(
            lambda: frame.evaluate(
                "selector => document.querySelectorAll(selector).length", value["selector"]
            ),
            lambda current: low <= current <= high,
            page.wait_for_timeout,
            timeout_ms,
            interval_ms,
            clock=ctx.get("clock", time.monotonic),
        )
        ok = low <= count <= high
        checks.append(Check(f"step {index}: count of {value['selector']}", ok, str(count)))
    elif kind == "expect_enabled":
        exists = frame.evaluate(
            "selector => document.querySelector(selector) !== null", value["selector"]
        )
        if not exists:
            checks.append(
                Check(f"step {index}: control {value['selector']} exists", False, "absent")
            )
        else:
            disabled = frame.evaluate(
                "selector => document.querySelector(selector).disabled", value["selector"]
            )
            checks.append(
                Check(
                    f"step {index}: enabled {value['selector']}",
                    (not disabled) == value["enabled"],
                    "disabled" if disabled else "enabled",
                )
            )
    elif kind == "host":
        ctx["host_eval"](value)
    elif kind == "theme":
        scheme = value
        ctx["host_eval"]({"theme": {"colorScheme": scheme, "tokens": ctx["palette"][scheme]}})
    elif kind == "screenshot":
        if not SCREENSHOT_NAME.fullmatch(str(value)):
            checks.append(
                Check(f"step {index}: screenshot name", False, "a plain name, letters and digits")
            )
            return checks
        path = ctx["out"] / f"{ctx['label']}-{value}.png"
        ctx["sync_height"]()
        page.screenshot(path=str(path), full_page=True)
        ctx["shots"].append(str(path))
    elif kind == "evaluate":
        ctx["evaluated"].append({"step": index, "value": frame.evaluate(value)})
    else:
        checks.append(Check(f"step {index}: unknown step {kind!r}", False))
    return checks


def run_combination(
    playwright: Any,
    args: argparse.Namespace,
    html: str,
    seed: dict[str, Any],
    steps: list[dict[str, Any]],
    palette: dict[str, Any],
    assets: dict[str, str],
    scheme: str,
    width: int,
    out: Path,
) -> dict[str, Any]:
    label = f"{scheme}-{width}"
    nonce = secrets.token_hex(16)
    contract = json.loads(assets["frame_contract.json"])
    effective = effective_seed(seed, args.read_only)
    context = build_context(effective, scheme, palette)
    srcdoc = frame_document(html, assets, nonce)
    try:
        browser = playwright.chromium.launch(headless=True, executable_path=args.browser or None)
    except Exception as error:  # any launch failure means no usable Chromium
        message = str(error).splitlines()[0] if str(error) else type(error).__name__
        raise BrowserUnavailable(message) from error
    result: dict[str, Any] = {"label": label, "scheme": scheme, "width": width, "checks": []}
    try:
        browser_context = browser.new_context(
            viewport={"width": width, "height": args.height}, color_scheme=scheme
        )
        # Defense in depth: the parent policy stops the space's navigation, and this aborts any
        # request that would still leave the machine. Each attempt is recorded and fails the run.
        egress_attempts: list[str] = []
        probe_attempts: list[str] = []
        probing = {"active": False}

        def guard(route: Any, request: Any) -> None:
            if request.url.startswith(LOCAL_URL_PREFIXES):
                route.continue_()
                return
            attempt = f"{request.resource_type}: {request.url[:200]}"
            # The sandbox probe's own fetch is the refusal under test; it is checked separately.
            (probe_attempts if probing["active"] else egress_attempts).append(attempt)
            route.abort()

        browser_context.route("**/*", guard)
        page = browser_context.new_page()
        console_errors: list[str] = []
        page_errors: list[str] = []
        navigation_attempts: list[str] = []
        page.on(
            "console",
            lambda message: (
                console_errors.append(message.text) if message.type == "error" else None
            ),
        )
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        page.on(
            "framenavigated",
            lambda frame: (
                navigation_attempts.append(frame.url[:200])
                if frame.parent_frame is not None
                and not frame.url.startswith(("about:", "data:", "blob:"))
                else None
            ),
        )
        page.set_content(host_page(contract["hostContentSecurityPolicy"]))
        # Faults and latency first: the frame's first call after connect() must see them.
        page.evaluate(
            "settings => window.OmnigentPreviewHost.configure(settings)",
            {"latencyMs": args.latency_ms, "failures": args.failures},
        )
        page.evaluate(
            "options => window.OmnigentPreviewHost.mount(options)",
            {
                "contract": contract,
                "frameId": FRAME_ID,
                "nonce": nonce,
                "srcdoc": srcdoc,
                "context": context,
                "seed": effective,
            },
        )
        connected = False
        try:
            page.wait_for_function("() => window.OmnigentPreviewHost.connected()", timeout=15000)
            connected = True
        except Exception:  # noqa: BLE001 - reported below as a failed check
            pass
        result["checks"].append(Check("the frame's SDK connected", connected).as_dict())
        if not connected:
            result["reports"] = page.evaluate("() => window.OmnigentPreviewHost.reports()")
            result["console_errors"] = console_errors
            result["page_errors"] = page_errors
            return result

        frame_page = next(item for item in page.frames if item is not page.main_frame)

        pin = {"height": False}

        def sync_height() -> None:
            if pin["height"]:
                return  # an explicit host height stays until the step asks for "auto"
            measured = frame_page.evaluate(MEASURE_FRAME_SCRIPT)
            page.evaluate(
                "height => window.OmnigentPreviewHost.configure({height})",
                max(measured["height"], args.height),
            )

        def host_eval(settings: dict[str, Any]) -> None:
            apply_host_settings(page, settings, pin)

        shots: list[str] = []
        evaluated: list[dict[str, Any]] = []
        ctx = {
            "out": out,
            "label": label,
            "shots": shots,
            "evaluated": evaluated,
            "host_eval": host_eval,
            "palette": palette,
            "sync_height": sync_height,
        }
        checks: list[Check] = []
        try:
            sync_height()
            for index, step in enumerate(steps):
                if frame_page.is_detached():
                    # A space that navigated its frame away has no frame left to read or drive.
                    checks.append(
                        Check(
                            f"step {index}: the space frame is still attached",
                            False,
                            "the space navigated its frame away",
                        )
                    )
                    break
                try:
                    checks.extend(run_step(step, index, page, frame_page, ctx))
                except Exception as error:  # noqa: BLE001 - one failed step is one failed check
                    checks.append(
                        Check(f"step {index}: {next(iter(step))}", False, str(error)[:300])
                    )
                try:
                    sync_height()
                except Exception as error:  # noqa: BLE001 - the space navigated during the step
                    checks.append(
                        Check(
                            f"step {index}: the space frame stayed readable",
                            False,
                            f"{type(error).__name__}: {str(error)[:200]}",
                        )
                    )
                    break
            # Measured on the state that is captured, after every step. A frame that navigated
            # away cannot be measured; that is a failed check, not an error that ends the run.
            overflow = None
            try:
                sync_height()
                overflow = frame_page.evaluate(MEASURE_FRAME_SCRIPT)
            except Exception as error:  # noqa: BLE001 - reported as the check's detail
                checks.append(
                    Check(
                        "the captured state could be measured",
                        False,
                        f"{type(error).__name__}: {str(error)[:200]}",
                    )
                )
            if overflow is not None:
                result["horizontal_overflow_px"] = overflow["overflowX"]
                checks.append(
                    Check(
                        "no horizontal overflow in the captured state",
                        overflow["overflowX"] <= 0,
                        f"{overflow['overflowX']}px",
                    )
                )
            page.screenshot(path=str(out / f"{label}.png"), full_page=True)
            shots.insert(0, str(out / f"{label}.png"))

            # The probe's own request carries this token, so only its messages are exempt.
            probe_token = secrets.token_hex(8)
            probe_url = f"https://preview.invalid/ping?probe={probe_token}"
            window_start = len(page.evaluate("() => window.OmnigentPreviewHost.reports()"))
            probe = None
            probe_ran = False
            if not args.skip_sandbox_check and overflow is not None:
                probing["active"] = True
                probe_ran = True
                try:
                    probe = frame_page.evaluate(
                        CHECK_FRAME_SCRIPT.replace("__PROBE_URL__", probe_url)
                    )
                except Exception as error:  # noqa: BLE001 - reported as the check's detail
                    checks.append(
                        Check(
                            "the sandbox probe ran",
                            False,
                            f"{type(error).__name__}: {str(error)[:200]}",
                        )
                    )
                finally:
                    probing["active"] = False
            if probe is not None:
                result["sandbox_probe"] = probe
                checks.append(
                    Check("frame origin is opaque", probe["origin"] == "null", probe["origin"])
                )
                checks.append(
                    Check(
                        # The CSP or the request guard refuses it; both reject with TypeError.
                        "fetch is refused with a TypeError",
                        probe["fetch"] == "rejected:TypeError",
                        probe["fetch"],
                    )
                )
                checks.append(
                    Check(
                        "localStorage throws a SecurityError in the sandbox",
                        probe["localStorage"] == "threw:SecurityError",
                        probe["localStorage"],
                    )
                )

            # The probe's own report arrives asynchronously: wait for it, up to a bound.
            reports_final = page.evaluate("() => window.OmnigentPreviewHost.reports()")
            if probe_ran:
                deadline = time.monotonic() + PROBE_REPORT_TIMEOUT_MS / 1000
                while not probe_report_arrived(reports_final, window_start):
                    if time.monotonic() >= deadline:
                        break
                    page.wait_for_timeout(50)
                    reports_final = page.evaluate("() => window.OmnigentPreviewHost.reports()")
            window_end = len(reports_final) if probe_ran else window_start
            result["reports"] = reports_final
            result["navigations"] = page.evaluate("() => window.OmnigentPreviewHost.navigations()")
            result["calls"] = page.evaluate("() => window.OmnigentPreviewHost.log()")
            result["received"] = page.evaluate("() => window.OmnigentPreviewHost.received()")
            result["records_at_end"] = page.evaluate("() => window.OmnigentPreviewHost.state()")
            result["evaluated"] = evaluated
            result["screenshots"] = shots
            result["page_errors"] = page_errors
            result["console_errors"] = list(console_errors)
            result["blocked_requests"] = egress_attempts
            result["probe_requests"] = probe_attempts
            result["navigation_attempts"] = navigation_attempts
            unexpected_console = unexpected_console_errors(console_errors, probe_token)
            result["console_errors_after_probe"] = unexpected_console
            report_errors = unexpected_reports(reports_final, window_start, window_end)
            checks.append(
                Check(
                    "no frame script errors, CSP violations or navigation reports",
                    not report_errors,
                    json.dumps(report_errors)[:300],
                )
            )
            checks.append(
                Check(
                    "no outbound requests from the preview",
                    not egress_attempts,
                    "; ".join(egress_attempts)[:300],
                )
            )
            checks.append(
                Check(
                    "the space did not navigate its frame",
                    not navigation_attempts,
                    "; ".join(navigation_attempts)[:300],
                )
            )
            checks.append(
                Check("no uncaught page errors", not page_errors, "; ".join(page_errors)[:300])
            )
            if not args.allow_console_errors:
                checks.append(
                    Check(
                        "no console errors",
                        not unexpected_console,
                        "; ".join(unexpected_console)[:300],
                    )
                )
        except Exception as error:  # noqa: BLE001 - the rendering failed; keep what ran
            checks.append(
                Check(
                    "the rendering finished without an error",
                    False,
                    f"{type(error).__name__}: {error}"[:300],
                )
            )
        finally:
            result["checks"].extend(check.as_dict() for check in checks)
        return result
    finally:
        browser.close()


def read_input(path: Path, label: str) -> str:
    """A text input; a missing or unreadable file is a setup error with its path named."""
    try:
        return path.read_text()
    except OSError as error:
        raise PreviewError(
            f"cannot read the {label} file {path}: {error.strerror or error}"
        ) from error


def read_json_input(path: Path, label: str) -> Any:
    try:
        return json.loads(read_input(path, label))
    except json.JSONDecodeError as error:
        raise PreviewError(f"the {label} file {path} is not valid JSON: {error}") from error


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("page", type=Path, help="the page's HTML (a revision's html)")
    parser.add_argument(
        "--seed", type=Path, help="JSON seed: viewer, collections, actions, permissions"
    )
    parser.add_argument("--steps", type=Path, help="JSON list of steps to run in each rendering")
    parser.add_argument("--out", type=Path, default=Path("space-preview"), help="output directory")
    parser.add_argument("--scheme", default="light,dark", help="comma-separated: light, dark")
    parser.add_argument("--width", default="1440", help="comma-separated viewport widths in px")
    parser.add_argument("--height", type=int, default=900, help="viewport height in px")
    parser.add_argument("--latency-ms", type=int, default=0, help="delay every host answer")
    parser.add_argument(
        "--fail", action="append", default=[], help="METHOD:CODE[:COUNT] answer failures"
    )
    parser.add_argument(
        "--read-only", action="store_true", help="the viewer may not change records"
    )
    parser.add_argument("--browser", help="path to an installed Chrome or Chromium executable")
    parser.add_argument("--allow-console-errors", action="store_true")
    parser.add_argument("--skip-sandbox-check", action="store_true")
    args = parser.parse_args(argv)

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print(
            "This preview needs Python Playwright and a Chromium build. Install them yourself:\n"
            "  python3 -m pip install playwright\n"
            "  python3 -m playwright install chromium\n"
            "or pass --browser PATH to an installed Chrome. The preview did not run.",
            file=sys.stderr,
        )
        return 2

    html = read_input(args.page, "page")
    seed = read_json_input(args.seed, "seed") if args.seed else {}
    steps = read_json_input(args.steps, "steps") if args.steps else []
    palette = json.loads((PREVIEW_DIR / "palette.json").read_text())
    palette.pop("_note", None)
    try:
        assets = resolve_assets()
    except PreviewError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    schemes = [item.strip() for item in args.scheme.split(",") if item.strip()]
    try:
        widths = [int(item) for item in args.width.split(",") if item.strip()]
    except ValueError as error:
        raise PreviewError(
            f"--width takes comma-separated whole numbers, got {args.width!r}"
        ) from error
    for scheme in schemes:
        if scheme not in ("light", "dark"):
            raise PreviewError(f"--scheme takes light or dark, got {scheme!r}")
    # Parsed once, before the matrix and before Playwright: a bad rule is one setup error.
    args.failures = parse_failures(args.fail)
    if not schemes or not widths:
        # An empty matrix would run no renderings and still report success; refuse it up front.
        raise PreviewError("--scheme and --width each need at least one value")
    args.out.mkdir(parents=True, exist_ok=True)

    results: list[dict[str, Any]] = []
    unavailable: BrowserUnavailable | None = None
    try:
        with sync_playwright() as playwright:
            for scheme in schemes:
                for width in widths:
                    try:
                        results.append(
                            run_combination(
                                playwright,
                                args,
                                html,
                                seed,
                                steps,
                                palette,
                                assets,
                                scheme,
                                width,
                                args.out,
                            )
                        )
                    except BrowserUnavailable:
                        raise
                    except Exception as error:  # noqa: BLE001 - the rendering failed; the run goes on
                        results.append(
                            {
                                "label": f"{scheme}-{width}",
                                "scheme": scheme,
                                "width": width,
                                "checks": [
                                    Check(
                                        "the rendering finished without an error",
                                        False,
                                        f"{type(error).__name__}: {str(error)[:300]}",
                                    ).as_dict()
                                ],
                            }
                        )
    except BrowserUnavailable as error:
        unavailable = error

    failed = [
        f"{result['label']}: {check['name']} ({check['detail']})"
        for result in results
        for check in result["checks"]
        if not check["ok"]
    ]
    report = {"page": str(args.page), "results": results, "failed_checks": failed}
    (args.out / "report.json").write_text(json.dumps(report, indent=2))
    if unavailable is not None:
        print(
            f"{BROWSER_UNAVAILABLE}: {unavailable}\n"
            "Install Chromium with `python3 -m playwright install chromium`,"
            " or pass --browser PATH.",
            file=sys.stderr,
        )
        return 2
    for result in results:
        print(
            f"{result['label']}: {len(result['checks'])} checks,"
            f" overflow {result.get('horizontal_overflow_px')}px"
        )
        for shot in result.get("screenshots", []):
            print("  screenshot", shot)
    for line in failed:
        print("FAILED", line)
    print("report", args.out / "report.json")
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except PreviewError as error:
        print(f"error: {error}", file=sys.stderr)
        sys.exit(2)
