from __future__ import annotations

import requests


def notify(cfg, text: str) -> None:
    print(text)
    if cfg.telegram_token and cfg.telegram_chat_id:
        try:
            requests.post(f"https://api.telegram.org/bot{cfg.telegram_token}/sendMessage",
                          json={"chat_id": cfg.telegram_chat_id, "text": text}, timeout=10)
        except requests.RequestException as e:
            print(f"[텔레그램 전송 실패] {e}")
