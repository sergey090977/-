"""Виконання угод: спочатку дешеві maker-ордери, залишок — ринковим ордером.

Обидві «ноги» (лонг і шорт) виконуються паралельно, щоб мінімізувати час,
коли позиція не захищена.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from decimal import Decimal

from .exchanges.base import Exchange, ExchangeError, round_price, round_step
from .journal import Journal

log = logging.getLogger("executor")


@dataclass
class ExecSettings:
    maker_attempts: int = 6          # скільки разів переставляти лімітку
    maker_wait_sec: float = 20.0     # скільки чекати виконання кожної
    taker_fallback: bool = True      # добити залишок ринковим ордером
    poll_sec: float = 2.0


@dataclass
class LegResult:
    exchange: str
    maker_size: float = 0.0
    taker_size: float = 0.0
    errors: list = field(default_factory=list)


def move_to_target(ex: Exchange, target: float, s: ExecSettings, journal: Journal,
                   reduce_only: bool = False, tag: str = "") -> LegResult:
    """Довести позицію на біржі `ex` до `target` (зі знаком)."""
    res = LegResult(ex.name)
    step = ex.info.size_step

    def remaining() -> float:
        return target - ex.position()

    for attempt in range(s.maker_attempts):
        try:
            rem = remaining()
        except ExchangeError as e:
            res.errors.append(str(e))
            time.sleep(s.poll_sec)
            continue
        if ex.is_flat_size(rem):
            return res
        side = "buy" if rem > 0 else "sell"
        size = round_step(abs(rem), step)
        if size <= 0:
            return res
        try:
            bid, ask = ex.bid_ask()
            # стаємо найкращою ціною на своїй стороні книги → maker
            price = round_price(bid if side == "buy" else ask, ex.info.price_tick, side)
            oid = ex.place_post_only(side, size, price)
        except ExchangeError as e:
            res.errors.append(str(e))
            log.warning("%s: помилка лімітки: %s", ex.name, e)
            time.sleep(s.poll_sec)
            continue
        if oid is None:
            time.sleep(s.poll_sec)
            continue
        log.info("%s %s: maker %s %s @ %s (спроба %d/%d)", tag, ex.name, side, size,
                 price, attempt + 1, s.maker_attempts)
        before = abs(rem)
        deadline = time.time() + s.maker_wait_sec
        filled_all = False
        while time.time() < deadline:
            time.sleep(s.poll_sec)
            try:
                if ex.is_flat_size(remaining()):
                    filled_all = True
                    break
            except ExchangeError:
                pass
        if not filled_all:
            ex.cancel(oid)
            time.sleep(1)
        try:
            done = before - abs(remaining())
        except ExchangeError:
            done = 0.0
        if done > 0:
            res.maker_size += done
            journal.fill(ex.name, side, done, float(price), "maker", ex.info.maker_fee, tag)
        if filled_all:
            return res

    # --- залишок ринковим ордером ---
    try:
        rem = remaining()
    except ExchangeError as e:
        res.errors.append(str(e))
        return res
    if ex.is_flat_size(rem):
        return res
    if not s.taker_fallback:
        res.errors.append(f"не виконано {rem}")
        return res
    side = "buy" if rem > 0 else "sell"
    size = round_step(abs(rem), step)
    if size > 0:
        bid, ask = ex.bid_ask()
        log.info("%s %s: taker %s %s", tag, ex.name, side, size)
        try:
            ex.place_market(side, size, reduce_only=reduce_only)
            journal.fill(ex.name, side, float(size), ask if side == "buy" else bid,
                         "taker", ex.info.taker_fee, tag)
            res.taker_size += float(size)
        except ExchangeError as e:
            res.errors.append(str(e))
            log.error("%s: ринковий ордер: %s", ex.name, e)
    return res


def run_parallel(jobs: list[tuple[Exchange, float, bool]], s: ExecSettings,
                 journal: Journal, tag: str) -> list[LegResult]:
    results: list[LegResult] = [None] * len(jobs)  # type: ignore

    def worker(i, ex, target, ro):
        try:
            results[i] = move_to_target(ex, target, s, journal, ro, tag)
        except Exception as e:  # noqa: BLE001
            log.exception("%s: збій", ex.name)
            results[i] = LegResult(ex.name, errors=[repr(e)])

    threads = [threading.Thread(target=worker, args=(i, ex, t, ro), daemon=True)
               for i, (ex, t, ro) in enumerate(jobs)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def force_flat(ex: Exchange, journal: Journal, tag: str = "emergency") -> None:
    """Аварійно закрити позицію ринковим ордером."""
    try:
        ex.cancel_all()
    except Exception:  # noqa: BLE001
        pass
    for _ in range(3):
        pos = ex.position()
        if ex.is_flat_size(pos):
            return
        side = "sell" if pos > 0 else "buy"
        size = round_step(abs(pos), ex.info.size_step)
        if size <= 0:
            return
        bid, ask = ex.bid_ask()
        ex.place_market(side, size, reduce_only=True)
        journal.fill(ex.name, side, float(size), ask if side == "buy" else bid,
                     "taker", ex.info.taker_fee, tag)
        time.sleep(2)
    if not ex.is_flat_size(ex.position()):
        raise ExchangeError(f"{ex.name}: не вдалося закрити позицію!")


__all__ = ["ExecSettings", "run_parallel", "move_to_target", "force_flat", "Decimal"]
