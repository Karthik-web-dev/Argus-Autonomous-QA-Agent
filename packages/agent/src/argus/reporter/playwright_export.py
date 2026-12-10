"""Deterministic TypeScript Playwright test codegen and CI scaffold export."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from argus_contracts.models import (
    BugReport,
    Evidence,
    Finding,
    Spec,
    SpecClaim,
    Step,
    TestCase,
)

from argus.oracles.headers import (
    COOKIE_FLAGS,
    MISSING_HEADERS,
    MIXED_CONTENT,
    NOT_SESSION,
    SESSION_COOKIE,
)
from argus.spec.parser import claim_id as derive_claim_id

PlaywrightMode = Literal["pass", "repro"]

_TEMPLATES_DIR = Path(__file__).with_name("templates")
_DEFAULT_BASE_URL = "http://127.0.0.1:3100"
_PLAYWRIGHT_VERSION = "^1.63.0"

_DATA_PLACEHOLDER = re.compile(
    r"\{\{\s*(unique|token|email|username|display_name|whitespace)\s*\}\}",
    re.IGNORECASE,
)
_DATA_FIELD = {
    "unique": "testData.unique",
    "token": "testData.token",
    "email": "testData.email",
    "username": "testData.username",
    "display_name": "testData.displayName",
    "whitespace": "'   \\t  '",
}

_HTML_TAGS = (
    "a|article|aside|body|button|dialog|div|footer|form|h[1-6]|header|img|"
    "input|label|li|main|nav|ol|p|section|select|span|table|tbody|td|textarea|th|tr|ul"
)
_SELECTOR_SHAPE = re.compile(
    rf"^(role=|css=|text=|xpath=|//|[#.\[]|(?:{_HTML_TAGS})(?:[\[.#:]|$))",
    re.IGNORECASE,
)
_NTH_SUFFIX = re.compile(r"^(.*?)\s*>>\s*nth=(\d+)\s*$")
_ROLE_NAME = re.compile(r"^role=([\w-]+)(?:\[name=(.+)\])?$")
_EXPECTED_STATUS = re.compile(r"\b([45]\d\d)\b")
_NEGATIVE_EXPECTATION = re.compile(
    r"\b(invalid|reject(?:ed|ion)?|unauthori[sz]ed|forbidden|denied|must fail|should fail|not found)\b",
    re.IGNORECASE,
)
_HTTP_ACTUAL = re.compile(r"\breturned HTTP ([45]\d\d)\b", re.IGNORECASE)

_ARIA_ROLES = frozenset({
    "alert", "alertdialog", "application", "article", "banner", "blockquote",
    "button", "caption", "cell", "checkbox", "code", "columnheader", "combobox",
    "complementary", "contentinfo", "definition", "deletion", "dialog",
    "directory", "document", "emphasis", "feed", "figure", "form", "generic",
    "grid", "gridcell", "group", "heading", "img", "insertion", "link", "list",
    "listbox", "listitem", "log", "main", "marquee", "math", "menu", "menubar",
    "menuitem", "menuitemcheckbox", "menuitemradio", "meter", "navigation",
    "none", "note", "option", "paragraph", "presentation", "progressbar",
    "radio", "radiogroup", "region", "row", "rowgroup", "rowheader",
    "scrollbar", "search", "searchbox", "separator", "slider", "spinbutton",
    "status", "strong", "subscript", "superscript", "switch", "tab", "table",
    "tablist", "tabpanel", "term", "textbox", "time", "timer", "toolbar",
    "tooltip", "tree", "treegrid", "treeitem",
})

_BROWSER_DEVICES: dict[str, tuple[str, str]] = {
    "chromium": ("chromium", "Desktop Chrome"),
    "firefox": ("firefox", "Desktop Firefox"),
    "webkit": ("webkit", "Desktop Safari"),
}

_MUTATION_STEPS = frozenset({
    "assert_csrf_protected",
    "assert_keyboard_submit",
    "assert_empty_action_rejected",
    "assert_double_submit",
    "assert_refresh_mid_flow",
})
_CONSOLE_STEPS = frozenset({
    "assert_no_console_errors",
    "assert_no_new_console_errors",
})
_CONFIG_STEPS = frozenset({
    "set_viewport",
    "set_offline",
    "throttle_network",
})

ClaimInput = SpecClaim | tuple[str, str] | Mapping[str, Any]


@dataclass(frozen=True)
class ExportBundle:
    """Paths written for a standalone Playwright test suite."""

    root: Path
    generated_tests: tuple[Path, ...]
    repro_tests: tuple[Path, ...]
    playwright_config: Path
    package_json: Path
    workflow: Path

    @property
    def all_paths(self) -> list[Path]:
        return [
            *self.generated_tests,
            *self.repro_tests,
            self.playwright_config,
            self.package_json,
            self.workflow,
        ]


def _js(value: str) -> str:
    """Quote a value as a JavaScript string literal (JSON is valid JS)."""
    return json.dumps(value, ensure_ascii=False)


def _gh_string(value: str) -> str:
    """Quote a string literal for a GitHub Actions ``${{ ... }}`` expression."""
    return "'" + value.replace("'", "''") + "'"


def _comment_safe(value: str) -> str:
    """Sanitize untrusted text so it cannot break out of a JSDoc comment."""
    collapsed = re.sub(r"[\r\n]+", " ", value).strip()
    return collapsed.replace("*/", "* /")


def _write_lf(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(content)
    return path


def _load_template(name: str) -> str:
    return (_TEMPLATES_DIR / name).read_text(encoding="utf-8").replace("\r\n", "\n")


def _render_template(name: str, replacements: Mapping[str, str]) -> str:
    template = _load_template(name)
    if not replacements:
        return template
    pattern = re.compile("|".join(re.escape(key) for key in replacements))
    return pattern.sub(lambda match: replacements[match.group(0)], template)


def safe_test_filename(identifier: str) -> str:
    """Convert a test or bug ID into a safe, deterministic filename stem."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", (identifier or "").strip()).strip("._-")
    return cleaned or "test"


def _unique_stem(identifier: str, used: set[str]) -> str:
    base = safe_test_filename(identifier)
    if base not in used:
        used.add(base)
        return base
    digest = hashlib.sha256(identifier.encode("utf-8")).hexdigest()[:8]
    candidate = f"{base}-{digest}"
    counter = 2
    while candidate in used:
        candidate = f"{base}-{digest}-{counter}"
        counter += 1
    used.add(candidate)
    return candidate


def _uses_data_factory(steps: Sequence[Step]) -> bool:
    return any(
        _DATA_PLACEHOLDER.search(step.value or "") or _DATA_PLACEHOLDER.search(step.locator or "")
        for step in steps
    )


def _escape_template_literal(fragment: str) -> str:
    return (
        fragment
        .replace("\\", "\\\\")
        .replace("`", "\\`")
        .replace("${", "\\${")
    )


def _render_ts_string(raw: str) -> str:
    """Emit a TypeScript string or template literal expanding test-data placeholders."""
    matches = list(_DATA_PLACEHOLDER.finditer(raw))
    if not matches:
        return _js(raw)
    if len(matches) == 1 and matches[0].span() == (0, len(raw)):
        return _DATA_FIELD[matches[0].group(1).casefold()]
    parts: list[str] = ["`"]
    cursor = 0
    for match in matches:
        if match.start() > cursor:
            parts.append(_escape_template_literal(raw[cursor:match.start()]))
        parts.append("${" + _DATA_FIELD[match.group(1).casefold()] + "}")
        cursor = match.end()
    if cursor < len(raw):
        parts.append(_escape_template_literal(raw[cursor:]))
    parts.append("`")
    return "".join(parts)


def _parse_role_name(raw_name: str) -> str:
    if raw_name.startswith('"'):
        try:
            return str(json.loads(raw_name))
        except json.JSONDecodeError:
            pass
    if len(raw_name) >= 2 and raw_name.startswith("'") and raw_name.endswith("'"):
        return raw_name[1:-1]
    return raw_name


def _render_locator(
    expression: str,
    *,
    for_assert: bool = False,
    apply_first: bool = True,
) -> str:
    """Translate an Argus semantic locator into a TypeScript Playwright Locator."""
    expr = expression.strip()
    nth_match = _NTH_SUFFIX.match(expr)
    nth_index: int | None = None
    if nth_match:
        expr = nth_match.group(1).strip()
        nth_index = int(nth_match.group(2))

    role_match = _ROLE_NAME.fullmatch(expr)
    if role_match:
        role = role_match.group(1).casefold()
        raw_name = role_match.group(2)
        if role in _ARIA_ROLES:
            if raw_name is not None:
                name = _parse_role_name(raw_name)
                locator = f"page.getByRole({_js(role)}, {{ name: {_render_ts_string(name)}, exact: true }})"
            else:
                locator = f"page.getByRole({_js(role)})"
        else:
            locator = f"page.locator({_render_ts_string(expr)})"
    elif expr.startswith("label="):
        locator = f"page.getByLabel({_render_ts_string(expr[6:])})"
    elif expr.startswith("placeholder="):
        locator = f"page.getByPlaceholder({_render_ts_string(expr[12:])})"
    elif expr.startswith("text="):
        raw_text = expr[5:]
        if len(raw_text) >= 2 and raw_text[0] == raw_text[-1] and raw_text[0] in {"'", '"'}:
            raw_text = raw_text[1:-1]
        locator = f"page.getByText({_render_ts_string(raw_text)}, {{ exact: false }})"
    elif expr.startswith("css="):
        locator = f"page.locator({_render_ts_string(expr[4:])})"
    elif expr.startswith(("xpath=", "//")) or (" " not in expr and _SELECTOR_SHAPE.match(expr)):
        locator = f"page.locator({_render_ts_string(expr)})"
    elif for_assert:
        locator = f"page.getByText({_render_ts_string(expr)}, {{ exact: false }})"
    else:
        locator = f"page.getByRole(\"button\", {{ name: {_render_ts_string(expr)} }})"

    if nth_index is not None:
        return f"{locator}.nth({nth_index})"
    if apply_first:
        return f"{locator}.first()"
    return locator


