"""Pantry: a small storefront with planted defects for Argus demos."""
from __future__ import annotations

import json
import os
import re
import ssl
import sys
import threading
import time
import uuid
from html import escape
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


ALL_BUGS = ["SH-01", "SH-02", "SH-03", "SH-04", "SH-05", "SH-06", "SH-07", "SH-08", "SH-09",
            "SH-10", "SH-11", "SH-12", "SH-13", "SH-14", "SH-15", "SH-16", "SH-17", "SH-18", "SH-19", "SH-20", "SH-21", "SH-22",
            "SH-23", "SH-24", "SH-25", "SH-26"]
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
newsletter: list[str] = []
BUGS = BugRegistry(os.getenv("BUGS"))
LOCK = threading.RLock()
# Sent with every response. The pages use inline script and style.
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                               "style-src 'self' 'unsafe-inline'; img-src * data:; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}
PRODUCTS = [
    {"slug": "oat-milk", "name": "Oat Milk", "price": 4.50, "color": "#e9d8b4"},
    {"slug": "sourdough-loaf", "name": "Sourdough Loaf", "price": 6.25, "color": "#c99a5b"},
    {"slug": "cold-brew", "name": "Cold Brew Coffee", "price": 8.00, "color": "#5b3a29"},
    {"slug": "honey-jar", "name": "Wildflower Honey", "price": 11.75, "color": "#f2b134"},
]
COUPONS = {"SAVE10": 10}
carts: dict[str, dict[str, int]] = {}
saved_baskets: dict[str, int] = {}
orders: list[dict] = []


def reset_state() -> None:
    with LOCK:
        carts.clear()
        saved_baskets.clear()
        orders.clear()
        newsletter.clear()


def cart_view(sid: str) -> dict:
    with LOCK:
        cart = dict(carts.get(sid, {}))
    items = []
    for product in PRODUCTS:
        qty = cart.get(product["slug"], 0)
        if qty:
            items.append({"slug": product["slug"], "name": product["name"], "price": product["price"], "qty": qty})
    if BUGS.bug("SH-02"):
        # Planted: the total ignores quantity, so repeat adds are undercharged.
        total = sum(item["price"] for item in items)
    else:
        total = sum(item["price"] * item["qty"] for item in items)
    return {"items": items, "count": sum(item["qty"] for item in items), "total": round(total, 2)}


