"""Kraken Futures: ЛИШЕ ЧИТАННЯ позицій (бот на Kraken нічого не торгує).

Потрібен API-ключ Kraken Futures з правом «General API — Read Only».
Авторизація як в офіційній документації / python-kraken-sdk (HMAC-SHA512).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import threading
import time
from urllib.parse import urlencode

import requests

BASE_URL = "https://futures.kraken.com"
API = "/derivatives/api/v3"


class KrakenError(Exception):
    pass


class KrakenReader:
    def __init__(self, api_key: str, api_secret: str, base_url: str = BASE_URL):
        self.key = api_key
        self.secret = api_secret
        self.base_url = base_url
        self.session = requests.Session()
        self._lock = threading.Lock()
        self._last_nonce = 0

    def _nonce(self) -> str:
        with self._lock:
            n = max(int(time.time() * 1000), self._last_nonce + 1)
            self._last_nonce = n
            return str(n)

    def _sign(self, uri: str, data: str, nonce: str) -> str:
        endpoint = uri.removeprefix("/derivatives")
        sha = hashlib.sha256((data + nonce + endpoint).encode("utf8")).digest()
        return base64.b64encode(
            hmac.new(base64.b64decode(self.secret), sha, hashlib.sha512).digest()).decode()

    def _get(self, path: str, auth: bool) -> dict:
        uri = API + path
        last = None
        for attempt in range(3):
            headers = {}
            if auth:
                if not (self.key and self.secret):
                    raise KrakenError("не задано KRAKEN_API_KEY / KRAKEN_API_SECRET")
                nonce = self._nonce()
                headers = {"APIKey": self.key, "Nonce": nonce,
                           "Authent": self._sign(uri, urlencode({}), nonce)}
            try:
                r = self.session.get(self.base_url + uri, headers=headers, timeout=10)
                data = r.json()
            except (requests.RequestException, ValueError) as e:
                last = e
                time.sleep(1.5 * (attempt + 1))
                continue
            if r.status_code >= 400 or data.get("result") == "error":
                raise KrakenError(f"{path}: {data.get('error') or data}")
            return data
        raise KrakenError(f"{path}: мережа: {last}")

    def positions(self) -> dict[str, float]:
        """{'PF_XBTUSD': 0.002, 'PF_ETHUSD': -0.1, ...}; плюс = лонг, мінус = шорт.

        Якщо запит не вдався — кидає KrakenError (НІКОЛИ не повертає «порожньо» при помилці,
        щоб бот помилково не закрив хедж).
        """
        data = self._get("/openpositions", auth=True)
        out: dict[str, float] = {}
        for p in data.get("openPositions", []):
            sym = str(p.get("symbol", "")).upper()
            size = float(p.get("size", 0) or 0)
            out[sym] = out.get(sym, 0.0) + (size if p.get("side") == "long" else -size)
        return out

    def mark_prices(self) -> dict[str, float]:
        data = self._get("/tickers", auth=False)
        return {str(t.get("symbol", "")).upper(): float(t.get("markPrice") or 0)
                for t in data.get("tickers", []) if t.get("markPrice")}
