"""Relay: a small support-ticket portal with planted defects for Argus demos."""
from __future__ import annotations

import json
import os
import re
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse


class BugRegistry:
    """Feature flags for deterministic planted defects.

    Unset ``BUGS`` enables every defect (``DEMO``) because this app exists for
    demos; set ``BUGS=none`` for the clean build used by the mutation check.
    """

    def __init__(self, raw: str | None) -> None:
        raw = "DEMO" if raw is None else raw
        self.flags = {flag.strip().upper() for flag in raw.split(",") if flag.strip()} - {"NONE"}

    def bug(self, bug_id: str) -> bool:
        return bug_id.upper() in self.flags or "DEMO" in self.flags

    def enabled(self) -> list[str]:
        return [bug_id for bug_id in ALL_BUGS if self.bug(bug_id)]


ALL_BUGS = ["HD-01", "HD-02", "HD-03", "HD-04", "HD-05", "HD-06", "HD-07", "HD-08",
            "HD-09", "HD-10", "HD-11", "HD-12", "HD-13", "HD-14", "HD-15", "HD-16", "HD-17",
            "HD-18", "HD-19", "HD-20", "HD-21", "HD-22", "HD-23", "HD-24", "HD-25", "HD-26", "HD-27", "HD-28", "HD-29", "HD-30"]
BUGS = BugRegistry(os.getenv("BUGS"))
LOCK = threading.RLock()
# Sent with every response. The pages use inline script and style.
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                               "style-src 'self' 'unsafe-inline'; img-src * data:; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}
# A dotted domain is required: the browser alone lets "name@localhost" through.
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PAGE_SIZE = 5
PRIORITY_RANK = {"Urgent": 0, "High": 1, "Normal": 2, "Low": 3}
_priority_sorts = [0]  # how many priority-sorted lists have been served (HD-21 alternates on it)
SUBJECTS = [
    "Cannot reset my password", "Invoice shows the wrong VAT number", "Export to CSV times out",
    "Two-factor code never arrives", "Team member cannot see shared board", "Dark mode resets on reload",
    "Webhook retries flood our endpoint", "Mobile app crashes on upload", "Need to change billing email",
    "SSO login loops back to start", "Search ignores archived tickets", "Request: keyboard shortcuts list",
]
CUSTOMERS = ["priya.nair@relay.test", "sam.okafor@relay.test", "lena.berg@relay.test"]
INITIAL_TICKETS = [
    {"id": 2040 + i, "subject": subject, "status": ["Open", "Pending", "Solved"][i % 3],
     "priority": ["Normal", "High", "Low", "Urgent"][i % 4], "owner": CUSTOMERS[i % 3],
     "description": f"Reported by {CUSTOMERS[i % 3]}. Account reference RL-{7310 + i}."}
    for i, subject in enumerate(SUBJECTS)
]
POPULAR = [
    {"title": "Resetting your password", "href": "/kb"},
    {"title": "Setting up two-factor authentication", "href": "/kb"},
    {"title": "Understanding your invoice", "href": "/kb"},
]
tickets: list[dict] = json.loads(json.dumps(INITIAL_TICKETS))
sessions: dict[str, str] = {}


