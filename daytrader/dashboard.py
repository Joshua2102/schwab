"""Local web page: http://127.0.0.1:8765  (this PC only)

Shows what the bot holds (with your exact purchase prices), pending loss-sale
requests with Approve / Keep-holding buttons, and lets you edit today's stock list.
"""
from __future__ import annotations

import html
import json
import logging
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

from .approvals import ApprovalBox
from .watchlist import WatchlistError, parse_watchlist

log = logging.getLogger("dashboard")

PAGE = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Trading bot</title><meta http-equiv="refresh" content="60">
<style>
:root{{--bg:#f6f7f9;--card:#fff;--ink:#1d2330;--muted:#667085;--line:#e4e7ec;--good:#067647;--bad:#b42318;--accent:#1d4ed8}}
@media (prefers-color-scheme:dark){{:root{{--bg:#0f1218;--card:#181c24;--ink:#e6e9ef;--muted:#98a2b3;--line:#2a303c;--good:#47cd89;--bad:#f97066;--accent:#7aa2ff}}}}
body{{margin:0;background:var(--bg);color:var(--ink);font:15px/1.45 system-ui,Segoe UI,sans-serif}}
main{{max-width:980px;margin:0 auto;padding:16px}} h1{{font-size:20px;margin:4px 0 2px}} h2{{font-size:16px;margin:0 0 10px}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px;margin:12px 0;overflow-x:auto}}
table{{border-collapse:collapse;width:100%}} td,th{{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);white-space:nowrap}}
th{{color:var(--muted);font-weight:600;font-size:13px}} .good{{color:var(--good)}} .bad{{color:var(--bad)}} .muted{{color:var(--muted)}}
button{{font:inherit;padding:6px 12px;border-radius:7px;border:1px solid var(--line);background:var(--card);color:var(--ink);cursor:pointer}}
button.yes{{background:var(--bad);color:#fff;border:0}} button.save{{background:var(--accent);color:#fff;border:0}}
textarea{{width:100%;box-sizing:border-box;min-height:300px;font:13px/1.4 Consolas,monospace;background:var(--bg);color:var(--ink);border:1px solid var(--line);border-radius:8px;padding:8px}}
.msg{{padding:8px 12px;border-radius:8px;background:var(--bg);margin:8px 0}}
</style></head><body><main>
<h1>Trading bot</h1><div class="muted">{status}</div>
{flash}
<div class="card"><h2>Waiting for your OK (selling below what you paid)</h2>{approvals}</div>
<div class="card"><h2>What the bot holds</h2>{holdings}</div>
<div class="card"><h2>Stock list &amp; settings (watchlist.yaml)</h2>
<form method="post" action="/watchlist"><input type="hidden" name="csrf" value="{csrf}">
<textarea name="text" spellcheck="false">{watch_text}</textarea>
<p><button class="save" type="submit">Save stock list</button> <span class="muted">The bot picks up changes within a minute.</span></p></form></div>
</main></body></html>"""


class Dashboard:
    def __init__(self, box: ApprovalBox, watchlist_path: Path, port: int = 8765):
        self.box = box
        self.watchlist_path = Path(watchlist_path)
        self.port = port
        self.csrf = secrets.token_urlsafe(16)
        self.snapshot: dict = {"status": "starting...", "holdings": []}
        self.lock = threading.Lock()

    def update(self, snapshot: dict) -> None:
        with self.lock:
            self.snapshot = snapshot

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"

    def render(self, flash: str = "") -> str:
        with self.lock:
            snap = dict(self.snapshot)
        pend = self.box.pending()
        if pend:
            rows = "".join(
                f"<tr><td><b>{html.escape(a.symbol)}</b></td><td>{a.qty}</td><td>${a.avg_cost:,.2f}</td>"
                f"<td>${a.request_price:,.2f}</td><td class='bad'>${a.est_loss:,.2f}</td>"
                f"<td style='white-space:normal;min-width:260px'>{html.escape(a.reason)}</td><td>"
                f"<form method='post' action='/approve' style='display:inline'>"
                f"<input type='hidden' name='csrf' value='{self.csrf}'><input type='hidden' name='id' value='{html.escape(a.id)}'>"
                f"<input type='hidden' name='token' value='{html.escape(a.token)}'>"
                f"<button class='yes' name='answer' value='approve'>Approve sale</button> "
                f"<button name='answer' value='deny'>Keep holding</button></form></td></tr>" for a in pend)
            approvals = ("<table><tr><th>Stock</th><th>Shares</th><th>You paid (avg)</th><th>Price now</th>"
                         "<th>Loss</th><th>Why</th><th></th></tr>" + rows + "</table>")
        else:
            approvals = "<div class='muted'>Nothing waiting.</div>"
        hs = snap.get("holdings") or []
        if hs:
            rows = "".join(
                f"<tr><td><b>{html.escape(h['symbol'])}</b></td><td>{h['qty']}</td><td>${h['avg_cost']:,.2f}</td>"
                f"<td>{html.escape(h['lots'])}</td><td>${h['price']:,.2f}</td>"
                f"<td class='{'good' if h['pnl'] >= 0 else 'bad'}'>${h['pnl']:+,.2f} ({h['pnl_pct']:+.1f}%)</td>"
                f"<td>{'$' + format(h['sell_at'], ',.2f') if h.get('sell_at') else '-'}</td>"
                f"<td>{html.escape(h['opened'][:10])}</td></tr>" for h in hs)
            holdings = ("<table><tr><th>Stock</th><th>Shares</th><th>Avg paid</th><th>Every purchase</th>"
                        "<th>Price now</th><th>Profit/loss</th><th>Will sell at</th><th>Since</th></tr>" + rows + "</table>")
        else:
            holdings = "<div class='muted'>No positions.</div>"
        try:
            watch_text = self.watchlist_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            watch_text = ""
        return PAGE.format(status=html.escape(snap.get("status", "")),
                           flash=f"<div class='msg'>{html.escape(flash)}</div>" if flash else "",
                           approvals=approvals, holdings=holdings, csrf=self.csrf,
                           watch_text=html.escape(watch_text))

    def start(self) -> None:
        dash = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, body: str, code: int = 200):
                data = body.encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path.split("?")[0] == "/api/status":
                    with dash.lock:
                        body = json.dumps(dash.snapshot)
                    data = body.encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(data)
                    return
                self._send(dash.render())

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                form = {k: v[0] for k, v in parse_qs(self.rfile.read(n).decode("utf-8")).items()}
                if not secrets.compare_digest(form.get("csrf", ""), dash.csrf):
                    return self._send(dash.render("Page was out of date - please try again."), 403)
                if self.path == "/approve":
                    msg = dash.box.resolve(form.get("id", ""), form.get("token", ""),
                                           form.get("answer") == "approve", "dashboard")
                    log.info("Dashboard answer: %s", msg)
                    return self._send(dash.render(msg))
                if self.path == "/watchlist":
                    text = form.get("text", "")
                    try:
                        rules = parse_watchlist(text)
                    except WatchlistError as e:
                        return self._send(dash.render(f"NOT saved: {e}"))
                    dash.watchlist_path.write_text(text, encoding="utf-8")
                    return self._send(dash.render(f"Saved. {len(rules)} stock(s): {', '.join(rules)}"))
                self._send(dash.render("Unknown action"), 404)

        server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        log.info("Dashboard: %s", self.url)
