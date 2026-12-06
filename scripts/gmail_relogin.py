"""Đăng nhập Gmail lại cho Ciel và đẩy token mới lên Trade_bot.
Chạy: python scripts/gmail_relogin.py
"""
import subprocess, sys
from pathlib import Path
from google_auth_oauthlib.flow import InstalledAppFlow

root = Path(__file__).resolve().parent.parent
token = root / "ciel_data" / "gmail_token.json"
flow = InstalledAppFlow.from_client_secrets_file(str(root / "ciel_data" / "credentials.json"), ["https://mail.google.com/"])
creds = flow.run_local_server(port=0, open_browser=True, access_type="offline", prompt="consent")
token.write_text(creds.to_json(), encoding="utf-8")
print("Đã lưu token mới:", token)

import os
from dotenv import load_dotenv
load_dotenv(root / ".env")
host = os.getenv("CIEL_VPS_SSH", "")  # e.g. root@<vps-ip>; kept out of the public repo
if not host:
    sys.exit("Đặt CIEL_VPS_SSH=root@<vps-ip> trong .env để đẩy token lên VPS.")
subprocess.run(["scp", str(token), f"{host}:/srv/ciel/ciel_data/gmail_token.json"], check=True)
subprocess.run(["ssh", host, "chown ciel:ciel /srv/ciel/ciel_data/gmail_token.json && systemctl restart ciel && sleep 20 && journalctl -u ciel --since -40s --no-pager | grep -iE 'gmail|Bot online'"], check=False)
print("Xong: Ciel trên Trade_bot đã khởi động lại với token mới.")
