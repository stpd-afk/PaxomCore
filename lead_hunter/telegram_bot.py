from __future__ import annotations

import os
from urllib import parse, request


def send_telegram_report(text: str) -> bool:
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        return False

    data = parse.urlencode({"chat_id": chat_id, "text": text}).encode("utf-8")
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    req = request.Request(url, data=data, method="POST")
    with request.urlopen(req, timeout=15) as response:
        return 200 <= response.status < 300

