"""Налаштування: config.yaml (параметри) + .env (секретні ключі)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Optional

import yaml
from dotenv import load_dotenv

DEFAULT_MAP = {"PF_XBTUSD": "BTC", "PF_ETHUSD": "ETH", "PF_SOLUSD": "SOL"}


@dataclass
class Config:
    mode: str = "paper"                 # paper = тест (на Lighter нічого не відправляє), live = реально
    lighter_network: str = "robinhood"  # robinhood | mainnet
    markets: dict = field(default_factory=lambda: dict(DEFAULT_MAP))
    hedge_ratio: float = 1.0            # 1.0 = хедж на 100 % від позиції на Kraken
    poll_sec: float = 3.0               # як часто перевіряти Kraken
    max_notional_usd: float = 1000.0    # запобіжник: більше цього на один ринок не хеджувати
    slippage: float = 0.005             # макс. прослизання ринкового ордера на Lighter (0.5 %)
    margin_warn: float = 0.5            # попередження, коли використано 50 % маржі Lighter
    margin_stop: float = 0.8            # при 80 % — не збільшувати хедж, лише зменшувати
    kraken_taker_fee: float = 0.0005    # для звіту: оцінка комісії твоїх угод на Kraken
    report_hour: int = 21               # щоденний звіт у Telegram о цій годині
    timezone: str = "Europe/Kyiv"
    data_dir: str = "data"
    # секрети
    kraken_key: str = field(default="", repr=False)
    kraken_secret: str = field(default="", repr=False)
    lighter_account_index: Optional[int] = None
    lighter_l1_address: str = ""
    lighter_api_key_index: int = 3
    lighter_api_private_key: str = field(default="", repr=False)
    tg_token: str = field(default="", repr=False)
    tg_chat: str = ""


def load_config(path: str = "config.yaml", env_path: str = ".env") -> Config:
    load_dotenv(env_path)
    raw: dict = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
    c = Config()
    for k in ("mode", "lighter_network", "timezone", "data_dir"):
        if raw.get(k) is not None:
            setattr(c, k, str(raw[k]))
    for k in ("hedge_ratio", "poll_sec", "max_notional_usd", "slippage", "margin_warn",
              "margin_stop", "kraken_taker_fee"):
        if raw.get(k) is not None:
            setattr(c, k, float(raw[k]))
    if raw.get("report_hour") is not None:
        c.report_hour = int(raw["report_hour"])
    if raw.get("markets"):
        c.markets = {str(k).upper(): str(v).upper() for k, v in raw["markets"].items()}

    c.kraken_key = os.getenv("KRAKEN_API_KEY", "").strip()
    c.kraken_secret = os.getenv("KRAKEN_API_SECRET", "").strip()
    idx = os.getenv("LIGHTER_ACCOUNT_INDEX", "").strip()
    c.lighter_account_index = int(idx) if idx else None
    c.lighter_l1_address = os.getenv("LIGHTER_L1_ADDRESS", "").strip()
    c.lighter_api_key_index = int(os.getenv("LIGHTER_API_KEY_INDEX", "3").strip() or 3)
    c.lighter_api_private_key = os.getenv("LIGHTER_API_PRIVATE_KEY", "").strip()
    c.tg_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    c.tg_chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()

    c.mode = c.mode.lower()
    if c.mode not in ("paper", "live"):
        raise ValueError("mode має бути paper або live")
    if not 0 < c.hedge_ratio <= 1.5:
        raise ValueError("hedge_ratio має бути від 0 до 1.5")
    if c.poll_sec < 1:
        raise ValueError("poll_sec не менше 1 секунди")
    return c