def product_svg(product: dict) -> bytes:
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" width="240" height="160" viewBox="0 0 240 160">'
        f'<rect width="240" height="160" rx="12" fill="{product["color"]}"/>'
        '<circle cx="120" cy="80" r="38" fill="#ffffff55"/>'
        f'<text x="120" y="148" font-family="sans-serif" font-size="14" text-anchor="middle" fill="#1d2420">{product["name"]}</text>'
        "</svg>"
    ).encode()


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{title} — Pantry</title>
<style>body{{font-family:system-ui,sans-serif;max-width:720px;margin:48px auto;padding:0 20px;color:#1d2420}}a{{color:#2f6f4f}}</style>
</head><body><p><a href="/">← Back to Pantry</a></p><h1>{title}</h1><p>{body}</p></body></html>"""


class Handler(BaseHTTPRequestHandler):
    server_version = "PantryDemo/1.0"

    def log_message(self, fmt: str, *args: object) -> None:
        print(f"{self.log_date_time_string()} {fmt % args}")

    def _sid(self) -> tuple[str, bool]:
        match = re.search(r"(?:^|;\s*)pantry_sid=([a-f0-9]+)", self.headers.get("Cookie", ""))
        return (match.group(1), False) if match else (uuid.uuid4().hex, True)

    def _https(self) -> bool:
        return isinstance(self.connection, ssl.SSLSocket)

    def _send(self, status: int, body: object = None, content_type: str = "application/json; charset=utf-8") -> None:
        payload = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
        sid, fresh = self._sid()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)
        if fresh:
            # Each browser context gets its own cart so parallel tests never collide.
            # SH-23 (planted): the basket session cookie is set with no protection flags, so any
            # script on the page can read it and other sites' requests carry it.
            flags = "" if BUGS.bug("SH-23") else "; HttpOnly; SameSite=Lax" + ("; Secure" if self._https() else "")
            self.send_header("Set-Cookie", f"pantry_sid={sid}; Path=/{flags}")
        self.end_headers()
        if payload:
            self.wfile.write(payload)

    def _page(self, status: int, title: str, body: str) -> None:
        self._send(status, PAGE.format(title=title, body=body).encode(), "text/html; charset=utf-8")

    def _cross_site(self) -> bool:
        """A state-changing request whose Origin is another site (a forged cross-site request)."""
        origin = self.headers.get("Origin")
        return bool(origin) and urlparse(origin).netloc != self.headers.get("Host", "")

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
        elif path == "/deals" and not BUGS.bug("SH-07"):
            self._page(200, "Today's deals", "Use code SAVE10 at checkout for 10% off your basket.")
        elif path == "/orders":
            if not BUGS.bug("SH-12"):
                self._page(200, "Your orders", "Please sign in to see your order history.")
                return
            # Planted: the order-history page skips its sign-in check and lists every
            # customer's orders to anyone who follows the "My orders" link.
            with LOCK:
                rows = "".join(f"<li>Order #{o['id']}: {escape(o['name'])} &lt;{escape(o['email'])}&gt;, "
                               f"{o['cart']['count']} items</li>" for o in orders)
            self._page(200, "Your orders", f"Recent orders:</p><ul>{rows or '<li>No orders yet.</li>'}</ul><p>")
        elif path == "/help":
            self._page(200, "Help", "Orders ship within two working days. Contact help@pantry.test with questions.")
        elif match := re.fullmatch(r"/products/([^/]+)", path):
            product = next((item for item in PRODUCTS if item["slug"] == match.group(1)), None)
            if product is not None:
                self._page(200, product["name"], f"${product['price']:.2f}. Add it to your basket from the shop page.")
            elif BUGS.bug("SH-25"):
                # SH-25 (planted): the product template renders nothing when there is no product.
                self._send(404, b"<!doctype html><html lang='en'><head><title>Pantry</title></head><body></body></html>",
                           "text/html; charset=utf-8")
            else:
                self._page(404, "Product not found", "We don't sell that product. It may have been removed.")
        elif path == "/favicon.ico":
            self._send(204)
        elif match := re.fullmatch(r"/static/img/([a-z-]+)\.svg", path):
            product = next((item for item in PRODUCTS if item["slug"] == match.group(1)), None)
            if product is None:
                self._send(404, {"error": "Image not found"})
            else:
                self._send(200, product_svg(product), "image/svg+xml")
        elif path == "/api/products":
            query = parse_qs(parsed.query)
            q = query.get("q", [""])[0].strip().lower()
            try:
                limit = int(query.get("limit", ["24"])[0])
            except ValueError:
                limit = 24
            if limit > 100 and BUGS.bug("SH-19"):
                # SH-19 (planted): the page size is used to pre-allocate a render buffer, and a
                # big one (?limit=500) crashes the request instead of being capped at 100.
                self._send(500, {"error": "MemoryError: cannot allocate product page buffer"})
                return
            limit = min(max(1, limit), 100)
            if BUGS.bug("SH-20") and "%" in q:
                # SH-20 (planted): the term goes through %-formatting, so a "%" in a search crashes it.
                self._send(500, {"error": "ValueError: unsupported format character 'z' (0x7a)"})
                return
            if BUGS.bug("SH-11") and "'" in q:
                # Planted: the search term is pasted into a SQL string, so a quote breaks it.
                self._send(500, {"error": "sqlite3.OperationalError: unrecognized token: \"'\" (near the search term)"})
                return
            products = []
            for product in PRODUCTS:
                if q and q not in product["name"].lower():
                    continue
                image = f"/static/img/{product['slug']}.svg"
                if BUGS.bug("SH-01") and product["slug"] == "sourdough-loaf":
                    image = "/static/img/sourdough-loaf.png"  # Planted: asset was never uploaded.
                if BUGS.bug("SH-24") and product["slug"] == "cold-brew":
                    # SH-24 (planted): a hard-coded http:// address. It works on the http build;
                    # on https the browser treats it as mixed content.
                    image = f"http://{self.headers.get('Host', '')}{image}"
                products.append({**{k: product[k] for k in ("slug", "name", "price")}, "image": image})
            self._send(200, {"products": products[:limit]})
        elif path == "/api/cart":
            self._send(200, cart_view(self._sid()[0]))
        elif path == "/api/health":
            self._send(200, {"ok": True, "bugs": BUGS.enabled()})
        else:
            self._page(404, "Page not found", "We couldn't find that page.")

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        sid = self._sid()[0]
        data = self._body()
        if path == "/__test/reset":
            reset_state()
            self._send(204)
        elif self._cross_site():
            self._send(403, {"error": "Cross-site request refused"})
        elif path == "/api/cart":
            slug = str(data.get("slug", ""))
            if not any(product["slug"] == slug for product in PRODUCTS):
                self._send(404, {"error": "Unknown product"})
                return
            qty = data.get("qty", 1)
            whole = isinstance(qty, int) and not isinstance(qty, bool)
            if not BUGS.bug("SH-13") and not (whole and 1 <= qty <= 99):
                # Refused in a 200 body, like saved baskets: a 4xx would also log a console error.
                self._send(200, {"error": "Quantity must be a whole number from 1 to 99."})
                return
            if not isinstance(qty, (int, float)) or isinstance(qty, bool):
                qty = 1
            with LOCK:
                cart = carts.setdefault(sid, {})
                # SH-13 (planted): any number is added as-is, so -42 or 1.5 lands in the basket.
                cart[slug] = cart.get(slug, 0) + qty
            self._send(200, cart_view(sid))
        elif path == "/api/newsletter":
            email = str(data.get("email", "")).strip()
            # SH-14 (planted): only checks that something was typed, so "not-an-email" subscribes.
            valid = bool(email) if BUGS.bug("SH-14") else bool(EMAIL.match(email))
            if not valid:
                self._send(200, {"error": "Enter a valid email address, like name@example.com."})
                return
            with LOCK:
                newsletter.append(email)
            self._send(201, {"subscribed": email})
        elif path == "/api/saved-baskets":
            with LOCK:
                empty = not any(carts.get(sid, {}).values())
            if empty and not BUGS.bug("SH-09"):
                # Refused with a message on the page (a 4xx would also log a console error).
                self._send(200, {"saved": None, "error": "Your basket is empty. Add something before saving it."})
                return
            with LOCK:
                saved_baskets[sid] = saved_baskets.get(sid, 0) + 1
                saved = saved_baskets[sid]
            self._send(201, {"saved": saved})
        elif path == "/api/coupon":
            if BUGS.bug("SH-26"):
                time.sleep(4)  # SH-26 (planted): every code is looked up in an unindexed table.
            code = str(data.get("code", "")).strip().upper()
            if code in COUPONS:
                self._send(200, {"valid": True, "discount": {"percent": COUPONS[code]}})
            else:
                self._send(200, {"valid": False, "message": "That coupon code isn't recognised."})
        elif path == "/api/orders":
            name = str(data.get("name", "")).strip()
            email = str(data.get("email", "")).strip()
            if not name or "@" not in email:
                self._send(400, {"error": "Enter your name and a valid email address."})
                return
            if BUGS.bug("SH-03"):
                # Planted: the inventory call fails, but the UI still reports success.
                self._send(500, {"error": "Inventory service unavailable"})
                return
            if BUGS.bug("SH-15"):
                # Planted: the name is stored through a Latin-1 column, so "Zoë" comes back "ZoÃ«".
                name = name.encode("utf-8").decode("latin-1")
            with LOCK:
                order = {"id": len(orders) + 1001, "name": name, "email": email, "cart": cart_view(sid)}
                orders.append(order)
                carts.pop(sid, None)
            self._send(201, {"order": {"id": order["id"], "name": name}})
        else:
            self._send(404, {"error": "Not found"})


def enable_tls(server: ThreadingHTTPServer) -> None:
    """Serve https with the self-signed localhost certificate next to this file (local use only)."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(Path(__file__).with_name("localhost-dev.pem"))
    # Handshake in the request's own thread, so one slow client cannot block the others.
    server.socket = context.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
    report = server.handle_error

    def handle_error(request: object, client_address: object) -> None:
        # Browsers drop the connection once before accepting a self-signed certificate.
        if not isinstance(sys.exc_info()[1], ssl.SSLError):
            report(request, client_address)

    server.handle_error = handle_error


if __name__ == "__main__":
    port = int(os.getenv("PORT", "3101"))
    print(f"Pantry demo listening on 0.0.0.0:{port}; enabled bugs: {BUGS.enabled() or 'none'}")
    # The tester opens many browser contexts at once; the stdlib default
    # backlog of 5 refuses connections under that burst.
    ThreadingHTTPServer.request_queue_size = 128
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    if os.getenv("HTTPS") == "1":
        enable_tls(server)
    server.serve_forever()
