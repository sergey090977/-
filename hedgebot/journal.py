"""Журнал угод (CSV) і підрахунок обсягу та комісій."""
from __future__ import annotations

import csv
import logging
import os
import threading
from datetime import datetime, timezone
from typing import Optional

log = logging.getLogger("journal")

FIELDS = ["time_utc", "exchange", "side", "size", "price", "notional_usd",
          "type", "fee_usd", "tag"]


class Journal:
    def __init__(self, path: str):
        self.path = path
        self.lock = threading.Lock()
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        if not os.path.exists(path):
            with open(path, "w", newline="") as f:
                csv.writer(f).writerow(FIELDS)

    def fill(self, exchange: str, side: str, size: float, price: float, kind: str,
             fee_rate: Optional[float], tag: str = "") -> None:
        notional = abs(size) * price
        fee = notional * (fee_rate or 0.0)
        row = [datetime.now(timezone.utc).isoformat(timespec="seconds"), exchange, side,
               f"{size:.8f}", f"{price:.2f}", f"{notional:.2f}", kind, f"{fee:.4f}", tag]
        with self.lock, open(self.path, "a", newline="") as f:
            csv.writer(f).writerow(row)

    def summary(self, since_date: Optional[str] = None) -> dict:
        """Підсумок: обсяг і комісії по біржах (за весь час або з дати YYYY-MM-DD)."""
        out: dict = {}
        if not os.path.exists(self.path):
            return out
        with open(self.path, newline="") as f:
            for r in csv.DictReader(f):
                if since_date and r["time_utc"][:10] < since_date:
                    continue
                ex = r["exchange"]
                d = out.setdefault(ex, {"volume": 0.0, "fees": 0.0, "maker": 0, "taker": 0})
                d["volume"] += float(r["notional_usd"])
                d["fees"] += float(r["fee_usd"])
                d[r["type"]] = d.get(r["type"], 0) + 1
        return out

    @staticmethod
    def format_summary(s: dict) -> str:
        if not s:
            return "угод ще немає"
        lines = []
        tv = tf = 0.0
        for ex, d in s.items():
            lines.append(f"{ex}: обсяг ${d['volume']:.0f}, комісії ≈ ${d['fees']:.2f} "
                         f"(maker {d.get('maker', 0)}, taker {d.get('taker', 0)})")
            tv += d["volume"]
            tf += d["fees"]
        lines.append(f"РАЗОМ: обсяг ${tv:.0f}, комісії ≈ ${tf:.2f}")
        return "\n".join(lines)
