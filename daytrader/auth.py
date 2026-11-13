"""Schwab login + token handling (schwab-py 1.5.1).

Schwab's refresh token dies 7 days after you log in through the browser and
code cannot renew it. Run `python login.py` once a week (Sunday is easiest).
"""
from __future__ import annotations

import os
from pathlib import Path

REFRESH_TOKEN_LIFETIME_DAYS = 7.0


def _creds() -> tuple[str, str]:
    key = os.environ.get("SCHWAB_APP_KEY", "").strip()
    secret = os.environ.get("SCHWAB_APP_SECRET", "").strip()
    if not key or not secret:
        raise SystemExit("SCHWAB_APP_KEY / SCHWAB_APP_SECRET missing. Copy .env.example to .env and fill them in.")
    return key, secret


def browser_login(cfg) -> object:
    """Opens a browser to Schwab's login page and saves a FRESH token file."""
    from schwab import auth
    key, secret = _creds()
    token_path = Path(cfg.get_path("schwab.token_path"))
    token_path.parent.mkdir(parents=True, exist_ok=True)
    if token_path.exists():
        token_path.unlink()          # force a brand-new 7-day token
    return auth.client_from_login_flow(key, secret, cfg.get_path("schwab.callback_url"), str(token_path))


def client_from_saved_token(cfg) -> object:
    from schwab import auth
    key, secret = _creds()
    token_path = Path(cfg.get_path("schwab.token_path"))
    if not token_path.exists():
        raise SystemExit(f"No Schwab token at {token_path}. Run: python login.py")
    return auth.client_from_token_file(str(token_path), key, secret)


def token_days_left(client) -> float:
    """Days until the weekly re-login is required (based on the token's age)."""
    return REFRESH_TOKEN_LIFETIME_DAYS - client.token_age() / 86400