def _extract_claim_pairs(
    claims: Sequence[ClaimInput] | Mapping[str, str] | None,
    spec: Spec | None,
) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    if spec is not None:
        pairs.extend((claim.id, claim.statement) for claim in spec.claims)
    if claims is None:
        return pairs
    if isinstance(claims, Mapping):
        for cid, text in claims.items():
            pairs.append((str(cid), str(text)))
        return pairs
    for item in claims:
        if isinstance(item, SpecClaim):
            pairs.append((item.id, item.statement))
        elif isinstance(item, tuple) and len(item) == 2:
            pairs.append((str(item[0]), str(item[1])))
        elif isinstance(item, Mapping):
            cid = str(item.get("id", "")).strip()
            text = str(item.get("statement") or item.get("text") or "").strip()
            if cid or text:
                pairs.append((cid or derive_claim_id(text), text))
        else:
            raise TypeError(f"Unsupported claim entry: {item!r}")
    return pairs


def _resolve_claims(
    *,
    claims: Sequence[ClaimInput] | Mapping[str, str] | None,
    spec: Spec | None,
    claim_ids: Sequence[str],
    claim_id: str | None,
    claim_text: str | None,
    test_id: str | None,
    expected: str | None,
    title: str | None,
) -> list[tuple[str, str]]:
    """Resolve non-empty ``(claim_id, claim_text)`` citations deterministically."""
    pairs = _extract_claim_pairs(claims, spec)
    claim_map: dict[str, str] = {}
    for cid, text in pairs:
        if cid and cid not in claim_map:
            claim_map[cid] = text

    explicit_ids = list(dict.fromkeys(cid.strip() for cid in claim_ids if cid and cid.strip()))
    if claim_id or claim_text:
        text = (claim_text or expected or title or "Referenced spec claim").strip()
        cid = (claim_id or derive_claim_id(text)).strip()
        claim_map.setdefault(cid, text)
        if cid not in explicit_ids:
            explicit_ids.append(cid)

    if not explicit_ids and spec is not None and test_id:
        explicit_ids = [claim.id for claim in spec.claims if test_id in claim.journey_ids]

    if explicit_ids:
        fallback = (expected or title or "Spec claim referenced by ID").strip()
        return [(cid, claim_map.get(cid) or fallback) for cid in explicit_ids]

    if pairs and claims is not None:
        deduped: dict[str, str] = {}
        for cid, text in pairs:
            resolved_text = (text or expected or title or "Referenced spec claim").strip()
            resolved_id = (cid or derive_claim_id(resolved_text)).strip()
            deduped.setdefault(resolved_id, resolved_text)
        if deduped:
            return list(deduped.items())

    fallback_text = (expected or title or "Reproducible browser step sequence").strip()
    return [(derive_claim_id(fallback_text), fallback_text)]


def _render_header(
    *,
    mode: PlaywrightMode,
    test_id: str | None,
    bug_id: str | None,
    journey: str | None,
    claims: Sequence[tuple[str, str]],
    expected: str | None,
    actual: str | None,
) -> str:
    lines = [
        "/**",
        " * Generated by Argus Playwright Export",
        f" * Mode: {mode}",
    ]
    if bug_id:
        lines.append(f" * Bug ID: {_comment_safe(bug_id)}")
    if test_id:
        lines.append(f" * Test ID: {_comment_safe(test_id)}")
    if journey:
        lines.append(f" * Journey: {_comment_safe(journey)}")
    lines.append(" * Spec Claims:")
    for cid, text in claims:
        lines.append(f" * - [{_comment_safe(cid)}] {_comment_safe(text)}")
    if expected:
        lines.append(f" * Expected: {_comment_safe(expected)}")
    if mode == "repro" and actual:
        lines.append(f" * Actual (buggy): {_comment_safe(actual)}")
    lines.append(" */")
    return "\n".join(lines) + "\n"


