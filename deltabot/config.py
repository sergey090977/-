"""Завантаження налаштувань: config.yaml (параметри) + .env (секретні ключі)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field

import yaml
from dotenv import load_dotenv


@dataclass
class Config:
    mode: str = "paper"                      # paper = тест без реальних ордерів, live = реальна торгівля
    kraken_symbol: str = "PF_XBTUSD"
    nado_symbol: str = "BTC-PERP"
    notional_usd: float = 150.0              # розмір позиції на КОЖНІЙ біржі, $
    max_leverage: float = 3.0                # не відкривати, якщо позиція / депозит більше цього
    hold_minutes: tuple = (60, 240)
    pause_minutes: tuple = (60, 180)
    max_cycles_per_day: int = 3
    trading_hours: str = ""                  # напр. "08:00-22:00"; порожньо = цілодобово
    timezone: str = "Europe/Kyiv"
    direction: str = "funding"               # funding | random | alternate
    maker_attempts: int = 6
    maker_wait_sec: float = 20.0
    taker_fallback: bool = True
    max_margin_usage: float = 0.7
    max_imbalance_pct: float = 10.0
    check_interval_sec: int = 60
    kraken_maker_fee: float = 0.0002
    kraken_taker_fee: float = 0.0005
    nado_subaccount: str = "default"
    nado_slippage: float = 0.003
    data_dir: str = "data"
    # секрети з .env
    kraken_key: str = field(default="", repr=False)
    kraken_secret: str = field(default="", repr=False)
    nado_private_key: str = field(default="", repr=False)
    nado_wallet: str = ""
    tg_token: str = field(default="", repr=False)
    tg_chat: str = ""


def _get(d: dict, path: str, default):
    cur = d
    for p in path.split("."):
        if not isinstance(cur, dict) or p not in cur:
            return default
        cur = cur[p]
    return cur if cur is not None else default


def load_config(path: str = "config.yaml", env_path: str = ".env") -> Config:
    load_dotenv(env_path)
    raw = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
    c = Config()
    c.mode = str(_get(raw, "mode", c.mode)).lower()
    c.kraken_symbol = _get(raw, "market.kraken_symbol", c.kraken_symbol)
    c.nado_symbol = _get(raw, "market.nado_symbol", c.nado_symbol)
    c.notional_usd = float(_get(raw, "position.notional_usd", c.notional_usd))
    c.max_leverage = float(_get(raw, "position.max_leverage", c.max_leverage))
    c.hold_minutes = tuple(_get(raw, "schedule.hold_minutes", list(c.hold_minutes)))
    c.pause_minutes = tuple(_get(raw, "schedule.pause_minutes", list(c.pause_minutes)))
    c.max_cycles_per_day = int(_get(raw, "schedule.max_cycles_per_day", c.max_cycles_per_day))
    c.trading_hours = str(_get(raw, "schedule.trading_hours", c.trading_hours) or "")
    c.timezone = _get(raw, "schedule.timezone", c.timezone)
    c.direction = _get(raw, "direction", c.direction)
    c.maker_attempts = int(_get(raw, "execution.maker_attempts", c.maker_attempts))
    c.maker_wait_sec = float(_get(raw, "execution.maker_wait_sec", c.maker_wait_sec))
    c.taker_fallback = bool(_get(raw, "execution.taker_fallback", c.taker_fallback))
    c.max_margin_usage = float(_get(raw, "safety.max_margin_usage", c.max_margin_usage))
    c.max_imbalance_pct = float(_get(raw, "safety.max_imbalance_pct", c.max_imbalance_pct))
    c.check_interval_sec = int(_get(raw, "safety.check_interval_sec", c.check_interval_sec))
    c.kraken_maker_fee = float(_get(raw, "fees.kraken_maker", c.kraken_maker_fee))
    c.kraken_taker_fee = float(_get(raw, "fees.kraken_taker", c.kraken_taker_fee))
    c.nado_subaccount = _get(raw, "nado.subaccount", c.nado_subaccount)
    c.nado_slippage = float(_get(raw, "nado.slippage", c.nado_slippage))
    c.data_dir = _get(raw, "data_dir", c.data_dir)

    c.kraken_key = os.getenv("KRAKEN_API_KEY", "").strip()
    c.kraken_secret = os.getenv("KRAKEN_API_SECRET", "").strip()
    c.nado_private_key = os.getenv("NADO_PRIVATE_KEY", "").strip()
    c.nado_wallet = os.getenv("NADO_WALLET_ADDRESS", "").strip()
    c.tg_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    c.tg_chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()

    if c.mode not in ("paper", "live"):
        raise ValueError("mode має бути paper або live")
    if c.direction not in ("funding", "random", "alternate"):
        raise ValueError("direction має бути funding, random або alternate")
    if len(c.hold_minutes) != 2 or len(c.pause_minutes) != 2:
        raise ValueError("hold_minutes і pause_minutes — це [мін, макс]")
    return c
