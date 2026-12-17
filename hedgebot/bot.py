"""Дзеркальний хедж: ти торгуєш вручну на Kraken Futures, бот тримає протилежну
позицію такого ж розміру на Lighter.

Ціль для кожного ринку:  позиція_Lighter = -позиція_Kraken × hedge_ratio
Бот нічого не зберігає між запусками: ціль завжди береться з поточних позицій на Kraken,
тому після перезапуску він просто вирівнює Lighter під Kraken.
"""
from __future__ import annotations

import asyncio
import logging
import os
import signal
import time
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from .config import Config
from .journal import Journal
from .kraken import KrakenError, KrakenReader
from .lighter_ex import LighterError, LighterEx, Market
from .notify import Notifier

log = logging.getLogger("bot")

PENDING_TIMEOUT = 20.0  # скільки чекати, поки ордер на Lighter відобразиться в позиції


class HedgeBot:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.paper = cfg.mode == "paper"
        os.makedirs(cfg.data_dir, exist_ok=True)
        self.journal = Journal(os.path.join(
            cfg.data_dir, "trades_paper.csv" if self.paper else "trades.csv"))
        self.notify = Notifier(cfg.tg_token, cfg.tg_chat,
                               "🤖 HedgeBot" + (" [ТЕСТ]" if self.paper else ""))
        self.kraken = KrakenReader(cfg.kraken_key, cfg.kraken_secret)
        self.lighter = LighterEx(cfg.lighter_network, cfg.lighter_account_index,
                                 cfg.lighter_l1_address, cfg.lighter_api_key_index,
                                 cfg.lighter_api_private_key, cfg.slippage, paper=self.paper)
        self.tz = ZoneInfo(cfg.timezone)
        self.stop = False
        self.pairs: dict[str, Market] = {}          # Kraken символ → ринок Lighter
        self.prev_kraken: dict[str, float] = {}
        self.expected_lighter: dict[int, float] = {}  # що ми очікуємо бачити після своїх ордерів
        self.pending: dict[int, float] = {}          # market_id → час відправки ордера
        self.warned: set[str] = set()
        self.kraken_fail_since: float | None = None
        self.lighter_fail_since: float | None = None
        self.bot_fail_since: float | None = None
        self.last_report_date = ""
        self.last_margin_check = 0.0

    # ---------- підготовка ----------
    def setup_markets(self):
        markets = self.lighter.load_markets()
        for ksym, lsym in self.cfg.markets.items():
            m = markets.get(lsym)
            if m is None:
                avail = ", ".join(sorted(markets)[:40])
                raise LighterError(f"на Lighter немає ринку {lsym} (для {ksym}). Доступні: {avail}")
            self.pairs[ksym] = m
            log.info("Пара: Kraken %s ↔ Lighter %s (id=%s, крок=%s, мін=%s / $%s)", ksym,
                     m.symbol, m.market_id, m.size_step, m.min_base, m.min_quote)

    # ---------- основний крок ----------
    async def tick(self):
        # 1) Kraken (лише читання). Якщо не вдалося — нічого не робимо.
        try:
            kpos = await asyncio.to_thread(self.kraken.positions)
            self._recovered("kraken")
        except KrakenError as e:
            self._failed("kraken", e)
            return
        # 2) Lighter
        try:
            lpos = await asyncio.to_thread(self.lighter.positions)
            self._recovered("lighter")
        except LighterError as e:
            self._failed("lighter", e)
            return

        # позиції на Kraken по ринках, які ми не хеджуємо → попередити один раз
        for sym, size in kpos.items():
            if sym not in self.pairs and abs(size) > 0 and sym not in self.warned:
                self.warned.add(sym)
                self.notify.send(f"⚠️ На Kraken позиція {sym} ({size}), але для неї не "
                                 f"налаштовано ринок на Lighter (config.yaml → markets). Не хеджую!")

        margin = None
        for ksym, m in self.pairs.items():
            k = kpos.get(ksym, 0.0)
            prev = self.prev_kraken.get(ksym)
            if prev is not None and abs(k - prev) > 1e-12:
                await self._on_kraken_change(ksym, prev, k)
            self.prev_kraken[ksym] = k

            cur = lpos.get(m.market_id, 0.0)
            # чекаємо, поки наш попередній ордер відобразиться
            sent = self.pending.get(m.market_id)
            if sent is not None:
                exp = self.expected_lighter.get(m.market_id, cur)
                if abs(cur - exp) < float(m.size_step) / 2:
                    self.pending.pop(m.market_id, None)
                elif time.time() - sent > PENDING_TIMEOUT:
                    # ордер виконався частково або не виконався (прослизання) — повторимо
                    log.warning("Lighter %s: очікував %+g, є %+g — ордер виконано не повністю",
                                m.symbol, exp, cur)
                    self.pending.pop(m.market_id, None)
                    self.expected_lighter[m.market_id] = cur
                else:
                    continue
            # позиція на Lighter змінилась не через нас (ліквідація або ручна угода)
            exp = self.expected_lighter.get(m.market_id)
            if exp is not None and abs(cur - exp) >= float(m.size_step) / 2:
                self.notify.send(f"⚠️ Lighter {m.symbol}: позиція змінилась без участі бота "
                                 f"({exp:+} → {cur:+}). Можлива ліквідація або ручна угода.")
            self.expected_lighter[m.market_id] = cur

            target = -k * self.cfg.hedge_ratio
            target = await self._cap(ksym, m, target)
            diff = target - cur
            size = m.round_size(diff)
            if size <= 0:
                continue
            closing = abs(target) < abs(cur) and target * cur >= 0  # лише зменшуємо позицію
            if not closing:
                if margin is None:
                    try:
                        margin = await asyncio.to_thread(self.lighter.margin_usage)
                    except LighterError:
                        margin = None
                if margin is not None and margin >= self.cfg.margin_stop:
                    key = f"margin-{m.symbol}"
                    if key not in self.warned:
                        self.warned.add(key)
                        self.notify.send(f"🚨 Маржа Lighter використана на {margin:.0%}. "
                                         f"НЕ збільшую хедж {m.symbol}! Зменш позицію на Kraken "
                                         f"або поповни Lighter.")
                    continue
            await self._trade(m, diff, size, closing, ksym, k)

        await self._margin_and_report()

    async def _cap(self, ksym: str, m: Market, target: float) -> float:
        if target == 0:
            return target
        try:
            bid, ask = await asyncio.to_thread(self.lighter.best_prices, m)
        except LighterError:
            return target
        mid = (bid + ask) / 2
        if abs(target) * mid > self.cfg.max_notional_usd:
            capped = self.cfg.max_notional_usd / mid * (1 if target > 0 else -1)
            key = f"cap-{ksym}"
            if key not in self.warned:
                self.warned.add(key)
                self.notify.send(f"⚠️ {ksym}: позиція ≈ ${abs(target) * mid:.0f} більша за ліміт "
                                 f"max_notional_usd=${self.cfg.max_notional_usd:.0f}. Хеджую лише "
                                 f"до ліміту!")
            return capped
        self.warned.discard(f"cap-{ksym}")
        return target

    async def _trade(self, m: Market, diff: float, size: Decimal, closing: bool,
                     ksym: str, k: float):
        side = "buy" if diff > 0 else "sell"
        # мінімальні розміри Lighter
        try:
            bid, ask = await asyncio.to_thread(self.lighter.best_prices, m)
        except LighterError as e:
            self._failed("lighter", e)
            return
        px = ask if side == "buy" else bid
        if size < m.min_base or Decimal(str(float(size) * px)) < m.min_quote:
            key = f"min-{m.symbol}-{size}"
            if key not in self.warned:
                self.warned.add(key)
                self.notify.send(
                    f"⚠️ {m.symbol}: різниця {size} (≈${float(size) * px:.2f}) менша за мінімальний "
                    f"ордер Lighter ({m.min_base} і ${m.min_quote:.0f}) — цю частину НЕ хеджую. "
                    f"Змінюй позицію на Kraken кроками від ~$12.")
            return
        log.info("Lighter %s: %s %s (Kraken %s=%+g, ціль %+g)", m.symbol, side, size, ksym, k,
                 -k * self.cfg.hedge_ratio)
        try:
            price = await self.lighter.market_order(m, side, size, reduce_only=closing)
        except LighterError as e:
            self.notify.send(f"🚨 Не вдалося виставити хедж на Lighter {m.symbol} "
                             f"({side} {size}): {e}. Спробую ще раз.")
            return
        q = float(size) if side == "buy" else -float(size)
        self.expected_lighter[m.market_id] = self.expected_lighter.get(m.market_id, 0.0) + q
        self.pending[m.market_id] = time.time()
        self.journal.fill("lighter", side, float(size), price, "taker", 0.0, ksym)
        action = "зменшено" if closing else "відкрито/збільшено"
        self.notify.send(f"✅ Lighter {m.symbol}: {side} {size} @≈{price:.2f} — хедж {action}. "
                         f"Позиція Lighter ≈ {self.expected_lighter[m.market_id]:+g}")

    async def _on_kraken_change(self, ksym: str, prev: float, now: float):
        delta = now - prev
        try:
            prices = await asyncio.to_thread(self.kraken.mark_prices)
            px = prices.get(ksym, 0.0)
        except KrakenError:
            px = 0.0
        if px:
            self.journal.fill("kraken", "buy" if delta > 0 else "sell", abs(delta), px,
                              "manual", self.cfg.kraken_taker_fee, ksym)
        self.notify.send(f"👀 Kraken {ksym}: позиція {prev:+g} → {now:+g}. Хеджую на Lighter…")

    def _failed(self, who: str, err: Exception):
        attr = f"{who}_fail_since"
        since = getattr(self, attr)
        now = time.time()
        if since is None:
            setattr(self, attr, now)
            log.warning("%s: %s", who, err)
        elif now - since > 120 and f"fail-{who}" not in self.warned:
            self.warned.add(f"fail-{who}")
            self.notify.send(f"🚨 {who}: не відповідає вже {int(now - since)} с: {err}. "
                             f"Хедж зараз НЕ оновлюється!")

    def _recovered(self, who: str):
        if getattr(self, f"{who}_fail_since") is not None:
            if f"fail-{who}" in self.warned:
                self.notify.send(f"✅ {who}: зв'язок відновлено.")
            self.warned.discard(f"fail-{who}")
            setattr(self, f"{who}_fail_since", None)

    async def _margin_and_report(self):
        # попередження про маржу Lighter (раз на хвилину, одне повідомлення на перетин порогу)
        if time.time() - self.last_margin_check >= 60:
            self.last_margin_check = time.time()
            try:
                mu = await asyncio.to_thread(self.lighter.margin_usage)
            except LighterError:
                mu = None
            if mu is not None:
                if mu >= self.cfg.margin_warn and "margin-warn" not in self.warned:
                    self.warned.add("margin-warn")
                    self.notify.send(f"⚠️ Маржа Lighter зайнята на {mu:.0%} "
                                     f"(поріг {self.cfg.margin_warn:.0%}). При "
                                     f"{self.cfg.margin_stop:.0%} бот перестане збільшувати хедж. "
                                     f"Не збільшуй позицію на Kraken або поповни Lighter.")
                elif mu < self.cfg.margin_warn * 0.9:
                    if "margin-warn" in self.warned:
                        self.notify.send(f"✅ Маржа Lighter знову в нормі: {mu:.0%}.")
                    self.warned.discard("margin-warn")
                    for key in [k for k in self.warned if k.startswith("margin-")]:
                        self.warned.discard(key)
        now = datetime.now(self.tz)
        today = now.strftime("%Y-%m-%d")
        if now.hour == self.cfg.report_hour and self.last_report_date != today:
            self.last_report_date = today
            self.notify.send(await self.status_text(today))

    async def status_text(self, day: str | None = None) -> str:
        lines = [f"Режим: {self.cfg.mode}, Lighter: {self.cfg.lighter_network}"]
        try:
            kpos = await asyncio.to_thread(self.kraken.positions)
            lpos = await asyncio.to_thread(self.lighter.positions)
            for ksym, m in self.pairs.items():
                lines.append(f"{ksym}: Kraken {kpos.get(ksym, 0):+g} | Lighter {m.symbol} "
                             f"{lpos.get(m.market_id, 0):+g}")
        except (KrakenError, LighterError) as e:
            lines.append(f"(не вдалося отримати позиції: {e})")
        try:
            mu = await asyncio.to_thread(self.lighter.margin_usage)
            lu = await asyncio.to_thread(self.lighter.liq_usage)
            eq = await asyncio.to_thread(self.lighter.equity)
            if eq is not None:
                lines.append(f"Lighter: баланс ≈ ${eq:.2f}, маржа під позиції "
                             f"{(mu or 0):.0%} (стоп {self.cfg.margin_stop:.0%}), "
                             f"до ліквідації використано {(lu or 0):.0%}")
        except LighterError:
            pass
        lines.append(("Сьогодні:" if day else "За весь час:"))
        lines.append(self.journal.format_summary(self.journal.summary(day)))
        return "\n".join(lines)

    # ---------- запуск ----------
    async def run(self):
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, self._stop)
        await asyncio.to_thread(self.setup_markets)
        await self.lighter.start()
        kpos = await asyncio.to_thread(self.kraken.positions)  # перевірка ключа Kraken
        self.prev_kraken = {s: kpos.get(s, 0.0) for s in self.pairs}
        self.notify.send(f"▶️ Запущено ({self.cfg.mode}). Слідкую за Kraken: "
                         f"{', '.join(self.pairs)} → Lighter ({self.cfg.lighter_network}).\n"
                         + await self.status_text())
        try:
            while not self.stop:
                started = time.time()
                try:
                    await self.tick()
                except Exception as e:  # noqa: BLE001
                    log.exception("Помилка в циклі")
                    self._failed("bot", e)
                await asyncio.sleep(max(0.2, self.cfg.poll_sec - (time.time() - started)))
        finally:
            await self.lighter.close()
            self.notify.send("⏹ Бот зупинено. Позиції на Lighter залишились як є.")

    def _stop(self):
        log.info("Зупиняюсь…")
        self.stop = True

    async def close_all(self):
        """Аварійно закрити всі хедж-позиції на Lighter (Kraken не чіпаємо)."""
        await asyncio.to_thread(self.setup_markets)
        await self.lighter.start()
        try:
            lpos = await asyncio.to_thread(self.lighter.positions)
            for ksym, m in self.pairs.items():
                cur = lpos.get(m.market_id, 0.0)
                size = m.round_size(cur)
                if size > 0:
                    side = "sell" if cur > 0 else "buy"
                    px = await self.lighter.market_order(m, side, size, reduce_only=True)
                    self.journal.fill("lighter", side, float(size), px, "taker", 0.0, "close-all")
                    print(f"Lighter {m.symbol}: закрито {side} {size} @≈{px}")
        finally:
            await self.lighter.close()
