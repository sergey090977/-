"""Дельта-нейтральна стратегія: лонг на одній біржі + шорт на іншій.

Цикл:  пауза → відкрити обидві ноги → тримати N хвилин → закрити → пауза → ...
"""
from __future__ import annotations

import json
import logging
import os
import random
import signal
import time
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from .config import Config
from .exchanges.base import Exchange, ExchangeError, round_step
from .exchanges.kraken import KrakenFutures
from .exchanges.nado import Nado
from .exchanges.paper import PaperExchange
from .executor import ExecSettings, force_flat, run_parallel
from .journal import Journal
from .notify import Notifier

log = logging.getLogger("strategy")


def build_exchanges(cfg: Config) -> tuple[Exchange, Exchange]:
    k: Exchange = KrakenFutures(cfg.kraken_key, cfg.kraken_secret, cfg.kraken_symbol,
                                cfg.kraken_maker_fee, cfg.kraken_taker_fee)
    n: Exchange = Nado(cfg.nado_private_key, cfg.nado_wallet, cfg.nado_symbol,
                       cfg.nado_subaccount, cfg.nado_slippage)
    if cfg.mode == "paper":
        k, n = PaperExchange(k), PaperExchange(n)
    return k, n


class DeltaBot:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        os.makedirs(cfg.data_dir, exist_ok=True)
        self.state_path = os.path.join(cfg.data_dir,
                                       "state_paper.json" if cfg.mode == "paper" else "state.json")
        self.journal = Journal(os.path.join(
            cfg.data_dir, "trades_paper.csv" if cfg.mode == "paper" else "trades.csv"))
        self.notify = Notifier(cfg.tg_token, cfg.tg_chat,
                               "🤖 DeltaBot" + (" [ТЕСТ]" if cfg.mode == "paper" else ""))
        self.tz = ZoneInfo(cfg.timezone)
        self.kraken, self.nado = build_exchanges(cfg)
        self.exs = {"kraken": self.kraken, "nado": self.nado}
        self.exec = ExecSettings(cfg.maker_attempts, cfg.maker_wait_sec, cfg.taker_fallback)
        self.stop = False
        self.state = self._load_state()

    # ---------- стан ----------
    def _load_state(self) -> dict:
        if os.path.exists(self.state_path):
            with open(self.state_path) as f:
                return json.load(f)
        return {"phase": "idle", "cycles": {}, "next_open_at": 0}

    def _save(self):
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.state, f, indent=2)
        os.replace(tmp, self.state_path)

    def _today(self) -> str:
        return datetime.now(self.tz).strftime("%Y-%m-%d")

    # ---------- підготовка ----------
    def connect(self):
        for ex in self.exs.values():
            info = ex.connect()
            log.info("%s: %s крок=%s тік=%s min=%s maker=%s taker=%s %s", ex.name, info.symbol,
                     info.size_step, info.price_tick, info.min_size, info.maker_fee,
                     info.taker_fee, info.extra)
        a, b = self.kraken.info.size_step, self.nado.info.size_step
        big, small = max(a, b), min(a, b)
        step = big
        while step % small != 0:  # найменше спільне кратне двох кроків
            step += big
        self.step = step
        log.info("Спільний крок розміру: %s", self.step)

    def target_size(self) -> Decimal:
        mid = (self.kraken.mid() + self.nado.mid()) / 2
        size = round_step(self.cfg.notional_usd / mid, self.step)
        if size <= 0:
            raise ExchangeError(f"Сума {self.cfg.notional_usd}$ замала для кроку {self.step}")
        # мінімальний розмір Nado: зазвичай у базовому активі; якщо число завелике —
        # значить, це мінімальна сума в $ (перевіряємо обидва варіанти)
        mn = float(self.nado.info.min_size)
        if mn * mid < 100_000:
            if float(size) < mn:
                raise ExchangeError(f"Nado: розмір {size} менший за мінімум {mn}")
        elif float(size) * mid < mn:
            raise ExchangeError(f"Nado: сума ${float(size) * mid:.0f} менша за мінімум ${mn:.0f}")
        return size

    def check_leverage(self, size: Decimal) -> bool:
        if self.cfg.mode == "paper":
            return True
        notional = float(size) * self.kraken.mid()
        for ex in self.exs.values():
            eq = ex.equity()
            if eq is None or eq <= 0:
                self.notify.send(f"⚠️ {ex.name}: не вдалося отримати баланс або він нульовий.")
                return False
            lev = notional / eq
            log.info("%s: депозит ≈ $%.2f, плече ≈ %.2fx", ex.name, eq, lev)
            if lev > self.cfg.max_leverage:
                self.notify.send(f"⚠️ {ex.name}: плече {lev:.1f}x > {self.cfg.max_leverage}x. "
                                 f"Зменш notional_usd або поповни депозит.")
                return False
        return True

    # ---------- напрямок ----------
    def choose_direction(self) -> tuple[str, str]:
        mode = self.cfg.direction
        if mode == "funding":
            fk, fn = self.kraken.funding_rate_hourly(), self.nado.funding_rate_hourly()
            log.info("Фандинг за годину: kraken=%s nado=%s", fk, fn)
            if fk is not None and fn is not None and abs(fk - fn) > 1e-7:
                # лонг там, де фандинг нижчий (лонги платять менше / отримують більше)
                return ("kraken", "nado") if fk < fn else ("nado", "kraken")
            mode = "random"
        if mode == "alternate":
            last = self.state.get("last_long", "nado")
            return ("kraken", "nado") if last == "nado" else ("nado", "kraken")
        return random.choice([("kraken", "nado"), ("nado", "kraken")])

    # ---------- розклад ----------
    def in_trading_hours(self) -> bool:
        th = self.cfg.trading_hours.strip()
        if not th:
            return True
        start_s, end_s = th.split("-")
        now = datetime.now(self.tz).time()
        start = datetime.strptime(start_s.strip(), "%H:%M").time()
        end = datetime.strptime(end_s.strip(), "%H:%M").time()
        return start <= now < end if start < end else (now >= start or now < end)

    def _rand_minutes(self, rng) -> float:
        return random.uniform(float(rng[0]), float(rng[1])) * 60

    # ---------- цикл ----------
    def open_cycle(self) -> bool:
        size = self.target_size()
        if not self.check_leverage(size):
            return False
        long_n, short_n = self.choose_direction()
        L, S = self.exs[long_n], self.exs[short_n]
        tag = f"open#{self.state.get('total_cycles', 0) + 1}"
        log.info("=== ВІДКРИТТЯ: лонг %s, шорт %s, розмір %s ===", long_n, short_n, size)
        for ex in (L, S):
            ex.cancel_all()
        run_parallel([(L, float(size), False), (S, -float(size), False)], self.exec,
                     self.journal, tag)
        if not self._ensure_balanced(L, float(size), S, -float(size), tag):
            return False
        hold = self._rand_minutes(self.cfg.hold_minutes)
        now = time.time()
        self.state.update({
            "phase": "holding", "long": long_n, "short": short_n, "size": str(size),
            "opened_at": now, "close_at": now + hold, "last_long": long_n,
            "total_cycles": self.state.get("total_cycles", 0) + 1,
        })
        c = self.state.setdefault("cycles", {})
        c[self._today()] = c.get(self._today(), 0) + 1
        self._save()
        close_local = datetime.fromtimestamp(now + hold, self.tz).strftime("%H:%M")
        self.notify.send(f"✅ Відкрито: ЛОНГ {long_n} / ШОРТ {short_n}, {size} "
                         f"(≈${float(size) * L.mid():.0f}). Закриття ≈ {close_local}")
        return True

    def close_cycle(self, reason: str = "за розкладом"):
        log.info("=== ЗАКРИТТЯ (%s) ===", reason)
        tag = f"close#{self.state.get('total_cycles', 0)}"
        for ex in self.exs.values():
            ex.cancel_all()
        run_parallel([(self.kraken, 0.0, True), (self.nado, 0.0, True)], self.exec,
                     self.journal, tag)
        for ex in self.exs.values():
            if not ex.is_flat_size(ex.position()):
                force_flat(ex, self.journal, tag + "-force")
        pause = self._rand_minutes(self.cfg.pause_minutes)
        self.state.update({"phase": "idle", "next_open_at": time.time() + pause})
        self._save()
        nxt = datetime.fromtimestamp(time.time() + pause, self.tz).strftime("%H:%M")
        summ = self.journal.format_summary(self.journal.summary(self._today()))
        self.notify.send(f"🔒 Закрито ({reason}). Наступне відкриття не раніше {nxt}.\n"
                         f"Сьогодні:\n{summ}")

    def _ensure_balanced(self, L: Exchange, lt: float, S: Exchange, st: float, tag: str) -> bool:
        """Перевірити, що обидві ноги рівні. Якщо ні — добити ринком; не вийшло → закрити все."""
        for _ in range(2):
            pl, ps = L.position(), S.position()
            if abs(pl - lt) <= float(self.step) / 2 and abs(ps - st) <= float(self.step) / 2:
                return True
            log.warning("Ноги не збалансовані: %s=%s, %s=%s → добиваю", L.name, pl, S.name, ps)
            forced = ExecSettings(maker_attempts=0, taker_fallback=True)
            run_parallel([(L, lt, False), (S, st, False)], forced, self.journal, tag + "-fix")
        self.notify.send("🚨 Не вдалося збалансувати позиції — аварійно закриваю обидві!")
        self.emergency_close()
        return False

    def emergency_close(self):
        for ex in self.exs.values():
            try:
                force_flat(ex, self.journal, "emergency")
            except Exception as e:  # noqa: BLE001
                self.notify.send(f"🚨🚨 {ex.name}: НЕ ВДАЛОСЯ ЗАКРИТИ ПОЗИЦІЮ: {e}. "
                                 f"Перевір вручну!")
        self.state.update({"phase": "idle", "next_open_at": time.time() + 3600})
        self._save()

    def health_check(self) -> None:
        size = float(self.state.get("size", 0) or 0)
        L, S = self.exs[self.state["long"]], self.exs[self.state["short"]]
        pl, ps = L.position(), S.position()
        imbalance = abs(pl + ps) / size * 100 if size else 0
        if imbalance > self.cfg.max_imbalance_pct:
            self.notify.send(f"🚨 Дисбаланс {imbalance:.0f}% ({L.name}={pl}, {S.name}={ps}). "
                             f"Можливо, одну позицію ліквідовано/закрито. Закриваю все.")
            self.emergency_close()
            return
        for ex in self.exs.values():
            mu = ex.margin_usage()
            if mu is not None and mu > self.cfg.max_margin_usage:
                self.close_cycle(f"{ex.name}: використання маржі {mu:.0%} — небезпечно")
                return

    def recover(self):
        """Після перезапуску: зрозуміти, що зараз відкрито на біржах."""
        for ex in self.exs.values():
            try:
                ex.cancel_all()
            except Exception:  # noqa: BLE001
                pass
        pk, pn = self.kraken.position(), self.nado.position()
        flat_k, flat_n = self.kraken.is_flat_size(pk), self.nado.is_flat_size(pn)
        if flat_k and flat_n:
            if self.state.get("phase") == "holding":
                self.state["phase"] = "idle"
                self._save()
            return
        size = max(abs(pk), abs(pn))
        if pk * pn < 0 and abs(pk + pn) / size * 100 <= self.cfg.max_imbalance_pct:
            long_n = "kraken" if pk > 0 else "nado"
            self.state.update({"phase": "holding", "long": long_n,
                               "short": "nado" if long_n == "kraken" else "kraken",
                               "size": str(round_step(size, self.step))})
            if not self.state.get("close_at"):
                self.state["close_at"] = time.time() + self._rand_minutes(self.cfg.hold_minutes)
            self._save()
            self.notify.send(f"♻️ Перезапуск: знайдено відкриту хедж-позицію "
                             f"(kraken={pk}, nado={pn}), продовжую тримати.")
        else:
            self.notify.send(f"⚠️ Перезапуск: незбалансовані позиції (kraken={pk}, nado={pn}). "
                             f"Закриваю.")
            self.emergency_close()

    def _handle_signal(self, *_):
        log.info("Отримано сигнал зупинки — завершую після поточного кроку "
                 "(позиції залишаються відкритими, при запуску бот продовжить).")
        self.stop = True

    def _sleep(self, sec: float):
        end = time.time() + sec
        while not self.stop and time.time() < end:
            time.sleep(min(1.0, end - time.time()))

    def run(self):
        signal.signal(signal.SIGTERM, self._handle_signal)
        signal.signal(signal.SIGINT, self._handle_signal)
        self.connect()
        self.recover()
        self.notify.send(f"▶️ Бот запущено ({self.cfg.mode}). {self.cfg.notional_usd}$ на ногу, "
                         f"до {self.cfg.max_cycles_per_day} циклів/день.")
        errors = 0
        while not self.stop:
            try:
                self.tick()
                errors = 0
            except Exception as e:  # noqa: BLE001
                errors += 1
                log.exception("Помилка в циклі")
                if errors in (3, 10) or errors % 30 == 0:
                    self.notify.send(f"⚠️ Повторювані помилки ({errors}): {e}")
            self._sleep(self.cfg.check_interval_sec if errors == 0 else min(300, 30 * errors))
        log.info("Бот зупинено.")

    def tick(self):
        now = time.time()
        st = self.state
        if st.get("phase") == "holding":
            if now >= st.get("close_at", 0):
                self.close_cycle()
            else:
                self.health_check()
            return
        # idle
        if now < st.get("next_open_at", 0):
            return
        if not self.in_trading_hours():
            return
        if st.get("cycles", {}).get(self._today(), 0) >= self.cfg.max_cycles_per_day:
            return
        if not self.open_cycle():
            # не вийшло відкрити — пробуємо пізніше
            st["next_open_at"] = now + 1800
            self._save()

    def status_text(self) -> str:
        st = self.state
        lines = [f"Режим: {self.cfg.mode}", f"Фаза: {st.get('phase')}"]
        if st.get("phase") == "holding":
            lines.append(f"ЛОНГ {st['long']} / ШОРТ {st['short']}, розмір {st['size']}")
            lines.append("Закриття: " + datetime.fromtimestamp(st["close_at"], self.tz)
                         .strftime("%Y-%m-%d %H:%M"))
        elif st.get("next_open_at"):
            lines.append("Наступне відкриття не раніше: " + datetime.fromtimestamp(
                st["next_open_at"], self.tz).strftime("%Y-%m-%d %H:%M"))
        lines.append(f"Циклів сьогодні: {st.get('cycles', {}).get(self._today(), 0)}")
        lines.append("— За весь час —")
        lines.append(self.journal.format_summary(self.journal.summary()))
        return "\n".join(lines)


__all__ = ["DeltaBot"]