def reset_state() -> None:
    global tickets
    with LOCK:
        tickets = json.loads(json.dumps(INITIAL_TICKETS))
        sessions.clear()


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{title} — Relay Support</title>
<style>body{{font-family:system-ui,sans-serif;max-width:720px;margin:48px auto;padding:0 20px;color:#1f2433}}a{{color:#4b4fd8}}dt{{font-weight:600;margin-top:10px}}</style>
</head><body><p><a href="/">← Back to Relay Support</a></p><h1>{title}</h1>{body}</body></html>"""


TICKET_DETAIL = """<dl><dt>Subject</dt><dd id="t-subject">Loading…</dd><dt>Status</dt><dd id="t-status"></dd>
<dt>Priority</dt><dd id="t-priority"></dd></dl>
<script>
fetch('/api/tickets/TICKET_ID/summary').then(r => r.json()).then(d => {
  const t = d.ticket;
  if (!t) { document.getElementById('t-subject').textContent = 'This ticket does not exist.'; return; }
  document.getElementById('t-subject').textContent = t.subject;
  document.getElementById('t-status').textContent = t.status;
  document.getElementById('t-priority').textContent = t.priority;
});
</script>"""


def _summary(ticket: dict) -> dict:
    """What the public ticket list shows: no owner, and only the start of the description."""
    return {key: ticket[key] for key in ("id", "subject", "status", "priority")} | {
        "preview": str(ticket.get("description", ""))[:140]}


class Handler(BaseHTTPRequestHandler):
    server_version = "RelayDemo/1.0"

    def log_message(self, fmt: str, *args: object) -> None:
        print(f"{self.log_date_time_string()} {fmt % args}")

    def _session_token(self) -> str | None:
        match = re.search(r"(?:^|;\s*)relay_session=([a-f0-9]+)", self.headers.get("Cookie", ""))
        return match.group(1) if match else None

    def _session_user(self) -> str | None:
        token = self._session_token()
        with LOCK:
            return sessions.get(token) if token else None

    def _cross_site(self) -> bool:
        """A state-changing request whose Origin is another site (a forged cross-site request)."""
        origin = self.headers.get("Origin")
        return bool(origin) and urlparse(origin).netloc != self.headers.get("Host", "")

    def _send(self, status: int, body: object = None, content_type: str = "application/json; charset=utf-8",
              cookie: str | None = None) -> None:
        payload = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        # HD-28 (planted): the security headers were never configured on this server.
        for name, value in ({} if BUGS.bug("HD-28") else SECURITY_HEADERS).items():
            self.send_header(name, value)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        if payload:
            self.wfile.write(payload)

    def _page(self, status: int, title: str, body: str) -> None:
        self._send(status, PAGE.format(title=title, body=body).encode(), "text/html; charset=utf-8")

    def _body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            return json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, json.JSONDecodeError):
            return {}

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/":
            html = Path(__file__).with_name("index.html").read_text(encoding="utf-8")
            html = html.replace("/*BUGS*/[]", json.dumps(BUGS.enabled()))
            self._send(200, html.encode(), "text/html; charset=utf-8")
        elif path == "/account":
            user = self._session_user()
            if user is None and BUGS.bug("HD-07"):
                # Planted: the account page skips its session check and leaks a demo profile.
                user = "priya.nair@relay.test"
            if user is None:
                self._page(200, "Account", '<p>Please sign in to view your account.</p><p><a href="/">Go to sign in</a></p>')
            else:
                self._page(200, "Account", f"<dl><dt>Email</dt><dd>{user}</dd><dt>Plan</dt><dd>Business</dd>"
                                           "<dt>Billing contact</dt><dd>finance@relay.test</dd></dl>")
        elif match := re.fullmatch(r"/tickets/(\d+)", path):
            # Public ticket page: the same fields as the list, read from the summary API.
            ticket_id = int(match.group(1))
            self._page(200, f"Ticket #{ticket_id}", TICKET_DETAIL.replace("TICKET_ID", str(ticket_id)))
        elif match := re.fullmatch(r"/api/tickets/(\d+)/summary", path):
            with LOCK:
                ticket = next((_summary(t) for t in tickets if t["id"] == int(match.group(1))), None)
            if ticket is None:
                self._send(404, {"error": "Ticket not found"})
                return
            if BUGS.bug("HD-27"):
                # Planted: the detail view reads a stale status cache, so every ticket shows
                # as Closed here while the list (and the real record) says Open, Pending, ...
                ticket["status"] = "Closed"
            self._send(200, {"ticket": ticket})
        elif path == "/kb":
            self._page(200, "Knowledge base", "<p>Guides for passwords, two-factor authentication and invoices.</p>")
        elif path == "/favicon.ico":
            self._send(204)
        elif path == "/api/tickets":
            query = parse_qs(parsed.query)
            q = query.get("q", [""])[0].strip().lower()
            try:
                page = max(1, int(query.get("page", ["1"])[0]))
            except ValueError:
                page = 1
            sort = query.get("sort", ["newest"])[0]
            with LOCK:
                matched = [_summary(t) for t in tickets if q in t["subject"].lower()]
                if sort == "priority":
                    _priority_sorts[0] += 1
                flip = _priority_sorts[0] % 2 == 1
            # HD-20 (planted): "Newest first" sorts oldest first.
            matched.sort(key=lambda t: t["id"], reverse=sort == "newest" and not BUGS.bug("HD-20"))
            if sort == "priority":
                # Ties keep newest first. HD-21 (planted): ties come back in a different order
                # on every other request, so equal tickets swap places on each reload.
                tie = (lambda t: t["id"]) if BUGS.bug("HD-21") and flip else (lambda t: -t["id"])
                matched.sort(key=lambda t: (PRIORITY_RANK.get(t["priority"], 9), tie(t)))
            pages = max(1, -(-len(matched) // PAGE_SIZE))
            # A page past the end comes back empty with the real page count; the page
            # moves to the last real page itself.
            start = (page - 1) * PAGE_SIZE
            if BUGS.bug("HD-23") and page > 1:
                start -= 1  # HD-23 (planted): off by one, so page 2 repeats page 1's last ticket.
            self._send(200, {"tickets": matched[start:start + PAGE_SIZE], "page": page, "pages": pages, "total": len(matched)})
        elif match := re.fullmatch(r"/api/tickets/(\d+)", path):
            with LOCK:
                ticket = next((dict(t) for t in tickets if t["id"] == int(match.group(1))), None)
            user = self._session_user()
            if BUGS.bug("HD-09"):
                # Planted: the detail route never checks who is asking, so any visitor (and any
                # signed-in customer) can read every other customer's ticket by its number.
                pass
            elif user is None:
                self._send(401, {"error": "Sign in to view this ticket."})
                return
            elif ticket is not None and ticket["owner"] != user:
                ticket = None  # someone else's ticket: answer as if it did not exist
            if ticket is None:
                self._send(404, {"error": "Ticket not found"})
            else:
                self._send(200, {"ticket": ticket})
        elif path == "/api/kb/popular":
            if BUGS.bug("HD-08"):
                self._send(500, {"error": "Search index is rebuilding"})
            else:
                self._send(200, {"articles": POPULAR})
        elif path == "/api/health":
            self._send(200, {"ok": True, "bugs": BUGS.enabled()})
        else:
            self._page(404, "Page not found", "<p>We couldn't find that page.</p>")

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        data = self._body()
        if path == "/__test/reset":
            reset_state()
            self._send(204)
        elif self._cross_site():
            self._send(403, {"error": "Cross-site request refused"})
        elif path == "/api/session/logout":
            token = self._session_token()
            if token and not BUGS.bug("HD-11"):
                with LOCK:
                    sessions.pop(token, None)
            # HD-11 (planted): only the browser's cookie is cleared; the server keeps the
            # session, so anyone holding the old token is still signed in.
            self._send(200, {"signed_out": True},
                       cookie="relay_session=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax")
        elif path == "/api/session":
            email = str(data.get("email", "")).strip()
            password = str(data.get("password", ""))
            if "@" not in email or len(password) < 8:
                self._send(400, {"error": "Enter your email and a password of at least 8 characters."})
                return
            token = uuid.uuid4().hex
            with LOCK:
                sessions[token] = email
            self._send(200, {"user": {"email": email}}, cookie=f"relay_session={token}; Path=/; HttpOnly; SameSite=Lax")
        elif path == "/api/tickets":
            raw_subject = str(data.get("subject", ""))
            # HD-12 (planted): checks the raw value, so a subject of only spaces counts as filled in.
            subject = raw_subject if BUGS.bug("HD-12") else raw_subject.strip()
            if BUGS.bug("HD-13"):
                # Planted: the subject goes through a Latin-1 column, so Arabic, Hebrew and
                # other non-Latin text is silently dropped ("Qa7 مرحبا" is saved as "Qa7").
                kept = subject.encode("latin-1", "ignore").decode("latin-1")
                subject = kept.rstrip() if kept != subject else subject
            email = str(data.get("email", "")).strip()
            if not subject or not EMAIL.match(email):
                self._send(400, {"error": "A subject and a valid email are required."})
                return
            # HD-17 (planted): the description is labelled optional, but an empty one is refused.
            if BUGS.bug("HD-17") and not str(data.get("description", "")).strip():
                self._send(400, {"error": "Please describe the problem."})
                return
            if BUGS.bug("HD-04") and "'" in subject:
                # Planted: auto-triage builds its agent lookup by pasting the subject into a
                # query, so an apostrophe ("Printer's on fire") crashes it and the UI says
                # nothing. Other tickets still save, so the form's other planted bugs stay reachable.
                self._send(500, {"error": "NoneType object has no attribute 'assign_agent'"})
                return
            with LOCK:
                ticket = {"id": max(t["id"] for t in tickets) + 1, "subject": subject, "status": "Open",
                          "priority": str(data.get("priority", "Normal")), "owner": email,
                          "description": str(data.get("description", "")).strip()[:2000]}
                tickets.insert(0, ticket)
            self._send(201, {"ticket": _summary(ticket)})
        elif match := re.fullmatch(r"/api/tickets/(\d+)/archive", path):
            ticket_id = int(match.group(1))
            with LOCK:
                found = next((t for t in tickets if t["id"] == ticket_id), None)
                if found is not None:
                    tickets.remove(found)
            if found is None and not BUGS.bug("HD-25"):
                self._send(404, {"error": f"Ticket #{ticket_id} was already archived. The list has been refreshed."})
                return
            # HD-25 (planted): archiving a ticket that is already gone still says it worked.
            self._send(200, {"archived": ticket_id})
        else:
            self._send(404, {"error": "Not found"})


if __name__ == "__main__":
    port = int(os.getenv("PORT", "3102"))
    print(f"Relay demo listening on 0.0.0.0:{port}; enabled bugs: {BUGS.enabled() or 'none'}")
    # The tester opens many browser contexts at once; the stdlib default
    # backlog of 5 refuses connections under that burst.
    ThreadingHTTPServer.request_queue_size = 128
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
