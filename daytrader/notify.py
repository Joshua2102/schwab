"""Notifications to you: PHONE (ntfy app), COMPUTER SCREEN (Windows popup), EMAIL.

Phone setup (free, no account):
  1. Install the "ntfy" app (iPhone App Store / Google Play).
  2. Run the bot once; it prints your private topic name (also in state/notify.json).
  3. In the app: + -> subscribe to that topic (server ntfy.sh).
  Loss-sale requests arrive with [Approve sale] / [Keep holding] buttons; your tap is sent
  back to the bot on a second private topic, together with that request's one-time code.
  Topic names are long random strings - treat them like passwords.

Email (optional): set SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD, NOTIFY_EMAIL_TO in .env
  (Gmail: smtp.gmail.com, port 587, and an "app password" - not your normal password).
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import smtplib
import subprocess
import sys
import threading
from email.message import EmailMessage
from pathlib import Path
from xml.sax.saxutils import escape

from .approvals import Approval, ApprovalBox

log = logging.getLogger("notify")


class NullNotifier:
    """Backtests: remember messages instead of sending them."""

    def __init__(self):
        self.sent: list[tuple[str, str]] = []

    def send(self, title: str, message: str, urgent: bool = False, approval: Approval | None = None) -> None:
        self.sent.append((title, message))

    def poll_replies(self, box: ApprovalBox) -> None:
        pass


class Notifier:
    def __init__(self, state_dir: Path, dashboard_url: str, enable_toast: bool = True):
        self.dashboard_url = dashboard_url
        self.enable_toast = enable_toast and sys.platform == "win32"
        self.server = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
        cfg_file = Path(state_dir) / "notify.json"
        if cfg_file.exists():
            cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
        else:
            cfg = {"topic": "sdt-" + secrets.token_urlsafe(18), "reply_topic": "sdt-r-" + secrets.token_urlsafe(18),
                   "since": "10m"}
            cfg_file.parent.mkdir(parents=True, exist_ok=True)
            cfg_file.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        self.cfg, self.cfg_file = cfg, cfg_file
        self.topic, self.reply_topic = cfg["topic"], cfg["reply_topic"]
        self.smtp = {k: os.environ.get(k, "") for k in
                     ("SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD", "NOTIFY_EMAIL_TO")}
        log.info("Phone notifications: subscribe to topic '%s' on %s in the ntfy app", self.topic, self.server)
        if not self.smtp["SMTP_HOST"]:
            log.info("Email notifications off (no SMTP_HOST in .env)")

    # ------------------------------------------------------------------ send
    def send(self, title: str, message: str, urgent: bool = False, approval: Approval | None = None) -> None:
        for fn in (self._ntfy, self._toast, self._email):
            threading.Thread(target=self._safe, args=(fn, title, message, urgent, approval), daemon=True).start()

    @staticmethod
    def _safe(fn, *args):
        try:
            fn(*args)
        except Exception as e:          # a dead channel must never stop trading
            log.warning("%s failed: %s", fn.__name__, e)

    def _ntfy(self, title, message, urgent, approval):
        import httpx
        body = {"topic": self.topic, "title": title, "message": message,
                "priority": 5 if urgent else 3, "tags": ["chart_with_upwards_trend"]}
        if approval:
            reply = f"{self.server}/{self.reply_topic}"
            body["actions"] = [
                {"action": "http", "label": "Approve sale", "url": reply, "method": "POST",
                 "body": f"approve {approval.id} {approval.token}", "clear": True},
                {"action": "http", "label": "Keep holding", "url": reply, "method": "POST",
                 "body": f"deny {approval.id} {approval.token}", "clear": True},
            ]
        httpx.post(self.server, json=body, timeout=15).raise_for_status()

    def _toast(self, title, message, urgent, approval):
        if not self.enable_toast:
            return
        xml = (f'<toast activationType="protocol" launch="{escape(self.dashboard_url)}"'
               f'{" scenario=\"reminder\"" if approval else ""}><visual><binding template="ToastGeneric">'
               f"<text>{escape(title)}</text><text>{escape(message[:250])}</text>"
               f"{'<text>Click to open the approval page</text>' if approval else ''}"
               f"</binding></visual>"
               f"{'<actions><action content=\"Open approvals\" activationType=\"protocol\" arguments=\"' + escape(self.dashboard_url) + '\"/></actions>' if approval else ''}"
               f"</toast>")
        ps = ("[Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,ContentType=WindowsRuntime]|Out-Null;"
              "[Windows.Data.Xml.Dom.XmlDocument,Windows.Data.Xml.Dom,ContentType=WindowsRuntime]|Out-Null;"
              "$x=New-Object Windows.Data.Xml.Dom.XmlDocument;$x.LoadXml($env:TOAST_XML);"
              "$app='{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe';"
              "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app)"
              ".Show([Windows.UI.Notifications.ToastNotification]::new($x))")
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                       env={**os.environ, "TOAST_XML": xml}, timeout=30, check=False,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def _email(self, title, message, urgent, approval):
        s = self.smtp
        if not (s["SMTP_HOST"] and s["NOTIFY_EMAIL_TO"]):
            return
        msg = EmailMessage()
        msg["Subject"] = f"[Trading bot] {title}"
        msg["From"] = s["SMTP_USER"] or s["NOTIFY_EMAIL_TO"]
        msg["To"] = s["NOTIFY_EMAIL_TO"]
        extra = ("\n\nTo answer: tap Approve / Keep holding in the ntfy app on your phone, "
                 f"or open {self.dashboard_url} on the trading PC.") if approval else ""
        msg.set_content(message + extra)
        with smtplib.SMTP(s["SMTP_HOST"], int(s["SMTP_PORT"] or 587), timeout=30) as smtp:
            smtp.starttls()
            if s["SMTP_USER"]:
                smtp.login(s["SMTP_USER"], s["SMTP_PASSWORD"])
            smtp.send_message(msg)

    # ----------------------------------------------------------- phone replies
    def poll_replies(self, box: ApprovalBox) -> None:
        import httpx
        try:
            r = httpx.get(f"{self.server}/{self.reply_topic}/json",
                          params={"poll": "1", "since": self.cfg.get("since", "10m")}, timeout=15)
            r.raise_for_status()
        except Exception as e:
            log.warning("Could not check phone replies: %s", e)
            return
        last = None
        for line in r.text.splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get("event") != "message":
                continue
            last = ev.get("id")
            parts = (ev.get("message") or "").split()
            if len(parts) == 3 and parts[0] in ("approve", "deny"):
                result = box.resolve(parts[1], parts[2], parts[0] == "approve", "phone")
                log.info("Phone reply: %s", result)
                self.send("Got it", result)
        if last:
            self.cfg["since"] = last
            self.cfg_file.write_text(json.dumps(self.cfg, indent=2), encoding="utf-8")
