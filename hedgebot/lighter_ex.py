"""Lighter: позиції, ціни та ринкові ордери через офіційний SDK `lighter-sdk`.

За замовчуванням використовується Lighter на Robinhood Chain (саме там діє програма
поінтів «Lighter on Robinhood Chain Points»). Можна перемкнути на основний Lighter.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal
from typing import Optional

import requests

log = logging.getLogger("lighter")

NETWORKS = {
    "robinhood": "https://api.rh.lighter.xyz",
    "mainnet": "https://mainnet.zklighter.elliot.ai",
}


class LighterError(Exception):
    pass


@dataclass
class Market:
    symbol: str
    market_id: int
    size_decimals: int
    price_decimals: int
    min_base: Decimal
    min_quote: Decimal
    taker_fee: str
    maker_fee: str

    @property
    def size_step(self) -> Decimal:
        return Decimal(1).scaleb(-self.size_decimals)

    def round_size(self, size: float) -> Decimal:
        return (Decimal(str(abs(size))) / self.size_step).to_integral_value(
            rounding=ROUND_DOWN) * self.size_step


class LighterEx:
    def __init__(self, network: str, account_index: Optional[int], l1_address: str,
                 api_key_index: int, api_private_key: str, slippage: float = 0.005,
                 paper: bool = False):
        if network not in NETWORKS:
            raise LighterError(f"network має бути один із: {', '.join(NETWORKS)}")
        self.url = NETWORKS[network]
        self.network = network
        self.account_index = account_index
        self.l1_address = l1_address
        self.api_key_index = api_key_index
        self.api_private_key = api_private_key
        self.slippage = slippage
        self.paper = paper
        self.session = requests.Session()
        self.markets: dict[str, Market] = {}
        self.signer = None
        self._paper_pos: dict[int, float] = {}

    # ---------- REST (читання) ----------
    def _get(self, path: str, **params) -> dict:
        last = None
        for attempt in range(3):
            try:
                r = self.session.get(self.url + path, params=params, timeout=10)
                data = r.json()
                if r.status_code >= 400 or data.get("code", 200) not in (200, 0):
                    raise LighterError(f"{path}: {data}")
                return data
            except (requests.RequestException, ValueError) as e:
                last = e
                time.sleep(1.5 * (attempt + 1))
        raise LighterError(f"{path}: мережа: {last}")

    def load_markets(self) -> dict[str, Market]:
        data = self._get("/api/v1/orderBookDetails")
        out = {}
        for d in data.get("order_book_details", []) or []:
            if str(d.get("status", "active")).lower() != "active":
                continue
            m = Market(
                symbol=str(d["symbol"]).upper(), market_id=int(d["market_id"]),
                size_decimals=int(d["size_decimals"]), price_decimals=int(d["price_decimals"]),
                min_base=Decimal(str(d.get("min_base_amount", "0"))),
                min_quote=Decimal(str(d.get("min_quote_amount", "0"))),
                taker_fee=str(d.get("taker_fee", "?")), maker_fee=str(d.get("maker_fee", "?")),
            )
            out[m.symbol] = m
        if not out:
            raise LighterError("не вдалося отримати список ринків")
        self.markets = out
        return out

    def find_accounts(self, l1_address: str) -> list[dict]:
        try:
            data = self._get("/api/v1/accountsByL1Address", l1_address=l1_address)
        except LighterError as e:
            if "account not found" in str(e) or "21100" in str(e):
                return []
            raise
        return data.get("sub_accounts", []) or []

    def resolve_account(self) -> int:
        if self.account_index is not None:
            return self.account_index
        if not self.l1_address:
            raise LighterError("вкажи LIGHTER_ACCOUNT_INDEX або LIGHTER_L1_ADDRESS у .env")
        accs = self.find_accounts(self.l1_address)
        if not accs:
            raise LighterError(f"на {self.network} немає акаунта для {self.l1_address}. "
                               f"Спочатку зроби депозит на Lighter.")
        accs.sort(key=lambda a: int(a["index"]))
        self.account_index = int(accs[0]["index"])
        if len(accs) > 1:
            log.warning("Знайдено кілька акаунтів %s, беру %s. Інший можна вказати в "
                        "LIGHTER_ACCOUNT_INDEX.", [a["index"] for a in accs], self.account_index)
        return self.account_index

    def account(self) -> dict:
        data = self._get("/api/v1/account", by="index", value=str(self.resolve_account()))
        accs = data.get("accounts") or []
        if not accs:
            raise LighterError("акаунт не знайдено")
        return accs[0]

    def positions(self) -> dict[int, float]:
        """{market_id: позиція зі знаком}. При помилці кидає LighterError."""
        if self.paper:
            return dict(self._paper_pos)
        out: dict[int, float] = {}
        for p in self.account().get("positions", []) or []:
            size = float(p.get("position") or 0)
            if size:
                out[int(p["market_id"])] = size * (1 if int(p.get("sign", 1)) >= 0 else -1)
        return out

    def margin_usage(self) -> Optional[float]:
        """Частка застави, зайнята під позиції (0..1) — як «допуск» на сайті Lighter.
        При 1.0 нові позиції вже не відкрити. Береться більше з двох: поле біржі
        cross_initial_margin_requirement або власний підрахунок |вартість позиції| × IMF."""
        if self.paper:
            return 0.0
        a = self.account()
        total = float(a.get("total_asset_value") or 0)
        if total <= 0:
            return None
        im_api = float(a.get("cross_initial_margin_requirement") or 0)
        im_calc = 0.0
        for p in a.get("positions", []) or []:
            if not float(p.get("position") or 0):
                continue
            if int(p.get("margin_mode") or 0) != 0:      # ізольована — своя маржа
                im_calc += float(p.get("allocated_margin") or 0)
                continue
            imf = float(p.get("initial_margin_fraction") or 0) / 100
            im_calc += abs(float(p.get("position_value") or 0)) * imf
        return max(im_api, im_calc) / total

    def liq_usage(self) -> Optional[float]:
        """Підтримуюча маржа / вартість рахунку (0..1). При 1.0 — ліквідація."""
        if self.paper:
            return 0.0
        a = self.account()
        total = float(a.get("total_asset_value") or 0)
        mm = float(a.get("cross_maintenance_margin_requirement") or 0)
        return mm / total if total > 0 else None

    def equity(self) -> Optional[float]:
        if self.paper:
            return None
        return float(self.account().get("total_asset_value") or 0)

    def best_prices(self, m: Market) -> tuple[float, float]:
        data = self._get("/api/v1/orderBookOrders", market_id=m.market_id, limit=1)
        bids, asks = data.get("bids") or [], data.get("asks") or []
        if not bids or not asks:
            raise LighterError(f"{m.symbol}: порожня книга ордерів")
        return float(bids[0]["price"]), float(asks[0]["price"])

    # ---------- торгівля ----------
    async def start(self):
        if self.paper:
            return
        if not self.api_private_key:
            raise LighterError("не задано LIGHTER_API_PRIVATE_KEY")
        import lighter  # noqa: WPS433
        idx = await asyncio.to_thread(self.resolve_account)
        self.signer = lighter.SignerClient(
            url=self.url, account_index=idx,
            api_private_keys={self.api_key_index: self.api_private_key})
        err = self.signer.check_client()
        if err is not None:
            raise LighterError(f"API-ключ не підходить: {err}")

    async def close(self):
        if self.signer is not None:
            await self.signer.close()

    async def market_order(self, m: Market, side: str, size: Decimal, reduce_only: bool) -> float:
        """Ринковий ордер з обмеженням прослизання. Повертає орієнтовну ціну."""
        bid, ask = await asyncio.to_thread(self.best_prices, m)
        ref = ask if side == "buy" else bid
        if self.paper:
            q = float(size) if side == "buy" else -float(size)
            self._paper_pos[m.market_id] = self._paper_pos.get(m.market_id, 0.0) + q
            if abs(self._paper_pos[m.market_id]) < float(m.size_step) / 2:
                self._paper_pos.pop(m.market_id)
            return ref
        worst = ref * (1 + self.slippage) if side == "buy" else ref * (1 - self.slippage)
        price_int = int(Decimal(str(worst)).scaleb(m.price_decimals).to_integral_value())
        base_int = int(size.scaleb(m.size_decimals).to_integral_value())
        if base_int <= 0:
            raise LighterError("нульовий розмір ордера")
        _, resp, err = await self.signer.create_order(
            market_index=m.market_id,
            client_order_index=int(time.time() * 1000) % (2 ** 40),
            base_amount=base_int,
            price=price_int,
            is_ask=(side == "sell"),
            order_type=self.signer.ORDER_TYPE_MARKET,
            time_in_force=self.signer.ORDER_TIME_IN_FORCE_IMMEDIATE_OR_CANCEL,
            order_expiry=self.signer.DEFAULT_IOC_EXPIRY,
            reduce_only=reduce_only,
        )
        if err is not None:
            raise LighterError(f"ордер відхилено: {err}")
        code = getattr(resp, "code", 200)
        if code not in (200, 0, None):
            raise LighterError(f"ордер відхилено: {getattr(resp, 'message', resp)}")
        quota = getattr(resp, "volume_quota_remaining", None)
        if quota is not None:
            log.info("Lighter: залишок квоти обсягу: %s", quota)
        return ref
