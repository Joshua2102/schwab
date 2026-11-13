"""Run once a week:  python login.py

Opens Schwab's login page in your browser. Log in, approve the app, and the
page will redirect to https://127.0.0.1:8182 (your browser may warn that the
certificate is self-signed; that's this script, it's expected - continue).
A fresh token good for 7 days is then saved.
"""
from daytrader.auth import browser_login, token_days_left
from daytrader.config import load_config

if __name__ == "__main__":
    cfg = load_config()
    client = browser_login(cfg)
    r = client.get_account_numbers()
    r.raise_for_status()
    accounts = r.json()
    print(f"Logged in. Token good for {token_days_left(client):.1f} more days.")
    print("Accounts visible to the bot (last 4 digits):",
          ", ".join(str(a["accountNumber"])[-4:] for a in accounts))
