"""Паперова (тестова) торгівля: реальні ціни з біржі, але ордери не відправляються.

Позиція зберігається в пам'яті. Maker-ордер «виконується», якщо за час очікування
ринкова ціна дійшла до нашої ціни (або випадково з імовірністю fill_prob).
"""
from __future__ import annotations

import logging
import random
import uuid
from decimal import Decimal
from typing import Optional

from .base import Exchange, MarketInfo

log = logging.getLogger("paper")


class PaperExchange(Exchange):
    def __init__(self, real: Exchange, fill_prob: float = 0.5):
        self.real = real
        self.name = f"{real.name}(paper)"
        self.pos = 0.0
        self.orders: dict[str, tuple[str, Decimal, Decimal]] = {}
        self.fill_prob = fill_prob
        self.fees_paid = 0.0

    def connect(self) -> MarketInfo:
        self.info = self.real.connect()
        return self.info

    def bid_ask(self):
        return self.real.bid_ask()

    def funding_rate_hourly(self):
        return self.real.funding_rate_hourly()

    def position(self) -> float:
        # перед читанням позиції «перевіряємо», чи виконались лімітки
        if self.orders:
            bid, ask = self.bid_ask()
            for oid, (side, size, price) in list(self.orders.items()):
                crossed = (side == "buy" and ask <= float(price)) or \
                          (side == "sell" and bid >= float(price))
                if crossed or random.random() < self.fill_prob:
                    self._fill(side, size, float(price), self.info.maker_fee or 0)
                    del self.orders[oid]
        return self.pos

    def _fill(self, side, size, price, fee):
        q = float(size)
        self.pos += q if side == "buy" else -q
        self.fees_paid += q * price * fee
        log.info("[PAPER %s] %s %s @ %.2f (комісія ≈ $%.4f, всього $%.4f)",
                 self.real.name, side, size, price, q * price * fee, self.fees_paid)

    def equity(self):
        return None

    def margin_usage(self):
        return 0.0

    def place_post_only(self, side, size, price) -> Optional[str]:
        oid = uuid.uuid4().hex[:10]
        self.orders[oid] = (side, size, price)
        return oid

    def cancel(self, order_id):
        self.orders.pop(order_id, None)

    def cancel_all(self):
        self.orders.clear()

    def place_market(self, side, size, reduce_only=False):
        bid, ask = self.bid_ask()
        self._fill(side, size, ask if side == "buy" else bid, self.info.taker_fee or 0)