def _expected_http_codes(expected: str) -> tuple[set[int], set[int], bool]:
    declared = {int(code) for code in _EXPECTED_STATUS.findall(expected or "")}
    prefixes = {code // 100 for code in declared}
    allows_4xx = bool(_NEGATIVE_EXPECTATION.search(expected or ""))
    return declared, prefixes, allows_4xx


def _status_is_expected(expected: str, status: int) -> bool:
    declared, prefixes, allows_4xx = _expected_http_codes(expected)
    return status in declared or (status // 100) in prefixes or (allows_4xx and 400 <= status < 500)


def _infer_repro_checks(
    *,
    oracle_id: str | None,
    expected: str,
    actual: str,
    evidence: Evidence | None,
) -> tuple[bool, bool, bool]:
    """Return ``(check_http_4xx, check_server_5xx, check_console_errors)``."""
    check_http_4xx = oracle_id == "http-status"
    check_console = oracle_id == "console-error"

    if evidence is not None and evidence.failure_kind != "assertion":
        if any(
            event.status is not None
            and event.status >= 400
            and not _status_is_expected(expected, event.status)
            for event in evidence.network
        ):
            check_http_4xx = True
        if any(event.level == "error" for event in evidence.console) or any(
            event.failed for event in evidence.network
        ):
            check_console = True

    if oracle_id is None and _HTTP_ACTUAL.search(actual or ""):
        check_http_4xx = True

    check_server_5xx = not any(
        500 <= code < 600 for code in _expected_http_codes(expected)[0]
    ) and not (5 in _expected_http_codes(expected)[1])
    return check_http_4xx, check_server_5xx, check_console


def _security_repro(oracle_id: str | None) -> tuple[list[str], list[str]]:
    """``(setup, assertions)`` that fail while a HeadersOracle finding is still there."""
    if oracle_id == MISSING_HEADERS:
        setup = [
            "  page.on('response', (response) => {",
            "    const request = response.request();",
            "    if (!response.ok() || !request.isNavigationRequest() || request.frame() !== page.mainFrame()) return;",
            "    const headers = response.headers();",
            "    if (!/html/i.test(headers['content-type'] ?? '')) return;",
            "    const csp = headers['content-security-policy'] ?? '';",
            "    const ancestors = csp.split(/[;,\\n]/).map((part) => part.trim().toLowerCase().split(/\\s+/)).filter((words) => words[0] === 'frame-ancestors');",
            "    const framingLimited = ancestors.length",
            "      ? ancestors.some((words) => !words.some((word) => ['*', 'http:', 'https:'].includes(word)))",
            "      : /\\b(deny|sameorigin)\\b/i.test(headers['x-frame-options'] ?? '');",
            "    if (!csp && !headers['x-content-type-options']) argusSecurity.push(`${response.url()} has no CSP and no X-Content-Type-Options`);",
            "    if (!framingLimited) argusSecurity.push(`${response.url()} can be framed by any site`);",
            "  });",
        ]
        symptom = "missing security headers"
    elif oracle_id == COOKIE_FLAGS:
        setup = [
            "  const argusHeaderReads: Promise<void>[] = [];",
            "  page.on('response', (response) => {",
            "    argusHeaderReads.push(response.headersArray().then((headers) => {",
            "      for (const { name, value } of headers) {",
            "        if (name.toLowerCase() !== 'set-cookie') continue;",
            "        for (const line of value.split('\\n')) {",
            "          const cookie = line.split('=')[0].trim();",
            f"          if (!/{SESSION_COOKIE.pattern}/i.test(cookie) || /{NOT_SESSION.pattern}/i.test(cookie)) continue;",
            "          if (/^[^=]*=\\s*(;|$)|;\\s*max-age=(0|-)/i.test(line)) continue; // clears the cookie",
            "          const wanted = ['HttpOnly', 'SameSite', ...(response.url().startsWith('https:') ? ['Secure'] : [])];",
            "          const missing = wanted.filter((flag) => !new RegExp(`;\\\\s*${flag}\\\\s*(=|;|$)`, 'i').test(line));",
            "          if (missing.length) argusSecurity.push(`${response.url()} sets ${cookie} without ${missing.join(', ')}`);",
            "        }",
            "      }",
            "    }).catch(() => undefined));",
            "  });",
        ]
        symptom = "session cookie without protection flags"
    elif oracle_id == MIXED_CONTENT:
        setup = [
            "  page.on('request', (request) => {",
            "    if (!request.isNavigationRequest() && page.url().startsWith('https:') && request.url().startsWith('http:')) argusSecurity.push(request.url());",
            "  });",
            "  page.on('console', (message) => {",
            "    if (message.text().startsWith('Mixed Content:')) argusSecurity.push(message.text());",
            "  });",
        ]
        symptom = "insecure content on an https page"
    else:
        return [], []
    # Responses and images can land after the last step.
    finish = ["  await page.waitForLoadState('load');"]
    if oracle_id == MIXED_CONTENT:
        finish.append("  await page.waitForLoadState('networkidle', { timeout: 5000 }).catch(() => undefined);")
    if oracle_id == COOKIE_FLAGS:
        finish.append("  await Promise.all(argusHeaderReads);")
    problems = "argusSecurity"
    if oracle_id != MIXED_CONTENT:  # like the oracle, judge only the app's own host
        finish.extend([
            "  const appHost = new URL(page.url()).hostname;",
            "  const argusInScope = argusSecurity.filter((entry) => {",
            "    const host = new URL(entry.split(' ')[0]).hostname;",
            "    return host === appHost || host.endsWith('.' + appHost);",
            "  });",
        ])
        problems = "argusInScope"
    finish.append(f"  expect({problems}, 'Bug symptom absent: {symptom}').toEqual([]);")
    return ["  const argusSecurity: string[] = [];", *setup], finish


def _emit_telemetry_setup(
    *,
    needs_console_helper: bool,
    needs_ignored_helper: bool,
    track_console: bool,
    track_failed_requests: bool,
    track_http_errors: bool,
    track_server_errors: bool,
    track_page_errors: bool,
    track_mutations: bool,
    expected: str,
) -> list[str]:
    lines: list[str] = []
    if needs_ignored_helper:
        lines.extend([
            "  const isIgnoredResource = (url: string): boolean => {",
            "    try {",
            "      const parsed = new URL(url);",
            "      const host = parsed.hostname.toLowerCase();",
            "      const path = parsed.pathname.toLowerCase();",
            "      const file = path.split('/').pop() ?? '';",
            "      if (['favicon.ico', 'favicon.png', 'favicon.svg'].includes(file)) return true;",
            "      if (['google-analytics.com', 'googletagmanager.com', 'segment.io', 'segment.com', 'hotjar.com', 'doubleclick.net', 'amplitude.com'].some((d) => host === d || host.endsWith('.' + d))) return true;",
            "      return ['/analytics', '/telemetry', '/tracking', '/collect'].some((part) => path.includes(part));",
            "    } catch {",
            "      return false;",
            "    }",
            "  };",
        ])
    if needs_console_helper:
        lines.extend([
            "  const isConsoleNoise = (message: string): boolean =>",
            "    /(download the react devtools|resizeobserver loop limit exceeded|third.party cookie will be blocked|was preloaded using link preload but not used|net::err_aborted)/i.test(message);",
        ])
    if track_page_errors:
        lines.extend([
            "  const argusPageErrors: string[] = [];",
            "  page.on('pageerror', (error) => argusPageErrors.push(error.message));",
        ])
    if track_console:
        lines.extend([
            "  const argusConsoleErrors: string[] = [];",
            "  const argusFrameworkError = /\\b(uncaught|uncaught exception|error boundary|react.*error|vue.*error|angular.*error|hydration failed)\\b/i;",
            "  page.on('console', (msg) => {",
            "    const text = msg.text();",
            "    if (isConsoleNoise(text)) return;",
            "    if (msg.type() === 'error' || (msg.type() === 'warning' && argusFrameworkError.test(text))) {",
            "      argusConsoleErrors.push(text);",
            "    }",
            "  });",
            "  page.on('pageerror', (error) => argusConsoleErrors.push(error.message));",
            "  const argusConsoleBaseline = argusConsoleErrors.length;",
        ])
    if track_failed_requests:
        lines.extend([
            "  const argusFailedRequests: string[] = [];",
            "  page.on('requestfailed', (request) => {",
            "    if (!isIgnoredResource(request.url())) {",
            "      argusFailedRequests.push(`${request.method()} ${request.url()}`);",
            "    }",
            "  });",
        ])
    if track_http_errors or track_server_errors:
        threshold = 400 if track_http_errors else 500
        declared, prefixes, allows_4xx = _expected_http_codes(expected)
        lines.extend([
            "  const argusHttpErrors: string[] = [];",
            "  page.on('response', (response) => {",
            "    const status = response.status();",
            f"    if (status < {threshold} || isIgnoredResource(response.url())) return;",
        ])
        if declared or prefixes or allows_4xx:
            checks: list[str] = []
            if declared:
                checks.append(f"{json.dumps(sorted(declared))}.includes(status)")
            if prefixes:
                checks.append(f"{json.dumps(sorted(prefixes))}.includes(Math.floor(status / 100))")
            if allows_4xx:
                checks.append("(status >= 400 && status < 500)")
            lines.append(f"    if ({' || '.join(checks)}) return;")
        lines.extend([
            "    argusHttpErrors.push(`${response.request().method()} ${response.url()} -> HTTP ${status}`);",
            "  });",
        ])
    if track_mutations:
        lines.extend([
            "  const argusMutations: Array<{ method: string; url: string; body?: string; contentType?: string }> = [];",
            "  page.on('request', (request) => {",
            "    const method = request.method().toUpperCase();",
            "    if (['POST', 'PUT', 'PATCH', 'DELETE'].includes(method)) {",
            "      argusMutations.push({ method, url: request.url(), body: request.postData() ?? undefined,",
            "        contentType: request.headers()['content-type'] ?? '' });",
            "    }",
            "  });",
            "  const argusRequestBaseline = argusMutations.length;",
        ])
    return lines


# Bug-01 security probes. Each mirrors argus/agents/security_probes.py; Node's own fetch
# sends the cookie-less (or old-cookie) requests, so no extra package is needed.
_IDOR_TS = [
    "  {",
    "    const origin = new URL(page.url()).origin;",
    "    const cookie = (await page.context().cookies(origin)).map((c) => `${c.name}=${c.value}`).join('; ');",
    "    const collections: string[] = await page.evaluate(() => [...new Set(performance.getEntriesByType('resource')",
    "      .map((entry) => new URL(entry.name)).filter((url) => url.origin === location.origin)",
    "      .map((url) => url.pathname.replace(/\\/$/, '')).filter((path) => /\\/api\\/(?:[\\w-]+\\/)*[A-Za-z][\\w-]*$/.test(path)))]);",
    "    const privateKeys = ['owner', 'email', 'user', 'user_id', 'userid', 'customer', 'requester', 'account', 'account_id'];",
    "    const firstIds = (node: any): string[] => {",
    "      const queue = [node];",
    "      while (queue.length) {",
    "        const item = queue.shift();",
    "        if (Array.isArray(item)) {",
    "          const ids = item.filter((o) => o && typeof o === 'object' && ['number', 'string'].includes(typeof o.id)).map((o) => String(o.id));",
    "          if (ids.length) return ids.slice(0, 3);",
    "          queue.push(...item);",
    "        } else if (item && typeof item === 'object') queue.push(...Object.values(item));",
    "      }",
    "      return [];",
    "    };",
    "    const ownerOf = (node: any, id: string): string | undefined => {",
    "      const queue = [node];",
    "      while (queue.length) {",
    "        const item = queue.shift();",
    "        if (Array.isArray(item)) queue.push(...item);",
    "        else if (item && typeof item === 'object') {",
    "          if (String(item.id) === id) { const key = Object.keys(item).find((k) => privateKeys.includes(k.toLowerCase())); if (key) return key; }",
    "          queue.push(...Object.values(item));",
    "        }",
    "      }",
    "      return undefined;",
    "    };",
    "    const exposed: string[] = [];",
    "    for (const path of collections.slice(0, 5)) {",
    "      const listing = await fetch(origin + path, { headers: { cookie } }).then((r) => r.json()).catch(() => null);",
    "      for (const id of firstIds(listing)) {",
    "        const answer = await fetch(`${origin}${path}/${id}`);",
    "        if (answer.ok && ownerOf(await answer.json().catch(() => null), id)) exposed.push(`${path}/${id}`);",
    "      }",
    "    }",
    "    expect(exposed, 'Private objects must not be readable without their owner\\'s session').toEqual([]);",
    "  }",
]
_OPEN_REDIRECT_TS = [
    "  {",
    "    const origin = new URL(page.url()).origin;",
    "    const offsite: string[] = [];",
    "    const onRequest = (request: import('@playwright/test').Request) => {",
    "      if (request.isNavigationRequest() && new URL(request.url()).hostname === 'example.invalid') offsite.push(request.url());",
    "    };",
    "    page.on('request', onRequest);",
    "    const probe = 'https://example.invalid/argus-redirect-probe';",
    "    const query = new URLSearchParams(['next', 'redirect', 'redirect_uri', 'return_to', 'returnTo', 'returnUrl', 'continue', 'url']",
    "      .map((name) => [name, probe])).toString();",
    "    for (const path of ['/login', '/signin', '/sign-in', '/logout', '/auth/login']) {",
    "      await page.goto(`${origin}${path}?${query}`, { waitUntil: 'domcontentloaded' }).catch(() => null);",
    "      if (offsite.length) break;",
    "    }",
    "    page.off('request', onRequest);",
    "    expect(offsite, 'Sign-in and sign-out routes must not follow an untrusted redirect').toEqual([]);",
    "  }",
]
_CSRF_TS = [
    "  {",
    "    const origin = new URL(page.url()).origin;",
    "    const mutation = argusMutations.slice(argusRequestBaseline).find((m) => new URL(m.url).origin === origin);",
    "    expect(mutation, 'The action should send a state-changing request').toBeTruthy();",
    "    const headers: Record<string, string> = { origin: 'https://example.invalid', referer: 'https://example.invalid/', 'sec-fetch-site': 'cross-site' };",
    "    if (mutation!.contentType) headers['content-type'] = mutation!.contentType;",
    "    const replay = await page.request.fetch(mutation!.url, { method: mutation!.method, data: mutation!.body, headers });",
    "    expect(replay.status(), 'A state-changing request sent from another site must be refused').toBeGreaterThanOrEqual(400);",
    "  }",
]
_SESSION_TS = [
    "  {",
    "    const origin = new URL(page.url()).origin;",
    "    const sessionCookies = (await page.context().cookies(origin)).filter((c) => /sess|token|auth|jwt|login/i.test(c.name));",
    "    expect(sessionCookies.length, 'Signing in should set a session cookie').toBeGreaterThan(0);",
    "    const token = sessionCookies.map((c) => `${c.name}=${c.value}`).join('; ');",
    "    const get = (url: string, cookie?: string) =>",
    "      fetch(url, { headers: cookie ? { cookie } : {} }).then(async (r) => ({ status: r.status, body: await r.text() }));",
    "    const links: string[] = await page.locator('a[href]').evaluateAll((as) => as.map((a) => (a as HTMLAnchorElement).href));",
    "    const privatePath = /\\/(account|accounts|dashboard|settings|profile|admin|billing|orders|my[-_][\\w-]+|me)(?:\\/|$)/i;",
    "    const candidates = [...new Set([",
    "      ...links.filter((href) => href.startsWith(origin) && privatePath.test(new URL(href).pathname)).map((href) => new URL(href).pathname),",
    "      '/account', '/profile', '/settings', '/me', '/dashboard', '/api/me', '/api/session', '/api/user', '/api/account'])];",
    "    let probe: { path: string; body: string } | undefined;",
    "    for (const path of candidates) {",
    "      const signedIn = await get(origin + path, token);",
    "      if (signedIn.status !== 200) continue;",
    "      if (signedIn.body !== (await get(origin + path)).body) { probe = { path, body: signedIn.body }; break; }",
    "    }",
    "    expect(probe, 'Some page should show different content once signed in').toBeTruthy();",
    "    const signOut = /\\b(?:sign|log)\\s*-?\\s*out\\b|\\blogout\\b/i;",
    "    // Wait for the sign-out request itself; networkidle alone can return before it is sent.",
    "    const signedOut = page.waitForResponse((r) => r.request().method() !== 'GET' || r.request().isNavigationRequest(),",
    "      { timeout: 5000 }).catch(() => null);",
    "    await page.getByRole('button', { name: signOut }).or(page.getByRole('link', { name: signOut })).first().click();",
    "    await signedOut;",
    "    await page.waitForLoadState('networkidle').catch(() => {});",
    "    const after = await get(origin + probe!.path, token);",
    "    expect(after.status === 200 && after.body === probe!.body, 'The old session cookie must stop working after sign-out').toBe(false);",
    "  }",
]


def _emit_step(step: Step) -> list[str]:
    """Translate one validated ``Step`` into deterministic TypeScript statements."""
    action = step.action
    timeout = step.timeout_ms
    locator_expr = step.locator or ""
    target = _render_locator(locator_expr, apply_first=True) if locator_expr else ""
    value_expr = _render_ts_string(step.value or "")

    if action == "goto":
        dest = _render_ts_string(step.value or locator_expr or "/")
        return [f"  await page.goto({dest}, {{ waitUntil: 'domcontentloaded', timeout: {timeout} }});"]
    if action == "click" and target:
        return [f"  await {target}.click({{ timeout: {timeout} }});"]
    if action == "double_click" and target:
        return [f"  await {target}.dblclick({{ timeout: {timeout} }});"]
    if action == "fill" and target:
        return [f"  await {target}.fill({value_expr}, {{ timeout: {timeout} }});"]
    if action == "type_text" and target:
        return [f"  await {target}.pressSequentially({value_expr}, {{ timeout: {timeout} }});"]
    if action == "press":
        key = _render_ts_string(step.value or "Enter")
        if target:
            return [f"  await {target}.press({key}, {{ timeout: {timeout} }});"]
        return [f"  await page.keyboard.press({key});"]
    if action == "hover" and target:
        return [f"  await {target}.hover({{ timeout: {timeout} }});"]
    if action == "wait":
        return [f"  await page.waitForTimeout({min(timeout, 10000)});"]
    if action == "back":
        return [f"  await page.goBack({{ timeout: {timeout} }});"]
    if action == "reload":
        return [f"  await page.reload({{ waitUntil: 'domcontentloaded', timeout: {timeout} }});"]
    if action == "set_viewport":
        match = re.fullmatch(r"(\d{2,4})x(\d{2,4})", step.value or "")
        if not match:
            raise ValueError("set_viewport value must use WIDTHxHEIGHT, for example 375x667")
        return [f"  await page.setViewportSize({{ width: {int(match.group(1))}, height: {int(match.group(2))} }});"]
    if action == "set_offline":
        flag = (step.value or "").casefold()
        if flag not in {"true", "false"}:
            raise ValueError("set_offline value must be true or false")
        return [f"  await page.context().setOffline({flag});"]
    if action == "throttle_network":
        if (step.value or "").casefold() != "3g":
            raise ValueError("throttle_network currently supports only the 3g profile")
        return [
            "  if (testInfo.project.name === 'chromium') {",
            "    const cdp = await page.context().newCDPSession(page);",
            "    await cdp.send('Network.enable');",
            "    await cdp.send('Network.emulateNetworkConditions', {",
            "      offline: false,",
            "      latency: 400,",
            "      downloadThroughput: (750 * 1024) / 8,",
            "      uploadThroughput: (250 * 1024) / 8,",
            "      connectionType: 'cellular3g',",
            "    });",
            "  }",
        ]
    if action == "assert":
        if step.value:
            text_loc = f"page.getByText({value_expr}, {{ exact: false }}).first()"
            return [f"  await expect({text_loc}).toBeVisible({{ timeout: {timeout} }});"]
        assert_loc = _render_locator(locator_expr, for_assert=True, apply_first=True)
        return [f"  await expect({assert_loc}).toBeVisible({{ timeout: {timeout} }});"]
    if action == "assert_no_broken_images":
        return [
            "  await page.waitForLoadState('networkidle').catch(() => {});",
            "  const brokenImages = await page.locator('img').evaluateAll((images) =>",
            "    images",
            "      .filter((img) => {",
            "        const el = img as HTMLImageElement;",
            "        return Boolean(el.currentSrc && el.complete && el.naturalWidth === 0);",
            "      })",
            "      .map((img) => (img as HTMLImageElement).currentSrc),",
            "  );",
            "  expect(brokenImages, 'Expected all images to load without broken sources').toEqual([]);",
        ]
    if action == "assert_internal_links":
        return [
            "  const internalLinks = await page.locator('a[href]').evaluateAll((links) =>",
            "    [...new Set(links.map((el) => (el as HTMLAnchorElement).href).filter((href) => {",
            "      try { return new URL(href).origin === location.origin; } catch { return false; }",
            "    }))],",
            "  );",
            "  const failedLinks: string[] = [];",
            "  for (const linkUrl of internalLinks.slice(0, 50)) {",
            "    try {",
            f"      const response = await page.request.get(linkUrl, {{ timeout: {timeout} }});",
            "      if (response.status() >= 400) {",
            "        failedLinks.push(`${linkUrl}: HTTP ${response.status()}`);",
            "      }",
            "    } catch (err) {",
            "      failedLinks.push(`${linkUrl}: request failed (${String(err)})`);",
            "    }",
            "  }",
            "  expect(failedLinks, 'Expected all internal links to return < 400').toEqual([]);",
        ]
    if action == "assert_no_console_errors":
        return ["  expect(argusConsoleErrors, 'Expected no browser console errors').toEqual([]);"]
    if action == "assert_no_new_console_errors":
        return [
            "  expect(argusConsoleErrors.slice(argusConsoleBaseline), 'Expected no new console errors').toEqual([]);",
        ]
    if action == "assert_invalid" and target:
        return [
            f"  const isInvalid = await {target}.evaluate((el) =>",
            "    el.getAttribute('aria-invalid') === 'true' ||",
            "    (typeof (el as HTMLInputElement).checkValidity === 'function' && !(el as HTMLInputElement).checkValidity()),",
            "  );",
            "  expect(isInvalid, 'Expected field to fail validation').toBe(true);",
        ]
    if action == "assert_password_masked" and target:
        return [
            f"  const fieldType = await {target}.getAttribute('type');",
            f"  const secretValue = await {target}.inputValue();",
            "  const visibleBody = await page.locator('body').innerText();",
            "  expect(fieldType).toBe('password');",
            "  if (secretValue) expect(visibleBody).not.toContain(secretValue);",
        ]
    if action == "assert_value_length" and target:
        expected_len = int(step.value or "0")
        return [f"  expect((await {target}.inputValue()).length).toBe({expected_len});"]
    if action == "assert_numeric_value" and target:
        expected_num = float(step.value or "0")
        return [f"  expect(Number(await {target}.inputValue())).toBe({expected_num});"]
    if action == "assert_numeric_boundary" and target:
        return [
            f"  const numericState = await {target}.evaluate((el) => {{",
            "    const input = el as HTMLInputElement;",
            "    return {",
            "      type: (input.type || '').toLowerCase(),",
            "      value: input.value,",
            "      parsedFinite: Number.isFinite(input.valueAsNumber),",
            "      badInput: Boolean(input.validity?.badInput),",
            "      rangeOverflow: Boolean(input.validity?.rangeOverflow),",
            "      rangeUnderflow: Boolean(input.validity?.rangeUnderflow),",
            "      valid: typeof input.checkValidity === 'function' ? input.checkValidity() : true,",
            "    };",
            "  });",
            "  if (numericState.type === 'number') {",
            "    expect(numericState.badInput).toBe(false);",
            "    if (numericState.value) {",
            "      expect(numericState.parsedFinite).toBe(true);",
            "      expect((numericState.rangeOverflow || numericState.rangeUnderflow) && numericState.valid).toBe(false);",
            "    }",
            "  }",
        ]
    if action == "assert_input_value" and target:
        return [f"  await expect({target}).toHaveValue({value_expr});"]
    if action == "assert_no_unsafe_markup":
        return [
            "  const unsafeMarkupCount = await page.evaluate(() => {",
            "    const scripts = [...document.scripts].filter((node) => /alert\\s*\\(\\s*1\\s*\\)/i.test(node.textContent || ''));",
            "    const images = [...document.images].filter((node) => node.getAttribute('src') === 'x' && /alert\\s*\\(\\s*1\\s*\\)/i.test(node.getAttribute('onerror') || ''));",
            "    return scripts.length + images.length;",
            "  });",
            "  expect(unsafeMarkupCount, 'Expected untrusted input not to inject executable markup').toBe(0);",
        ]
    if action == "assert_empty_state":
        return [
            f"  await expect(page.locator('body')).toContainText(/(no results|no matches|nothing found|no articles|no items)/i, {{ timeout: {timeout} }});",
        ]
    if action == "assert_no_text_overflow":
        return [
            "  const overflowingItems = await page.locator('li, [role=listitem], tr, td, th, a').evaluateAll((nodes) =>",
            "    nodes",
            "      .filter((node) => node.getClientRects().length && (node.textContent || '').trim().length >= 80 && node.scrollWidth > node.clientWidth + 1)",
            "      .map((node) => (node.textContent || '').trim().slice(0, 100)),",
            "  );",
            "  expect(overflowingItems).toEqual([]);",
        ]
    if action == "assert_named_control":
        return [
            "  const unnamedControls = await page.locator('a, button, input:not([type=hidden]), textarea, select, [role=button], [role=link]').evaluateAll((nodes) =>",
            "    nodes.filter((node) => {",
            "      if (!node.getClientRects().length) return false;",
            "      const input = node as HTMLInputElement;",
            "      const labelledBy = (node.getAttribute('aria-labelledby') || '').split(/\\s+/).map((id) => document.getElementById(id)?.textContent?.trim() || '').filter(Boolean).join(' ');",
            "      const labels = input.labels ? [...input.labels].map((l) => l.textContent?.trim() || '').filter(Boolean).join(' ') : '';",
            "      const name = (node.getAttribute('aria-label') || '').trim() || labels || labelledBy || (node.textContent || '').trim() || (['button', 'submit', 'reset', 'image'].includes((input.type || '').toLowerCase()) ? (input.value || '').trim() : '') || (node.getAttribute('alt') || '').trim() || (node.getAttribute('placeholder') || '').trim() || (node.getAttribute('title') || '').trim();",
            "      return !name;",
            "    }).map((node) => node.outerHTML.slice(0, 160)),",
            "  );",
            "  expect(unnamedControls, 'Expected all interactive controls to have accessible names').toEqual([]);",
        ]
    if action == "assert_pagination_boundaries":
        return [
            "  const firstBtn = page.getByRole('button', { name: /\\b(first|first page)\\b/i }).or(page.getByRole('link', { name: /\\b(first|first page)\\b/i }));",
            "  const lastBtn = page.getByRole('button', { name: /\\b(last|last page)\\b/i }).or(page.getByRole('link', { name: /\\b(last|last page)\\b/i }));",
            "  if (await firstBtn.count() > 0 && await lastBtn.count() > 0) {",
            f"    await firstBtn.first().click({{ timeout: {timeout} }});",
            "    const prevBtn = page.getByRole('button', { name: /\\b(previous|prev)\\b/i }).or(page.getByRole('link', { name: /\\b(previous|prev)\\b/i }));",
            "    if (await prevBtn.count() > 0) {",
            "      const prevDisabled = await prevBtn.first().evaluate((el) => (el as HTMLButtonElement).disabled || el.getAttribute('aria-disabled') === 'true');",
            "      expect(prevDisabled).toBe(true);",
            "    }",
            f"    await lastBtn.first().click({{ timeout: {timeout} }});",
            "    const nextBtn = page.getByRole('button', { name: /\\b(next|following)\\b/i }).or(page.getByRole('link', { name: /\\b(next|following)\\b/i }));",
            "    if (await nextBtn.count() > 0) {",
            "      const nextDisabled = await nextBtn.first().evaluate((el) => (el as HTMLButtonElement).disabled || el.getAttribute('aria-disabled') === 'true');",
            "      expect(nextDisabled).toBe(true);",
            "    }",
            "  }",
        ]
    if action == "assert_protected_route":
        return [
            "  const protectedResult = await page.evaluate(() => {",
            "    const nav = performance.getEntriesByType('navigation')[0] as PerformanceNavigationTiming | undefined;",
            "    return {",
            "      path: location.pathname,",
            "      status: nav && (nav as any).responseStatus ? (nav as any).responseStatus : 0,",
            "      body: (document.body.innerText || '').toLowerCase(),",
            "    };",
            "  });",
            "  // An error status means nothing was exposed; otherwise a private route must deny access.",
            "  if (protectedResult.status < 400 && /\\/(account|accounts|dashboard|settings|profile|admin|billing|orders|my[-_][\\w-]+|me)(?:\\/|$)/i.test(protectedResult.path)) {",
            "    const markers = ['sign in', 'log in', 'login', 'unauthorized', 'forbidden', 'access denied', 'not found'];",
            "    expect(markers.some((m) => protectedResult.body.includes(m))).toBe(true);",
            "  }",
        ]
    if action == "assert_idor_isolation":
        return _IDOR_TS
    if action == "assert_no_open_redirect":
        return _OPEN_REDIRECT_TS
    if action == "assert_csrf_protected":
        return _CSRF_TS
    if action == "assert_session_invalidated":
        return _SESSION_TS
    if action == "assert_empty_action_rejected" and target:
        return [
            "  const beforeEmptyAction = argusMutations.length;",
            f"  if (await {target}.isEnabled()) {{",
            f"    await {target}.click({{ timeout: {timeout} }});",
            f"    await page.waitForLoadState('networkidle', {{ timeout: {min(timeout, 2000)} }}).catch(() => page.waitForTimeout(250));",
            "    expect(argusMutations.slice(beforeEmptyAction), 'Expected an empty state not to be saved').toEqual([]);",
            "  }",
        ]
    if action == "assert_input_rejected" and target:
        submit = _render_locator(step.value, apply_first=True) if step.value else ""
        trigger = (f"  await {submit}.click({{ timeout: {timeout} }});" if submit
                   else f"  await {target}.press('Enter', {{ timeout: {timeout} }});")
        return [
            "  const acceptedWrites: string[] = [];",
            "  const onWrite = (response: import('@playwright/test').Response) => {",
            "    const method = response.request().method().toUpperCase();",
            "    if (['POST', 'PUT', 'PATCH'].includes(method) && response.status() >= 200 && response.status() < 300) {",
            "      acceptedWrites.push(`${method} ${response.url()} -> HTTP ${response.status()}`);",
            "    }",
            "  };",
            "  page.on('response', onWrite);",
            trigger,
            f"  await page.waitForLoadState('networkidle', {{ timeout: {min(timeout, 2000)} }}).catch(() => page.waitForTimeout(250));",
            "  await page.waitForTimeout(300);",
            "  page.off('response', onWrite);",
            "  const errorShown = await page.evaluate(() => [...document.querySelectorAll(",
            "    '[role=alert], .error, .note.error, .field-error, [aria-invalid=true]')].some((el) => {",
            "      const box = el.getBoundingClientRect();",
            "      const shown = box.width > 0 && box.height > 0 && getComputedStyle(el).visibility !== 'hidden';",
            "      return shown && (el.getAttribute('aria-invalid') === 'true' || (el.textContent ?? '').trim().length > 0);",
            "    }));",
            "  expect(acceptedWrites.length > 0 && !errorShown, `Bad input was saved with no error shown: ${acceptedWrites.join(', ')}`).toBe(false);",
        ]
    if action == "assert_text_preserved":
        expected_text = step.value or ""
        marker = expected_text.split(" ", 1)[0]
        return [
            f"  const savedText = {_render_ts_string(expected_text)}.normalize('NFC');",
            "  let pageText = (await page.locator('body').innerText()).normalize('NFC');",
            "  if (!pageText.includes(savedText)) {",
            "    await page.reload({ waitUntil: 'domcontentloaded' });",
            "    await page.waitForLoadState('networkidle', { timeout: 3000 }).catch(() => undefined);",
            "    pageText = (await page.locator('body').innerText()).normalize('NFC');",
            "  }",
            f"  test.skip(!pageText.includes({_render_ts_string(marker)}), 'The saved text is not shown on the page.');",
            "  expect(pageText, 'Saved text must come back unchanged').toContain(savedText);",
        ]
    if action == "assert_draft_kept" and target:
        return [
            "  const draftPromised = /\\bdraft\\b[^.\\n]{0,40}\\b(saved|kept|stored)\\b|\\b(saved|autosaved)\\b[^.\\n]{0,20}\\bdraft\\b/i",
            "    .test(await page.locator('body').innerText());",
            "  if (draftPromised) {",
            f"    await page.reload({{ waitUntil: 'domcontentloaded', timeout: {timeout} }});",
            f"    await expect({target}, 'The page said the draft was saved').toHaveValue({value_expr});",
            "  }",
        ]
    if action in {"assert_inputs_kept", "assert_all_errors_shown", "assert_optional_submits"} and target:
        submit = _render_locator(step.value, apply_first=True) if step.value else ""
        trigger = (f"  await {submit}.click({{ timeout: {timeout} }});" if submit
                   else f"  await {target}.press('Enter', {{ timeout: {timeout} }});")
        if action == "assert_inputs_kept":
            return [
                f"  const formValues = () => {target}.evaluate((el) => [...(el.closest('form')?.querySelectorAll('input, textarea') ?? [])]",
                "    .filter((f) => f !== el && !['password', 'hidden', 'checkbox', 'radio', 'submit', 'button', 'file'].includes((f as HTMLInputElement).type))",
                "    .map((f) => (f as HTMLInputElement).value));",
                "  const valuesBefore = await formValues();",
                trigger,
                "  await page.waitForTimeout(800);",
                "  const valuesAfter = await formValues();",
                "  expect(valuesBefore.filter((v, i) => v && !valuesAfter[i]), 'Valid fields were cleared after a refused submit').toEqual([]);",
            ]
        if action == "assert_all_errors_shown":
            return [
                trigger,
                "  await page.waitForTimeout(400);",
                f"  const unmarked = await {target}.evaluate((el) => [...(el.closest('form')?.querySelectorAll('input, textarea, select') ?? [])]",
                "    .filter((f) => ((f as HTMLInputElement).required || f.getAttribute('aria-required') === 'true') && !(f as HTMLInputElement).value)",
                "    .filter((f) => f.getAttribute('aria-invalid') !== 'true').map((f) => f.id));",
                "  expect(unmarked, 'Every empty required field should be marked at once').toEqual([]);",
            ]
        return [
            "  const savedWrites: string[] = [];",
            "  const onSaved = (response: import('@playwright/test').Response) => {",
            "    if (['POST', 'PUT', 'PATCH'].includes(response.request().method()) && response.ok()) savedWrites.push(response.url());",
            "  };",
            "  page.on('response', onSaved);",
            trigger,
            f"  await page.waitForLoadState('networkidle', {{ timeout: {min(timeout, 2000)} }}).catch(() => page.waitForTimeout(250));",
            "  page.off('response', onSaved);",
            "  expect(savedWrites.length, 'The form should submit with the optional field left empty').toBeGreaterThan(0);",
        ]
    if action == "assert_keyboard_submit":
        return ["  expect(argusMutations.slice(argusRequestBaseline).length).toBeGreaterThan(0);"]
    if action == "assert_sort_stability" and target:
        return [
            f"  await {target}.click({{ timeout: {timeout} }});",
            f"  await {target}.click({{ timeout: {timeout} }});",
            f"  await {target}.click({{ timeout: {timeout} }});",
        ]
    if action == "assert_double_submit" and target:
        return [
            "  const beforeDoubleSubmit = argusMutations.length;",
            f"  await {target}.dblclick({{ timeout: {timeout} }});",
            f"  await page.waitForLoadState('networkidle', {{ timeout: {min(timeout, 2000)} }}).catch(() => page.waitForTimeout(250));",
            "  const mutationCounts = new Map<string, number>();",
            "  for (const req of argusMutations.slice(beforeDoubleSubmit)) {",
            "    const key = `${req.method} ${req.url}`;",
            "    mutationCounts.set(key, (mutationCounts.get(key) ?? 0) + 1);",
            "  }",
            "  const duplicateMutations = [...mutationCounts.entries()].filter(([, count]) => count > 1);",
            "  expect(duplicateMutations, 'Expected double activation to send at most one mutation').toEqual([]);",
        ]
    if action == "assert_mobile_layout" and target:
        return [
            f"  const mobileLayout = await {target}.evaluate((el) => {{",
            "    const rect = el.getBoundingClientRect();",
            "    return {",
            "      width: window.innerWidth,",
            "      pageWidth: document.documentElement.scrollWidth,",
            "      visible: Boolean(el.getClientRects().length) && getComputedStyle(el).visibility !== 'hidden',",
            "      withinViewport: rect.left >= -1 && rect.right <= window.innerWidth + 1,",
            "    };",
            "  });",
            "  expect(mobileLayout.visible && mobileLayout.withinViewport && mobileLayout.pageWidth <= mobileLayout.width + 1).toBe(true);",
            *([
                f"  const submitReachable = await {_render_locator(step.value, apply_first=True)}.evaluate((el) => {{",
                "    const box = el.getBoundingClientRect();",
                "    window.scrollBy(0, box.top + box.height / 2 - innerHeight / 2);",
                "    const r = el.getBoundingClientRect();",
                "    const x = r.left + r.width / 2, y = r.top + r.height / 2;",
                "    if (x < 0 || y < 0 || x > innerWidth || y > innerHeight) return false;",
                "    const top = document.elementFromPoint(x, y);",
                "    return Boolean(top && (top === el || el.contains(top)));",
                "  });",
                "  expect(submitReachable, 'The submit button must be on screen and not covered').toBe(true);",
            ] if step.value else []),
        ]
    if action == "assert_offline_feedback" and target:
        submit = _render_locator(step.value, apply_first=True) if step.value else ""
        trigger = (f"  await {submit}.click({{ timeout: {timeout} }});" if submit
                   else f"  await {target}.press('Enter', {{ timeout: {timeout} }});")
        return [
            r"  const linesBeforeOffline = new Set((await page.locator('body').innerText()).split('\n'));",
            "  await page.context().setOffline(true);",
            trigger,
            "  await page.waitForTimeout(1200);",
            r"  const offlineLines = (await page.locator('body').innerText()).split('\n').filter((line) => line.trim() && !linesBeforeOffline.has(line));",
            "  await page.context().setOffline(false);",
            r"  const claimedSuccess = offlineLines.find((line) => /\b(saved|created|submitted|sent|placed|success|thank|confirmed|subscribed)/i.test(line)",
            r"    && !/\b(not|n't|couldn|failed|offline|unable)\b/i.test(line));",
            "  expect(claimedSuccess, 'Offline, the page must not claim the submission went through').toBeUndefined();",
        ]
    if action == "assert_slow_submit" and step.value:
        submit = _render_locator(step.value, apply_first=True)
        return [
            "  const slowWrites: string[] = [];",
            "  await page.route('**/*', async (route) => {",
            "    if (['POST', 'PUT', 'PATCH'].includes(route.request().method())) {",
            "      slowWrites.push(`${route.request().method()} ${route.request().url()}`);",
            "      await new Promise((resolve) => setTimeout(resolve, 3000));",
            "    }",
            "    await route.continue();",
            "  });",
            f"  await {submit}.click({{ timeout: {timeout} }});",
            "  await page.waitForTimeout(8000);",
            "  await page.unrouteAll({ behavior: 'ignoreErrors' });",
            "  expect(new Set(slowWrites).size, 'One click must send each write once').toBe(slowWrites.length);",
            f"  await expect({submit}).toBeEnabled();",
        ]
    if action == "assert_back_mid_flow" and target:
        return [
            "  const urlBeforeBack = page.url();",
            "  if ((await page.evaluate(() => history.length)) >= 3) {",
            f"    await page.goBack({{ timeout: {timeout} }});",
            f"    await page.goForward({{ timeout: {timeout} }});",
            "  } else {",
            "    // No earlier page: leave for another page of the app, then press Back.",
            "    const otherPage = await page.evaluate(() => [...document.querySelectorAll('a[href]')]",
            "      .map((a) => (a as HTMLAnchorElement).href)",
            "      .find((href) => new URL(href).origin === location.origin && new URL(href).pathname !== location.pathname));",
            "    test.skip(!otherPage, 'No other page of the app to leave for.');",
            f"    await page.goto(otherPage!, {{ timeout: {timeout} }});",
            f"    await page.goBack({{ timeout: {timeout} }});",
            "  }",
            "  expect(page.url()).toBe(urlBeforeBack);",
            f"  await expect({target}).toHaveValue({value_expr});",
        ]
    if action == "assert_control_responds" and target:
        return [
            "  await test.step('the control responds to a click', async () => {",
            "    let outside = 0;",
            "    const count = () => { outside += 1; };",
            "    page.on('request', count);",
            "    page.on('download', count);",
            "    page.on('popup', count);",
            "    const url = page.url();",
            "    await page.evaluate(() => {",
            "      const seen = window as unknown as { argusChanges: number };",
            "      seen.argusChanges = 0;",
            "      const note = () => { seen.argusChanges += 1; };",
            "      new MutationObserver(note).observe(document, { subtree: true, childList: true, attributes: true, characterData: true });",
            "      for (const type of ['scroll', 'invalid', 'reset']) document.addEventListener(type, note, true);",
            "    });",
            f"    await {target}.click({{ timeout: {timeout} }});",
            "    await expect.poll(async () => outside > 0 || page.url() !== url",
            "      || await page.evaluate(() => (window as unknown as { argusChanges: number }).argusChanges > 0).catch(() => true),",
            "      { message: 'the click did nothing', timeout: 3000 }).toBe(true);",
            "  });",
        ]
    if action == "assert_missing_page_explained":
        return [
            "  await test.step('missing pages explain themselves', async () => {",
            "    const parents = await page.locator('a[href]').evaluateAll((links) => [...new Set(links",
            "      .map((link) => new URL((link as HTMLAnchorElement).href))",
            "      .filter((url) => url.origin === location.origin && url.pathname.split('/').filter(Boolean).length > 1)",
            "      .map((url) => '/' + url.pathname.split('/').filter(Boolean).slice(0, -1).join('/') + '/'))].slice(0, 3));",
            "    for (const parent of [...parents, '/']) {",
            f"      await page.goto(`${{parent}}argus-no-such-page`, {{ waitUntil: 'domcontentloaded', timeout: {timeout} }});",
            "      await expect(page.locator('body'), `${parent}argus-no-such-page is empty`).toHaveText(/\\S/, { useInnerText: true });",
            "    }",
            "  });",
        ]
    if action == "assert_refresh_mid_flow":
        return [
            f"  await page.waitForLoadState('networkidle', {{ timeout: {min(timeout, 2000)} }}).catch(() => {{}});",
            "  const mutationsBeforeReload = argusMutations.length;",
            f"  await page.reload({{ waitUntil: 'domcontentloaded', timeout: {timeout} }});",
            f"  await page.waitForLoadState('networkidle', {{ timeout: {min(timeout, 2000)} }}).catch(() => {{}});",
            "  expect(argusMutations.length).toBe(mutationsBeforeReload);",
        ]

    return [f"  // Unsupported step action: {action} {locator_expr}".rstrip()]


def playwright_codegen(
    steps: Sequence[Step],
    *,
    mode: PlaywrightMode = "pass",
    title: str | None = None,
    test_id: str | None = None,
    journey: str | None = None,
    base_url: str | None = None,
    claims: Sequence[ClaimInput] | Mapping[str, str] | None = None,
    spec: Spec | None = None,
    claim_ids: Sequence[str] = (),
    claim_id: str | None = None,
    claim_text: str | None = None,
    expected: str | None = None,
    actual: str | None = None,
    bug_id: str | None = None,
    oracle_id: str | None = None,
    evidence: Evidence | None = None,
) -> str:
    """Render a deterministic ``@playwright/test`` TypeScript file from a ``Step`` list.

    Modes:
    - ``pass``: regression journey test intended to pass on a clean build.
    - ``repro``: bug-reproduction test asserting the buggy symptom is absent
      (fails on ``buggy``, passes on ``clean``).
    """
    if mode not in {"pass", "repro"}:
        raise ValueError(f"Unsupported playwright_codegen mode: {mode!r}")

    step_list = list(steps)
    resolved_title = (title or journey or expected or (f"Repro {bug_id}" if bug_id else "Argus journey")).strip()
    resolved_claims = _resolve_claims(
        claims=claims,
        spec=spec,
        claim_ids=claim_ids,
        claim_id=claim_id,
        claim_text=claim_text,
        test_id=test_id,
        expected=expected,
        title=resolved_title,
    )
    header = _render_header(
        mode=mode,
        test_id=test_id,
        bug_id=bug_id,
        journey=journey,
        claims=resolved_claims,
        expected=expected,
        actual=actual,
    )

    uses_factory = _uses_data_factory(step_list)
    needs_test_info = uses_factory or any(step.action == "throttle_network" for step in step_list)
    test_args = "{ page }, testInfo" if needs_test_info else "{ page }"
    test_use = (
        f"\ntest.use({{ baseURL: process.env.BASE_URL || {_js(base_url)} }});\n"
        if base_url
        else ""
    )

    body_lines: list[str] = []
    if uses_factory:
        body_lines.append("  const testData = createTestData(testInfo);")

    check_http_4xx, check_server_5xx, check_console_repro = (
        _infer_repro_checks(
            oracle_id=oracle_id,
            expected=expected or "",
            actual=actual or "",
            evidence=evidence,
        )
        if mode == "repro"
        else (False, False, False)
    )
    step_needs_console = any(step.action in _CONSOLE_STEPS for step in step_list)
    step_needs_mutations = any(step.action in _MUTATION_STEPS for step in step_list)

    track_console = step_needs_console or check_console_repro
    track_failed_requests = check_console_repro
    track_http_errors = check_http_4xx
    track_server_errors = mode == "repro" and check_server_5xx and not track_http_errors
    track_page_errors = mode == "repro" and not track_console

    body_lines.extend(
        _emit_telemetry_setup(
            needs_console_helper=track_console,
            needs_ignored_helper=track_failed_requests or track_http_errors or track_server_errors,
            track_console=track_console,
            track_failed_requests=track_failed_requests,
            track_http_errors=track_http_errors,
            track_server_errors=track_server_errors,
            track_page_errors=track_page_errors,
            track_mutations=step_needs_mutations,
            expected=expected or "",
        )
    )

    security_setup, security_checks = _security_repro(oracle_id) if mode == "repro" else ([], [])
    body_lines.extend(security_setup)

    first_non_config = next((idx for idx, s in enumerate(step_list) if s.action not in _CONFIG_STEPS), None)
    needs_initial_goto = (
        not step_list
        or first_non_config is None
        or step_list[first_non_config].action != "goto"
    )
    if needs_initial_goto:
        if first_non_config is None:
            for step in step_list:
                body_lines.extend(_emit_step(step))
            body_lines.append("  await page.goto('/', { waitUntil: 'domcontentloaded', timeout: 30000 });")
        else:
            for idx, step in enumerate(step_list):
                if idx == first_non_config:
                    body_lines.append("  await page.goto('/', { waitUntil: 'domcontentloaded', timeout: 30000 });")
                body_lines.extend(_emit_step(step))
    else:
        for step in step_list:
            body_lines.extend(_emit_step(step))

    if mode == "repro":
        body_lines.extend(security_checks)
        if track_page_errors:
            body_lines.append("  expect(argusPageErrors, 'Bug symptom absent: uncaught page errors').toEqual([]);")
        if check_console_repro:
            body_lines.append("  expect(argusConsoleErrors, 'Bug symptom absent: console errors').toEqual([]);")
            body_lines.append("  expect(argusFailedRequests, 'Bug symptom absent: failed network requests').toEqual([]);")
        if track_http_errors:
            body_lines.append("  expect(argusHttpErrors, 'Bug symptom absent: unexpected 4xx/5xx responses').toEqual([]);")
        elif track_server_errors:
            body_lines.append("  expect(argusHttpErrors, 'Bug symptom absent: unexpected 5xx responses').toEqual([]);")

    return _render_template(
        "spec.ts.tmpl",
        {
            "__HEADER__": header,
            "__TEST_USE__": test_use,
            "__TEST_NAME__": _js(resolved_title),
            "__TEST_ARGS__": test_args,
            "__BODY__": "\n".join(body_lines),
        },
    )


def export_test(
    case: TestCase,
    destination: Path,
    *,
    base_url: str | None = None,
    mode: PlaywrightMode = "pass",
    spec: Spec | None = None,
    claims: Sequence[ClaimInput] | Mapping[str, str] | None = None,
    bug_id: str | None = None,
    actual: str | None = None,
    oracle_id: str | None = None,
    evidence: Evidence | None = None,
) -> Path:
    """Write one standalone Playwright ``.spec.ts`` file for a ``TestCase``."""
    target_path = (
        destination
        if destination.suffix == ".ts"
        else destination / ("repro" if mode == "repro" else "generated") / f"{safe_test_filename(bug_id or case.id)}.spec.ts"
    )
    source = playwright_codegen(
        case.steps,
        mode=mode,
        title=case.description or case.journey,
        test_id=case.id,
        journey=case.journey,
        base_url=base_url,
        claims=claims,
        spec=spec,
        claim_ids=case.claim_ids,
        expected=case.expected,
        actual=actual,
        bug_id=bug_id,
        oracle_id=oracle_id,
        evidence=evidence,
    )
    return _write_lf(target_path, source)


def export_repro(
    item: BugReport | Finding,
    destination: Path,
    *,
    base_url: str | None = None,
    spec: Spec | None = None,
    claims: Sequence[ClaimInput] | Mapping[str, str] | None = None,
    oracle_id: str | None = None,
    test_case: TestCase | None = None,
) -> Path:
    """Write a standalone ``repro`` mode ``.spec.ts`` file for a ``BugReport`` or ``Finding``."""
    if isinstance(item, BugReport):
        bug_id = item.id
        title = item.title
        steps = item.steps or item.evidence.steps
        expected = item.expected or item.evidence.expected
        actual = item.actual or item.evidence.actual
        evidence: Evidence | None = item.evidence
        resolved_oracle = oracle_id
    else:
        bug_id = item.id
        title = item.symptom_signature
        steps = item.steps
        expected = item.expected
        actual = item.actual
        evidence = None
        resolved_oracle = oracle_id or item.oracle_id

    if destination.suffix == ".ts":
        target_path = destination
    elif destination.name == "repro":
        target_path = destination / f"{safe_test_filename(bug_id)}.spec.ts"
    elif destination.name == "tests":
        target_path = destination / "repro" / f"{safe_test_filename(bug_id)}.spec.ts"
    else:
        target_path = destination / "tests" / "repro" / f"{safe_test_filename(bug_id)}.spec.ts"

    source = playwright_codegen(
        steps,
        mode="repro",
        title=title,
        test_id=test_case.id if test_case is not None else bug_id,
        journey=test_case.journey if test_case is not None else None,
        base_url=base_url,
        claims=claims,
        spec=spec,
        claim_ids=test_case.claim_ids if test_case is not None else (),
        expected=expected,
        actual=actual,
        bug_id=bug_id,
        oracle_id=resolved_oracle,
        evidence=evidence,
    )
    return _write_lf(target_path, source)


def render_playwright_config(
    *,
    base_url: str | None = None,
    test_dir: str = "./tests",
    browsers: Sequence[str] = ("chromium",),
) -> str:
    """Render deterministic ``playwright.config.ts`` from the checked-in template."""
    selected = list(dict.fromkeys(browsers)) or ["chromium"]
    project_lines: list[str] = []
    for name in selected:
        key = name.casefold()
        if key not in _BROWSER_DEVICES:
            raise ValueError(f"Unsupported Playwright browser project: {name!r}")
        project_name, device_name = _BROWSER_DEVICES[key]
        project_lines.append(
            f"    {{\n      name: {_js(project_name)},\n      use: {{ ...devices[{_js(device_name)}] }},\n    }},"
        )
    return _render_template(
        "playwright.config.ts.tmpl",
        {
            "__TEST_DIR__": _js(test_dir),
            "__BASE_URL__": _js(base_url or _DEFAULT_BASE_URL),
            "__PROJECTS__": "\n".join(project_lines),
        },
    )


def render_package_json(
    *,
    name: str = "argus-exported-tests",
    playwright_version: str = _PLAYWRIGHT_VERSION,
) -> str:
    """Render deterministic ``package.json`` for standalone ``npx playwright test`` runs."""
    return _render_template(
        "package.json.tmpl",
        {
            "__PACKAGE_NAME__": _js(name),
            "__PLAYWRIGHT_VERSION__": _js(playwright_version),
        },
    )


def render_ci_workflow(
    *,
    shards: int = 4,
    base_url: str | None = None,
    node_version: str = "22",
    test_dir: str = "tests",
    browsers: Sequence[str] = ("chromium",),
) -> str:
    """Render deterministic, shard-ready ``.github/workflows/argus-tests.yml``."""
    if shards < 1:
        raise ValueError("shards must be at least 1")
    selected = [name.casefold() for name in (dict.fromkeys(browsers) or ["chromium"])]
    for name in selected:
        if name not in _BROWSER_DEVICES:
            raise ValueError(f"Unsupported Playwright browser project: {name!r}")
    normalized_test_dir = test_dir.strip().rstrip("/")
    test_dir_arg = f"{normalized_test_dir} " if normalized_test_dir and normalized_test_dir != "tests" else ""
    return _render_template(
        "argus-tests.yml.tmpl",
        {
            "__SHARD_INDICES__": json.dumps(list(range(1, shards + 1))),
            "__SHARD_TOTAL__": str(shards),
            "__NODE_VERSION__": _js(node_version),
            "__BROWSERS_CLI__": " ".join(selected),
            "__DEFAULT_BASE_URL__": _gh_string(base_url or _DEFAULT_BASE_URL),
            "__TEST_DIR_ARG__": test_dir_arg,
        },
    )


def export_playwright_project(
    output_dir: Path,
    *,
    journeys: Sequence[TestCase] = (),
    bugs: Sequence[BugReport | Finding] = (),
    spec: Spec | None = None,
    claims: Sequence[ClaimInput] | Mapping[str, str] | None = None,
    base_url: str | None = None,
    shards: int = 4,
    browsers: Sequence[str] = ("chromium",),
    package_name: str = "argus-exported-tests",
    oracles_by_finding: Mapping[str, str] | None = None,
    cases_by_id: Mapping[str, TestCase] | None = None,
) -> ExportBundle:
    """Export generated journeys, repro specs, Playwright config, package.json, and CI workflow."""
    generated_dir = output_dir / "tests" / "generated"
    repro_dir = output_dir / "tests" / "repro"
    generated_dir.mkdir(parents=True, exist_ok=True)
    repro_dir.mkdir(parents=True, exist_ok=True)

    used_generated: set[str] = set()
    generated_paths: list[Path] = []
    for case in journeys:
        stem = _unique_stem(case.id, used_generated)
        generated_paths.append(
            export_test(
                case,
                generated_dir / f"{stem}.spec.ts",
                base_url=base_url,
                mode="pass",
                spec=spec,
                claims=claims,
            )
        )

    used_repro: set[str] = set()
    repro_paths: list[Path] = []
    for bug in bugs:
        preferred_stem = (
            Path(bug.playwright_repro_path).name.removesuffix(".spec.ts").removesuffix(".ts")
            if isinstance(bug, BugReport) and bug.playwright_repro_path
            else bug.id
        )
        stem = _unique_stem(preferred_stem, used_repro)
        finding_id = bug.evidence.finding_id if isinstance(bug, BugReport) else bug.id
        oracle_id = (oracles_by_finding or {}).get(finding_id or "") or (
            bug.oracle_id if isinstance(bug, Finding) else None
        )
        linked_case = (cases_by_id or {}).get(bug.id) or (cases_by_id or {}).get(finding_id or "")
        repro_paths.append(
            export_repro(
                bug,
                repro_dir / f"{stem}.spec.ts",
                base_url=base_url,
                spec=spec,
                claims=claims,
                oracle_id=oracle_id,
                test_case=linked_case,
            )
        )

    config_path = _write_lf(
        output_dir / "playwright.config.ts",
        render_playwright_config(base_url=base_url, browsers=browsers),
    )
    package_path = _write_lf(
        output_dir / "package.json",
        render_package_json(name=package_name),
    )
    workflow_path = _write_lf(
        output_dir / ".github" / "workflows" / "argus-tests.yml",
        render_ci_workflow(shards=shards, base_url=base_url, browsers=browsers),
    )
    return ExportBundle(
        root=output_dir,
        generated_tests=tuple(generated_paths),
        repro_tests=tuple(repro_paths),
        playwright_config=config_path,
        package_json=package_path,
        workflow=workflow_path,
    )


class PlaywrightExporter:
    """``Exporter`` Protocol implementation producing a standalone Playwright suite."""

    def __init__(
        self,
        target_url: str = "",
        *,
        spec: Spec | None = None,
        claims: Sequence[ClaimInput] | Mapping[str, str] | None = None,
        shards: int = 4,
    ) -> None:
        self.target_url = target_url
        self.spec = spec
        self.claims = claims
        self.shards = shards
        self.bugs: list[BugReport | Finding] = []
        self.oracles_by_finding: dict[str, str] = {}
        self.cases_by_id: dict[str, TestCase] = {}
        self.last_bundle: ExportBundle | None = None

    def set_spec(self, spec: Spec) -> None:
        self.spec = spec

    def set_context(
        self,
        *,
        spec: Spec | None = None,
        bugs: Sequence[BugReport | Finding] = (),
        findings: Sequence[Finding] = (),
        test_cases: Sequence[TestCase] = (),
    ) -> None:
        if spec is not None:
            self.spec = spec
        self.bugs = list(bugs)
        self.oracles_by_finding = {item.id: item.oracle_id for item in findings}
        self.cases_by_id = {case.id: case for case in test_cases}

    def export(self, test_cases: Sequence[TestCase], destination: Path) -> list[Path]:
        project_root = destination.parent if destination.name == "tests" else destination
        bundle = export_playwright_project(
            project_root,
            journeys=test_cases,
            bugs=self.bugs,
            spec=self.spec,
            claims=self.claims,
            base_url=self.target_url or None,
            shards=self.shards,
            oracles_by_finding=self.oracles_by_finding,
            cases_by_id=self.cases_by_id,
        )
        self.last_bundle = bundle
        return [*bundle.generated_tests, *bundle.repro_tests]
