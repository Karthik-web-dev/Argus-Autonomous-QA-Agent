"""Passive security checks on recorded responses: headers, cookie flags and mixed content.

Nothing extra is sent to the app: the rules read what the evidence recorder already saw.
Each rule gives at most one finding per origin, with a signature that depends only on the
rule and the origin, so every test case that sees the problem reports the same finding.
Only the app under test (the target host and its subdomains) is judged.
"""

from __future__ import annotations

import re
from ipaddress import ip_address
from urllib.parse import urlsplit

from argus_contracts.models import CookieFlags, Finding

from .common import Execution, make_finding

MISSING_HEADERS = "security-missing-headers"
COOKIE_FLAGS = "security-cookie-flags"
MIXED_CONTENT = "security-mixed-content"
RULE_IDS = (MISSING_HEADERS, COOKIE_FLAGS, MIXED_CONTENT)

SESSION_COOKIE = re.compile(
    r"session|sessid|(?:^|[^a-z])(?:sess|sid)(?:$|[^a-z])|auth(?!or)|jwt|remember|"
    r"(?:access|refresh|id|login|user)[-_.]?token|^token$", re.IGNORECASE)
# A CSRF token must be readable by the page's script, and analytics "sessions" sign nobody in.
NOT_SESSION = re.compile(r"csrf|xsrf|^_(?:ga|hj|gid|pk)", re.IGNORECASE)
# Chromium rewrites an insecure image to https before requesting it, so only this shows it.
_MIXED_MESSAGE = re.compile(
    r"^Mixed Content: The page at '(https://[^']+)' was loaded over HTTPS, "
    r"but (?:requested an insecure|attempted to connect to the insecure) .*?'((?:http|ws)://[^']+)'")


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}".lower()


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def _is_loopback(host: str) -> bool:
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return host == "localhost" or host.endswith(".localhost")


def _in_scope(execution: Execution, url: str) -> bool:
    target = _host(execution.target_url).removeprefix("www.")
    host = _host(url)
    return not target or host == target or host.endswith("." + target)


def framing_protected(headers: dict[str, str]) -> bool:
    """True when the response limits who may frame it. CSP frame-ancestors beats X-Frame-Options."""
    # Several CSP headers arrive joined with commas (or newlines); each policy applies.
    directives = [words for part in re.split(r"[;,\n]", headers.get("content-security-policy", ""))
                  if (words := part.lower().split()) and words[0] == "frame-ancestors"]
    if directives:
        return any(not {"*", "http:", "https:"} & set(words[1:]) for words in directives)
    values = {value.strip().lower() for value in re.split(r"[,\n]", headers.get("x-frame-options", ""))}
    return bool(values & {"deny", "sameorigin"})


def _missing_flags(cookie: CookieFlags, *, https: bool) -> list[str]:
    missing = [] if cookie.http_only else ["HttpOnly"]
    if https and not cookie.secure:
        missing.append("Secure")
    if not cookie.same_site:
        missing.append("SameSite")
    return missing


class HeadersOracle:
    """Missing security headers, weak session cookies, and http:// loads on https pages."""

    oracle_id = "security-headers"

    def evaluate(self, execution: Execution) -> list[Finding]:
        return [*self._headers(execution), *self._cookies(execution), *self._mixed_content(execution)]

    @staticmethod
    def _finding(execution: Execution, rule: str, origin: str, expected: str, actual: str) -> Finding:
        # No step index and one fixed path: the problem belongs to the origin, not to a step or page.
        return make_finding(execution, oracle_id=rule, normalized_signal=origin, step_index=None,
                            expected=expected, actual=actual, affected_path="/")

    def _headers(self, execution: Execution) -> list[Finding]:
        problems: dict[str, str] = {}
        for event in execution.result.evidence.network:
            headers = event.response_headers
            if headers is None or event.status is None or not 200 <= event.status < 300:
                continue
            if "html" not in headers.get("content-type", "").lower() or not _in_scope(execution, event.url):
                continue
            missing = []
            if not headers.get("content-security-policy") and not headers.get("x-content-type-options"):
                missing.append("no Content-Security-Policy and no X-Content-Type-Options header")
            if not framing_protected(headers):
                missing.append("nothing that stops other sites from framing it "
                               "(X-Frame-Options or CSP frame-ancestors)")
            if missing:
                problems.setdefault(_origin(event.url), f"The page {urlsplit(event.url).path or '/'} "
                                                        f"was sent with {', and '.join(missing)}.")
        return [self._finding(execution, MISSING_HEADERS, origin,
                              "Pages send a Content-Security-Policy or X-Content-Type-Options header, "
                              "and limit who may frame them", actual)
                for origin, actual in problems.items()]

    def _cookies(self, execution: Execution) -> list[Finding]:
        problems: dict[str, dict[str, list[str]]] = {}
        for event in execution.result.evidence.network:
            if not _in_scope(execution, event.url):
                continue
            for cookie in event.set_cookies:
                if not SESSION_COOKIE.search(cookie.name) or NOT_SESSION.search(cookie.name):
                    continue
                missing = _missing_flags(cookie, https=urlsplit(event.url).scheme == "https")
                if missing:
                    problems.setdefault(_origin(event.url), {}).setdefault(cookie.name, missing)
        return [self._finding(execution, COOKIE_FLAGS, origin,
                              "Session cookies are set with HttpOnly, SameSite and, on https, Secure",
                              "; ".join(f"The session cookie '{name}' is set without {', '.join(missing)}"
                                        for name, missing in cookies.items()) + ".")
                for origin, cookies in problems.items()]

    def _mixed_content(self, execution: Execution) -> list[Finding]:
        evidence = execution.result.evidence
        loads = [(event.page_origin, event.url) for event in evidence.network if event.page_origin]
        loads += [match.groups() for event in evidence.console
                  if (match := _MIXED_MESSAGE.match(event.message))]
        problems: dict[str, list[str]] = {}
        for page, url in loads:
            if urlsplit(page).scheme != "https" or urlsplit(url).scheme not in {"http", "ws"}:
                continue
            if not _in_scope(execution, page):
                continue
            # Browsers trust a public page's calls to a helper app on the user's own machine.
            if _is_loopback(_host(url)) and not _is_loopback(_host(page)):
                continue
            resource = url.split("?", 1)[0].split("#", 1)[0]
            urls = problems.setdefault(_origin(page), [])
            if resource not in urls:
                urls.append(resource)
        return [self._finding(execution, MIXED_CONTENT, origin, "An https page loads everything over https",
                              f"The https page loads insecure content: {', '.join(urls[:3])}"
                              + (f" and {len(urls) - 3} more." if len(urls) > 3 else "."))
                for origin, urls in problems.items()]
