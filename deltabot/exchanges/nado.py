"""Nado (перп-DEX на мережі Ink) через офіційний SDK `nado-protocol`.

Можна використовувати:
  * приватний ключ основного гаманця, або (краще)
  * ключ «1-Click Trading» / linked signer із інтерфейсу Nado: він може лише торгувати,
    вивести кошти з ним не можна. Тоді треба вказати ще й адресу основного гаманця.
"""
from __future__ import annotations

import logging
import time
from decimal import Decimal
from typing import Optional

from .base import Exchange, ExchangeError, MarketInfo

log = logging.getLogger("nado")

X18 = Decimal(10) ** 18


def _f(x) -> float:
    return float(Decimal(str(x)) / X18)


class Nado(Exchange):
    name = "nado"

    def __init__(self, private_key: str, wallet_address: str = "",
                 symbol: str = "BTC-PERP", subaccount_name: str = "default",
                 slippage: float = 0.003):
        self.private_key = private_key
        self.wallet_address = wallet_address
        self.symbol = symbol.upper()
        self.subaccount_name = subaccount_name
        self.slippage = slippage
        self.client = None
        self.product_id: Optional[int] = None

    # ---------- підключення ----------
    def connect(self) -> MarketInfo:
        try:
            from eth_account import Account
            from nado_protocol.client import NadoClientMode, create_nado_client
            from nado_protocol.utils.bytes32 import subaccount_to_hex
            from nado_protocol.utils.subaccount import SubaccountParams
        except ImportError as e:
            raise ExchangeError("Не встановлено пакет nado-protocol (pip install -r requirements.txt)") from e

        if self.private_key:
            acct = Account.from_key(self.private_key)
            self.client = create_nado_client(NadoClientMode.MAINNET, acct)
            owner = self.wallet_address or acct.address
            if self.wallet_address and self.wallet_address.lower() != acct.address.lower():
                # ключ 1-Click Trading підписує ордери від імені основного гаманця
                self.client.context.engine_client.linked_signer = acct
                log.info("Nado: використовую linked signer %s для гаманця %s",
                         acct.address, self.wallet_address)
        else:
            self.client = create_nado_client(NadoClientMode.MAINNET)
            owner = self.wallet_address
        self.owner = owner
        self.sub_params = SubaccountParams(subaccount_owner=owner,
                                           subaccount_name=self.subaccount_name) if owner else None
        self.sub_hex = subaccount_to_hex(self.sub_params) if owner else None

        eng = self.client.context.engine_client
        syms = eng.get_symbols(product_type="perp").symbols
        data = syms.get(self.symbol)
        if data is None:
            avail = ", ".join(sorted(syms.keys()))
            raise ExchangeError(f"Nado: ринок {self.symbol} не знайдено. Є: {avail}")
        self.product_id = int(data.product_id)
        self.size_inc_x18 = int(data.size_increment)
        self.price_inc_x18 = int(data.price_increment_x18)
        self.min_size_x18 = int(data.min_size)
        self.info = MarketInfo(
            symbol=self.symbol,
            size_step=Decimal(self.size_inc_x18) / X18,
            price_tick=Decimal(self.price_inc_x18) / X18,
            min_size=Decimal(self.min_size_x18) / X18,
            maker_fee=_f(data.maker_fee_rate_x18),
            taker_fee=_f(data.taker_fee_rate_x18),
            extra=f"product_id={self.product_id}, min_size(raw x18)={self.min_size_x18}",
        )
        return self.info

    def _need_account(self):
        if not self.sub_params:
            raise ExchangeError("Nado: не задано ключ/адресу гаманця")

    # ---------- ринок ----------
    def bid_ask(self) -> tuple[float, float]:
        p = self.client.context.engine_client.get_market_price(self.product_id)
        return _f(p.bid_x18), _f(p.ask_x18)

    def funding_rate_hourly(self) -> Optional[float]:
        # Індексер повертає ставку за 24 години → ділимо на 24.
        try:
            r = self.client.market.get_perp_funding_rate(self.product_id)
            return _f(r.funding_rate_x18) / 24
        except Exception as e:  # noqa: BLE001
            log.debug("funding: %s", e)
            return None

    # ---------- рахунок ----------
    def _info(self):
        self._need_account()
        return self.client.context.engine_client.get_subaccount_info(self.sub_hex)

    def position(self) -> float:
        info = self._info()
        for b in info.perp_balances:
            if b.product_id == self.product_id:
                return _f(b.balance.amount)
        return 0.0

    def equity(self) -> Optional[float]:
        try:
            h = self._info().healths
            return _f(h[2].health)  # «незважене» здоров'я ≈ вартість рахунку
        except Exception as e:  # noqa: BLE001
            log.warning("equity: %s", e)
            return None

    def margin_usage(self) -> Optional[float]:
        try:
            h = self._info().healths
            maint, unweighted = _f(h[1].health), _f(h[2].health)
            if unweighted <= 0:
                return None
            return max(0.0, (unweighted - maint) / unweighted)
        except Exception as e:  # noqa: BLE001
            log.warning("margin: %s", e)
            return None

    # ---------- ордери ----------
    def _amount_x18(self, side: str, size: Decimal) -> int:
        amt = int(size * X18)
        amt -= amt % self.size_inc_x18
        return amt if side == "buy" else -amt

    def place_post_only(self, side: str, size: Decimal, price: Decimal) -> Optional[str]:
        from nado_protocol.engine_client.types.execute import OrderParams, PlaceOrderParams
        from nado_protocol.utils.expiration import OrderType, get_expiration_timestamp
        from nado_protocol.utils.nonce import gen_order_nonce
        from nado_protocol.utils.order import build_appendix

        self._need_account()
        price_x18 = int(price * X18)
        price_x18 -= price_x18 % self.price_inc_x18
        order = OrderParams(
            sender=self.sub_params,
            priceX18=price_x18,
            amount=self._amount_x18(side, size),
            expiration=get_expiration_timestamp(600),
            nonce=gen_order_nonce(),
            appendix=build_appendix(order_type=OrderType.POST_ONLY),
        )
        try:
            res = self.client.market.place_order(
                PlaceOrderParams(product_id=self.product_id, order=order))
        except Exception as e:  # noqa: BLE001
            log.info("Nado post-only не поставлено: %s", e)
            return None
        digest = getattr(res.data, "digest", None) if res.data else None
        return digest

    def cancel(self, order_id: str) -> None:
        from nado_protocol.engine_client.types.execute import CancelOrdersParams
        try:
            self.client.market.cancel_orders(CancelOrdersParams(
                sender=self.sub_params, productIds=[self.product_id], digests=[order_id]))
        except Exception as e:  # noqa: BLE001
            log.debug("cancel: %s", e)  # ордер міг уже виконатись

    def cancel_all(self) -> None:
        from nado_protocol.engine_client.types.execute import CancelProductOrdersParams
        self._need_account()
        try:
            self.client.market.cancel_product_orders(CancelProductOrdersParams(
                sender=self.sub_params, productIds=[self.product_id]))
        except Exception as e:  # noqa: BLE001
            log.debug("cancel_all: %s", e)

    def place_market(self, side: str, size: Decimal, reduce_only: bool = False) -> None:
        from nado_protocol.engine_client.types.execute import PlaceMarketOrderParams
        from nado_protocol.utils.execute import MarketOrderParams

        self._need_account()
        last_err = None
        for attempt in range(3):
            try:
                self.client.market.place_market_order(PlaceMarketOrderParams(
                    product_id=self.product_id,
                    market_order=MarketOrderParams(
                        sender=self.sub_params, amount=self._amount_x18(side, size)),
                    slippage=self.slippage,
                    reduce_only=reduce_only or None,
                ))
                return
            except Exception as e:  # noqa: BLE001
                last_err = e
                log.warning("Nado ринковий ордер, спроба %d: %s", attempt + 1, e)
                time.sleep(2)
        raise ExchangeError(f"Nado ринковий ордер не виконано: {last_err}")
