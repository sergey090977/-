"""Необов'язкові повідомлення в Telegram (свій бот через @BotFather)."""
from __future__ import annotations

import logging

import requests

log = logging.getLogger("notify")


class Notifier:
    def __init__(self, token: str = "", chat_id: str = "", prefix: str = "🤖 DeltaBot"):
        self.token = token
        self.chat_id = chat_id
        self.prefix = prefix

    def send(self, text: str) -> None:
        log.info("NOTIFY: %s", text.replace("\n", " | "))
        if not (self.token and self.chat_id):
            return
        try:
            requests.post(f"https://api.telegram.org/bot{self.token}/sendMessage",
                          data={"chat_id": self.chat_id, "text": f"{self.prefix}\n{text}"},
                          timeout=10)
        except Exception as e:  # noqa: BLE001
            log.warning("telegram: %s", e)
