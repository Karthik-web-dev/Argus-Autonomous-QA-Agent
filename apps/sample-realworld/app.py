"""Small, resettable Conduit-inspired target for Argus development.

Planted functional bugs (all off unless named in ``BUGS``; ``BUGS=DEMO`` turns all on):

    BUG-FN-01  BE  favoriting adds 2 instead of 1
    BUG-FN-02  BE  sign-up accepts an invalid email address
    BUG-FN-03  BE  signing in with an apostrophe in the username returns HTTP 500
    BUG-FN-04  BE  saving an edit drops the story's last topic
    BUG-FN-05  BE  page 2 of the feed repeats page 1's last story
    BUG-FN-06  FE  the comment count does not update after posting a comment
    BUG-FN-07  FE  closing the edit dialog silently discards unsaved changes
    BUG-FN-08  FE  publishing with an empty title shows no validation message
    BUG-FN-09  FE  a deleted story stays visible in the feed
    BUG-NW-01  BE  bookmarking a story returns HTTP 500 behind a success toast
    BUG-NW-02  BE  the story feed shows stale pre-edit data after updating a story
    BUG-NW-03  BE  a favorite is committed twice after a short delay
    BUG-NW-04  FE  double-clicking Publish story creates duplicate stories
    BUG-A11Y-01 FE  card Delete button is display:none until hovered (unreachable by keyboard)
    BUG-TM-01  FE  feed loading spinner never resolves
    BUG-TM-02  FE  comment list updates silently without aria-live
    BUG-VS-01  FE  profile canvas stats chart goes stale after updates
    BUG-SEC-01 BE  /login?next= forwards to any address, including other sites (open redirect)
    BUG-SEC-02 BE  state-changing requests from another site are accepted (no CSRF origin check)

The FE bugs are switched in index.html from the ``bugs`` list that /api/stories returns.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse


class BugRegistry:
    """Feature flags for deterministic planted defects; unset means clean."""

    def __init__(self, raw: str = "") -> None:
        self.flags = {flag.strip().upper() for flag in raw.split(",") if flag.strip()}

    def bug(self, bug_id: str) -> bool:
        return bug_id.upper() in self.flags or "DEMO" in self.flags


ALL_BUGS = ("BUG-FN-01", "BUG-FN-02", "BUG-FN-03", "BUG-FN-04", "BUG-FN-05",
            "BUG-FN-06", "BUG-FN-07", "BUG-FN-08", "BUG-FN-09",
            "BUG-NW-01", "BUG-NW-02", "BUG-NW-03", "BUG-NW-04",
            "BUG-A11Y-01", "BUG-TM-01", "BUG-TM-02", "BUG-VS-01",
            "BUG-SEC-01", "BUG-SEC-02")
PAGE_SIZE = 5
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

BUGS = BugRegistry(os.getenv("BUGS", ""))
LOCK = threading.RLock()


def _story(slug, title, description, body, tags, author, favorites, comments=()):
    return {"slug": slug, "title": title, "description": description, "body": body, "tagList": list(tags),
            "author": author, "favoritesCount": favorites, "favorited": False, "bookmarked": False,
            "comments": [{"id": i + 1, "author": a, "body": b} for i, (a, b) in enumerate(comments)]}


INITIAL_ARTICLES = [
    _story("welcome-to-the-workbench", "Welcome to the Workbench", "A small place to share what you are building.",
           "Welcome! This sample keeps its stories in memory so every run starts clean.",
           ["welcome", "community"], "Mira Chen", 4, [("Jon Bell", "Glad this exists."), ("Asha Rao", "Nice and quiet.")]),
    _story("notes-from-a-quiet-garden", "Notes from a Quiet Garden", "A few lessons from tending a city balcony garden.",
           "Start with the light you have, then choose plants that suit it.", ["life", "ideas"], "Jon Bell", 9,
           [("Mira Chen", "Basil loves my balcony.")]),
    _story("shipping-small-changes", "Shipping Small Changes", "Why the smallest useful release is often the best one.",
           "A small change is easier to review, understand, and improve.", ["engineering", "workflow"], "Asha Rao", 12),
    _story("reading-slowly", "Reading Slowly", "What changed when I read one book a month.",
           "Fewer books, more notes, better memory.", ["life", "books"], "Mira Chen", 3),
    _story("the-case-for-boring-tools", "The Case for Boring Tools", "Stable tools leave more room for the work.",
           "Pick the tool your team already understands.", ["engineering", "ideas"], "Jon Bell", 7),
    _story("walking-meetings", "Walking Meetings", "Thinking better on the move.",
           "Two people, one route, no slides.", ["workflow", "life"], "Asha Rao", 5),
    _story("a-year-of-sketching", "A Year of Sketching", "Five minutes a day, every day.",
           "The first hundred sketches are the hardest.", ["ideas", "community"], "Mira Chen", 8),
    _story("fixing-the-kettle", "Fixing the Kettle", "A small repair and what it taught me.",
           "Most things can be fixed with patience and a screwdriver.", ["life"], "Jon Bell", 2),
]
INITIAL_USERS = {"mira": {"username": "mira", "email": "mira@example.com", "password": "workbench1"}}

articles: list[dict] = []
users: dict[str, dict] = {}
current_user: str | None = None
stale_summaries: dict[str, dict] = {}


def reset_state() -> None:
    global articles, users, current_user, stale_summaries
    with LOCK:
        articles = json.loads(json.dumps(INITIAL_ARTICLES))
        users = json.loads(json.dumps(INITIAL_USERS))
        current_user = None
        stale_summaries = {}


reset_state()


def _summary(story: dict) -> dict:
    summary = {key: value for key, value in story.items() if key != "comments"}
    summary["commentsCount"] = len(story["comments"])
    return summary


def _topics(raw: object) -> list[str]:
    if isinstance(raw, list):
        return [str(item).strip() for item in raw if str(item).strip()]
    return [item.strip() for item in str(raw or "").split(",") if item.strip()]


def _find(slug: str) -> dict | None:
    return next((item for item in articles if item["slug"] == slug), None)


# Sent with every response. The pages use inline script and style.
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                               "style-src 'self' 'unsafe-inline'; img-src * data:; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}


class Handler(BaseHTTPRequestHandler):
    server_version = "WorkbenchSample/2.0"

    def log_message(self, fmt: str, *args: object) -> None:
        print(f"{self.log_date_time_string()} {fmt % args}")

    def _send(self, status: int, body: object = None, content_type: str = "application/json; charset=utf-8") -> None:
        payload = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)
        self.end_headers()
        if payload:
            self.wfile.write(payload)

    def _redirect(self, location: str) -> None:
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _refuse_cross_site(self) -> bool:
        """Answer 403 to a state-changing request sent from another site; True if refused."""
        origin = self.headers.get("Origin")
        if BUGS.bug("BUG-SEC-02") or not origin or urlparse(origin).netloc == self.headers.get("Host", ""):
            return False  # BUG-SEC-02 (planted): no origin check at all
        self._send(403, {"error": "Cross-site request refused"})
        return True

    def _body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            data = json.loads(self.rfile.read(length) or b"{}")
            return data if isinstance(data, dict) else {}
        except (ValueError, json.JSONDecodeError):
            return {}

    # ------------------------------------------------------------------ GET

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        if parsed.path in {"/", "/profile"}:
            self._send(200, Path(__file__).with_name("index.html").read_bytes(), "text/html; charset=utf-8")
        elif parsed.path == "/login":
            # Links from emails land on /login?next=<page>; there is no separate sign-in page,
            # so it forwards to the page they asked for.
            target = query.get("next", ["/"])[0] or "/"
            local = target.startswith("/") and not target.startswith("//") and "\\" not in target
            # BUG-SEC-01 (planted): any address is followed, so a crafted link sends people off-site.
            self._redirect(target if local or BUGS.bug("BUG-SEC-01") else "/")
        elif parsed.path == "/api/stories":
            tag = query.get("topic", [""])[0].lower()
            try:
                page = max(1, int(query.get("page", ["1"])[0]))
            except ValueError:
                page = 1
            with LOCK:
                matching = [s for s in articles if not tag or tag in [t.lower() for t in s["tagList"]]]
                pages = max(1, -(-len(matching) // PAGE_SIZE))
                start = (page - 1) * PAGE_SIZE
                if BUGS.bug("BUG-FN-05") and page > 1:
                    start -= 1  # off by one: the previous page's last story comes back
                page_items = [
                    stale_summaries.get(s["slug"], _summary(s))
                    if BUGS.bug("BUG-NW-02") else _summary(s)
                    for s in matching[start:start + PAGE_SIZE]
                ]
                self._send(200, {
                    "stories": page_items,
                    "page": page, "pages": pages, "total": len(matching),
                    "currentUser": current_user, "demoMode": bool(BUGS.flags),
                    "bugs": [bug_id for bug_id in ALL_BUGS if BUGS.bug(bug_id)],
                })
        elif match := re.fullmatch(r"/api/stories/([^/]+)", parsed.path):
            with LOCK:
                story = _find(unquote(match.group(1)))
                if story is None:
                    self._send(404, {"error": "Story not found"})
                else:
                    self._send(200, {"story": {**_summary(story), "comments": story["comments"]}})
        elif parsed.path == "/api/topics":
            with LOCK:
                topics = sorted({tag for story in articles for tag in story["tagList"]})
            self._send(200, {"topics": topics})
        elif parsed.path == "/api/stats":
            with LOCK:
                stats = {
                    "stories": len(articles),
                    "favorites": sum(int(story["favoritesCount"]) for story in articles),
                    "comments": sum(len(story["comments"]) for story in articles),
                    "authors": len({story["author"] for story in articles}),
                    "currentUser": current_user,
                    "bugs": [bug_id for bug_id in ALL_BUGS if BUGS.bug(bug_id)],
                }
            self._send(200, stats)
        elif parsed.path == "/api/health":
            self._send(200, {"ok": True, "bugs": [bug_id for bug_id in ALL_BUGS if BUGS.bug(bug_id)]})
        else:
            self._send(404, {"error": "Not found"})

    # ----------------------------------------------------------------- POST

    def do_POST(self) -> None:  # noqa: N802
        global current_user
        parsed = urlparse(self.path)
        if parsed.path == "/__test/reset":
            reset_state()
            self._send(204)
            return
        if self._refuse_cross_site():
            return
        data = self._body()
        if parsed.path == "/api/users":
            username = str(data.get("username", "")).strip()
            email = str(data.get("email", "")).strip()
            password = str(data.get("password", ""))
            errors = {}
            if not username:
                errors["username"] = "Choose a username."
            if not BUGS.bug("BUG-FN-02") and not EMAIL.match(email):
                errors["email"] = "Enter a valid email address."
            if len(password) < 8:
                errors["password"] = "Use at least 8 characters."
            with LOCK:
                if username.lower() in users:
                    errors["username"] = "That username is taken."
                if errors:
                    self._send(422, {"errors": errors})
                    return
                users[username.lower()] = {"username": username, "email": email, "password": password}
                current_user = username
            self._send(201, {"user": {"username": username, "email": email}})
            return
        if parsed.path == "/api/auth/session":
            username = str(data.get("username", "")).strip()
            password = str(data.get("password", ""))
            if not username or not password:
                self._send(400, {"error": "Enter your username and password."})
                return
            if BUGS.bug("BUG-FN-03") and "'" in username:
                # Emulates a username pasted into a query string unescaped.
                self._send(500, {"error": "Internal Server Error"})
                return
            with LOCK:
                user = users.get(username.lower())
                if user is None or user["password"] != password:
                    self._send(401, {"error": "Wrong username or password."})
                    return
                current_user = user["username"]
            self._send(200, {"user": {"username": user["username"]}})
            return
        if parsed.path == "/api/stories":
            title = str(data.get("title", "")).strip()
            if not title:
                self._send(400, {"error": "A story title is required."})
                return
            if BUGS.bug("BUG-NW-04"):
                # Keep the slow response window open so rapid double submits each commit a copy.
                time.sleep(0.12)
            with LOCK:
                base = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-") or f"story-{int(time.time())}"
                slug, n = base, 2
                while _find(slug):
                    slug, n = f"{base}-{n}", n + 1
                story = _story(slug, title, str(data.get("description", "")).strip(),
                               str(data.get("body", "")).strip(), _topics(data.get("topics")),
                               current_user or "Guest Writer", 0)
                articles.insert(0, story)
            self._send(201, {"story": _summary(story)})
            return
        if match := re.fullmatch(r"/api/stories/([^/]+)/bookmark", parsed.path):
            if BUGS.bug("BUG-NW-01"):
                self._send(500, {"error": "Bookmark service unavailable"})
                return
            with LOCK:
                story = _find(unquote(match.group(1)))
                if story is None:
                    self._send(404, {"error": "Story not found"})
                    return
                story["bookmarked"] = not story.get("bookmarked", False)
                self._send(200, {"story": _summary(story), "bookmarked": story["bookmarked"]})
            return
        if match := re.fullmatch(r"/api/stories/([^/]+)/favorite", parsed.path):
            with LOCK:
                story = _find(unquote(match.group(1)))
                if story is None:
                    self._send(404, {"error": "Story not found"})
                    return
                story["favoritesCount"] += 2 if BUGS.bug("BUG-FN-01") else 1
                story["favorited"] = True
            if BUGS.bug("BUG-NW-03"):
                # Emulate a duplicate commit that can appear when a request is
                # submitted twice before the UI receives the first response.
                time.sleep(0.12)
                with LOCK:
                    story["favoritesCount"] += 1
            self._send(200, {"story": _summary(story)})
            return
        if match := re.fullmatch(r"/api/stories/([^/]+)/comments", parsed.path):
            body = str(data.get("body", "")).strip()
            if not body:
                self._send(400, {"error": "Write a comment first."})
                return
            with LOCK:
                story = _find(unquote(match.group(1)))
                if story is None:
                    self._send(404, {"error": "Story not found"})
                    return
                comment = {"id": max((c["id"] for c in story["comments"]), default=0) + 1,
                           "author": current_user or "Guest Reader", "body": body}
                story["comments"].append(comment)
                count = len(story["comments"])
            self._send(201, {"comment": comment, "commentsCount": count})
            return
        self._send(404, {"error": "Not found"})

    # ------------------------------------------------------------ PUT / DELETE

    def do_PUT(self) -> None:  # noqa: N802
        match = re.fullmatch(r"/api/stories/([^/]+)", urlparse(self.path).path)
        if not match:
            self._send(404, {"error": "Not found"})
            return
        if self._refuse_cross_site():
            return
        data = self._body()
        title = str(data.get("title", "")).strip()
        if not title:
            self._send(400, {"error": "A story title is required."})
            return
        with LOCK:
            slug = unquote(match.group(1))
            story = _find(slug)
            if story is None:
                self._send(404, {"error": "Story not found"})
                return
            if BUGS.bug("BUG-NW-02"):
                # Keep serving the pre-edit summary from /api/stories after update succeeds.
                stale_summaries.setdefault(slug, _summary(story))
            tags = _topics(data.get("topics"))
            if BUGS.bug("BUG-FN-04"):
                tags = tags[:-1]  # the last topic is lost on save
            story.update(title=title, description=str(data.get("description", "")).strip(),
                         body=str(data.get("body", "")).strip(), tagList=tags)
            self._send(200, {"story": _summary(story)})

    def do_DELETE(self) -> None:  # noqa: N802
        global articles
        match = re.fullmatch(r"/api/stories/([^/]+)", urlparse(self.path).path)
        if not match:
            self._send(404, {"error": "Not found"})
            return
        if self._refuse_cross_site():
            return
        with LOCK:
            slug = unquote(match.group(1))
            if _find(slug) is None:
                self._send(404, {"error": "Story not found"})
                return
            articles = [item for item in articles if item["slug"] != slug]
        self._send(204)


if __name__ == "__main__":
    port = int(os.getenv("PORT", "3100"))
    print(f"Workbench sample listening on 0.0.0.0:{port}; enabled bug flags: {sorted(BUGS.flags)}")
    # Parallel Argus workers open several browser contexts at once; the default listen
    # backlog (5) would refuse some of their connections.
    ThreadingHTTPServer.request_queue_size = 128
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
