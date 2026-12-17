"""Спільний інтерфейс біржі для дельта-нейтрального бота.

Усі розміри тут у базовому активі (наприклад BTC), зі знаком:
плюс — лонг, мінус — шорт. Ціни в USD.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_HALF_UP, Decimal
from typing import Optional


@dataclass
class MarketInfo:
    symbol: str
    size_step: Decimal          # крок розміру ордера
    price_tick: Decimal         # крок ціни
    min_size: Decimal           # мінімальний розмір (у базовому активі, якщо відомо)
    maker_fee: Optional[float]  # частка, напр. 0.0002 = 0.02 %
    taker_fee: Optional[float]
    extra: str = ""             # додаткова інформація для команди check


def round_step(value: float, step: Decimal, mode=ROUND_DOWN) -> Decimal:
    d = Decimal(str(value))
    return (d / step).to_integral_value(rounding=mode) * step


def round_price(price: float, tick: Decimal, side: str) -> Decimal:
    """Купівлю округлюємо вниз, продаж — вгору, щоб не перетнути спред."""
    d = Decimal(str(price))
    q = d / tick
    q = q.to_integral_value(rounding=ROUND_DOWN if side == "buy" else ROUND_CEILING)
    return q * tick


class ExchangeError(Exception):
    pass


class Exchange:
    """Базовий клас. Кожна біржа реалізує ці методи."""

    name: str = "base"
    info: MarketInfo

    def connect(self) -> MarketInfo:
        raise NotImplementedError

    def bid_ask(self) -> tuple[float, float]:
        raise NotImplementedError

    def mid(self) -> float:
        b, a = self.bid_ask()
        return (b + a) / 2

    def position(self) -> float:
        """Поточна позиція зі знаком (у базовому активі)."""
        raise NotImplementedError

    def place_post_only(self, side: str, size: Decimal, price: Decimal) -> Optional[str]:
        """Лімітний maker-ордер. Повертає id або None, якщо біржа його відхилила
        (наприклад, ціна вже перетнула б спред)."""
        raise NotImplementedError

    def cancel(self, order_id: str) -> None:
        raise NotImplementedError

    def cancel_all(self) -> None:
        raise NotImplementedError

    def place_market(self, side: str, size: Decimal, reduce_only: bool = False) -> None:
        raise NotImplementedError

    def funding_rate_hourly(self) -> Optional[float]:
        """Відносна ставка фандингу за годину (+ означає: лонги платять шортам)."""
        return None

    def equity(self) -> Optional[float]:
        """Вартість рахунку в USD (якщо можна дізнатися)."""
        return None

    def margin_usage(self) -> Optional[float]:
        """Яку частку від підтримуючої маржі вже використано (0..1+).
        Близько 1 означає, що до ліквідації недалеко."""
        return None

    # --- допоміжне ---
    def is_flat_size(self, size: float) -> bool:
        return abs(size) < float(self.info.size_step) / 2


def fmt_decimal(d: Decimal) -> str:
    return format(d.normalize(), "f")


__all__ = [
    "MarketInfo",
    "Exchange",
    "ExchangeError",
    "round_step",
    "round_price",
    "fmt_decimal",
    "ROUND_HALF_UP",
]
