"""Kraken Futures (Kraken Pro → Futures), безстрокові контракти PF_* (USD-маржинальні).

API: https://futures.kraken.com/derivatives/api/v3
Авторизація: HMAC-SHA512 (як в офіційній документації та python-kraken-sdk).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import threading
import time
from decimal import Decimal
from typing import Optional
from urllib.parse import urlencode

import requests

from .base import Exchange, ExchangeError, MarketInfo, fmt_decimal

log = logging.getLogger("kraken")

BASE_URL = "https://futures.kraken.com"
API = "/derivatives/api/v3"


class KrakenFutures(Exchange):
    name = "kraken"

    def __init__(self, api_key: str, api_secret: str, symbol: str = "PF_XBTUSD",
                 maker_fee: float = 0.0002, taker_fee: float = 0.0005,
                 base_url: str = BASE_URL):
        self.key = api_key
        self.secret = api_secret
        self.symbol = symbol.upper()
        self.base_url = base_url
        self.session = requests.Session()
        self._nonce_lock = threading.Lock()
        self._last_nonce = 0
        self._fees = (maker_fee, taker_fee)

    # ---------- низький рівень ----------
    def _nonce(self) -> str:
        with self._nonce_lock:
            n = int(time.time() * 1000)
            if n <= self._last_nonce:
                n = self._last_nonce + 1
            self._last_nonce = n
            return str(n)

    def _sign(self, endpoint: str, data: str, nonce: str) -> str:
        endpoint = endpoint.removeprefix("/derivatives")
        sha = hashlib.sha256((data + nonce + endpoint).encode("utf8")).digest()
        sig = hmac.new(base64.b64decode(self.secret), sha, hashlib.sha512).digest()
        return base64.b64encode(sig).decode()

    def _request(self, method: str, path: str, params: Optional[dict] = None,
                 auth: bool = False) -> dict:
        uri = API + path
        url = self.base_url + uri
        params = params or {}
        encoded = urlencode(params)
        headers = {}
        if auth:
            if not self.key or not self.secret:
                raise ExchangeError("Kraken: не задано API-ключі")
            nonce = self._nonce()
            headers = {
                "Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
                "APIKey": self.key,
                "Nonce": nonce,
                "Authent": self._sign(uri, encoded, nonce),
            }
        for attempt in range(3):
            try:
                if method == "GET":
                    r = self.session.get(url, params=encoded, headers=headers, timeout=15)
                else:
                    r = self.session.post(url, data=encoded, headers=headers, timeout=15)
                break
            except requests.RequestException as e:
                if attempt == 2:
                    raise ExchangeError(f"Kraken: мережа: {e}") from e
                time.sleep(2 * (attempt + 1))
                if auth:  # новий nonce для повтору
                    nonce = self._nonce()
                    headers["Nonce"] = nonce
                    headers["Authent"] = self._sign(uri, encoded, nonce)
        try:
            data = r.json()
        except ValueError:
            raise ExchangeError(f"Kraken: HTTP {r.status_code}: {r.text[:300]}")
        if data.get("result") == "error" or r.status_code >= 400:
            raise ExchangeError(f"Kraken {path}: {data.get('error') or data}")
        return data

    # ---------- ринок ----------
    def connect(self) -> MarketInfo:
        data = self._request("GET", "/instruments")
        inst = next((i for i in data.get("instruments", [])
                     if str(i.get("symbol", "")).upper() == self.symbol), None)
        if inst is None:
            raise ExchangeError(f"Kraken: інструмент {self.symbol} не знайдено")
        if not inst.get("tradeable", True):
            raise ExchangeError(f"Kraken: {self.symbol} зараз не торгується")
        prec = int(inst.get("contractValueTradePrecision", 4))
        step = Decimal(1).scaleb(-prec)
        tick = Decimal(str(inst.get("tickSize", "0.5")))
        self.info = MarketInfo(
            symbol=self.symbol, size_step=step, price_tick=tick, min_size=step,
            maker_fee=self._fees[0], taker_fee=self._fees[1],
            extra=f"retailMarginLevels={inst.get('retailMarginLevels')}",
        )
        return self.info

    def _ticker(self) -> dict:
        data = self._request("GET", "/tickers")
        t = next((x for x in data.get("tickers", [])
                  if str(x.get("symbol", "")).upper() == self.symbol), None)
        if t is None:
            raise ExchangeError(f"Kraken: немає тікера {self.symbol}")
        return t

    def bid_ask(self) -> tuple[float, float]:
        t = self._ticker()
        return float(t["bid"]), float(t["ask"])

    def funding_rate_hourly(self) -> Optional[float]:
        # Для PF_ контрактів fundingRate — абсолютна ставка (USD на 1 одиницю активу
        # за годину). Відносна = fundingRate / markPrice.
        try:
            t = self._ticker()
            return float(t["fundingRate"]) / float(t["markPrice"])
        except Exception as e:  # noqa: BLE001
            log.debug("funding: %s", e)
            return None

    # ---------- рахунок ----------
    def position(self) -> float:
        data = self._request("GET", "/openpositions", auth=True)
        total = 0.0
        for p in data.get("openPositions", []):
            if str(p.get("symbol", "")).upper() == self.symbol:
                size = float(p.get("size", 0))
                total += size if p.get("side") == "long" else -size
        return total

    def _flex(self) -> dict:
        data = self._request("GET", "/accounts", auth=True)
        return data.get("accounts", {}).get("flex", {})

    def equity(self) -> Optional[float]:
        try:
            f = self._flex()
            return float(f.get("portfolioValue") or f.get("marginEquity") or 0)
        except Exception as e:  # noqa: BLE001
            log.warning("equity: %s", e)
            return None

    def margin_usage(self) -> Optional[float]:
        try:
            f = self._flex()
            eq = float(f.get("marginEquity") or 0)
            mm = float(f.get("maintenanceMargin") or 0)
            return mm / eq if eq > 0 else None
        except Exception as e:  # noqa: BLE001
            log.warning("margin: %s", e)
            return None

    # ---------- ордери ----------
    def place_post_only(self, side: str, size: Decimal, price: Decimal) -> Optional[str]:
        data = self._request("POST", "/sendorder", {
            "orderType": "post",
            "symbol": self.symbol,
            "side": side,
            "size": fmt_decimal(size),
            "limitPrice": fmt_decimal(price),
        }, auth=True)
        st = data.get("sendStatus", {})
        status = st.get("status")
        if status in ("placed", "partiallyFilled", "filled"):
            return st.get("order_id")
        log.info("Kraken post-only не поставлено: %s", status)
        return None

    def cancel(self, order_id: str) -> None:
        try:
            self._request("POST", "/cancelorder", {"order_id": order_id}, auth=True)
        except ExchangeError as e:
            log.debug("cancel: %s", e)

    def cancel_all(self) -> None:
        self._request("POST", "/cancelallorders", {"symbol": self.symbol.lower()}, auth=True)

    def place_market(self, side: str, size: Decimal, reduce_only: bool = False) -> None:
        params = {
            "orderType": "mkt",
            "symbol": self.symbol,
            "side": side,
            "size": fmt_decimal(size),
        }
        if reduce_only:
            params["reduceOnly"] = "true"
        data = self._request("POST", "/sendorder", params, auth=True)
        status = data.get("sendStatus", {}).get("status")
        if status not in ("placed", "filled", "partiallyFilled"):
            raise ExchangeError(f"Kraken ринковий ордер не виконано: {status}")
