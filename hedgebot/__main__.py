"""Запуск:  python -m hedgebot <команда>

  check      — перевірити ключі й підключення (нічого не торгує)
  run        — запустити бота
  status     — показати позиції на Kraken і Lighter
  close-all  — аварійно закрити всі хедж-позиції на Lighter
  setup-key  — (необов'язково) створити API-ключ Lighter через гаманець
"""
from __future__ import annotations

import argparse
import asyncio
import getpass
import logging
import os
import sys
from logging.handlers import RotatingFileHandler

from .bot import HedgeBot
from .config import load_config
from .kraken import KrakenError
from .lighter_ex import NETWORKS, LighterError, LighterEx


def setup_logging(data_dir: str):
    os.makedirs(data_dir, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    h1 = logging.StreamHandler(sys.stdout)
    h1.setFormatter(fmt)
    h2 = RotatingFileHandler(os.path.join(data_dir, "bot.log"), maxBytes=5_000_000,
                             backupCount=3, encoding="utf-8")
    h2.setFormatter(fmt)
    root.addHandler(h1)
    root.addHandler(h2)
    for noisy in ("urllib3", "aiohttp", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def cmd_check(bot: HedgeBot) -> int:
    ok = True
    print("── Kraken (лише читання) ──")
    try:
        pos = bot.kraken.positions()
        print("  ✅ ключ працює. Відкриті позиції:", pos or "немає")
    except KrakenError as e:
        ok = False
        print("  ❌", e)
    print(f"── Lighter ({bot.cfg.lighter_network}) ──")
    try:
        bot.setup_markets()
        for ksym, m in bot.pairs.items():
            print(f"  ✅ {ksym} ↔ {m.symbol}: крок {m.size_step}, мін. {m.min_base} / "
                  f"${m.min_quote}, комісії maker {m.maker_fee} taker {m.taker_fee}")
    except LighterError as e:
        ok = False
        print("  ❌ ринки:", e)
    try:
        idx = bot.lighter.resolve_account()
        print("  ✅ акаунт №", idx)
        if not bot.paper:
            print("  позиції:", bot.lighter.positions() or "немає")
            print(f"  баланс ≈ ${bot.lighter.equity():.2f}, маржа під позиції {bot.lighter.margin_usage() or 0:.0%}, до ліквідації {bot.lighter.liq_usage() or 0:.0%}")
    except LighterError as e:
        ok = False
        print("  ❌ акаунт:", e)
    if bot.cfg.mode == "live":
        try:
            asyncio.run(_check_signer(bot))
            print("  ✅ API-ключ Lighter підходить до акаунта")
        except LighterError as e:
            ok = False
            print("  ❌", e)
    else:
        print("  (режим paper: ордери на Lighter не відправляються, ключ Lighter не потрібен)")
    print("── Telegram ──")
    if bot.cfg.tg_token and bot.cfg.tg_chat:
        bot.notify.send("👋 Тестове повідомлення від HedgeBot")
        print("  надіслав тестове повідомлення — перевір Telegram")
    else:
        print("  не налаштовано (необов'язково)")
    print("\nГОТОВО ✅" if ok else "\nЄ ПОМИЛКИ ❌ — виправ і запусти check ще раз")
    return 0 if ok else 1


async def _check_signer(bot: HedgeBot):
    await bot.lighter.start()
    await bot.lighter.close()


async def cmd_status(bot: HedgeBot):
    await asyncio.to_thread(bot.setup_markets)
    print(await bot.status_text())


async def cmd_setup_key(network: str):
    """Створює новий API-ключ Lighter і прив'язує його до акаунта.

    Потрібен приватний ключ гаманця (вводиться вручну, НІДЕ не зберігається).
    Якщо в інтерфейсі Lighter є створення API-ключа — краще зробити там.
    """
    import lighter
    from eth_account import Account
    from lighter.signer_client import create_api_key

    print("Створення API-ключа Lighter.\nУВАГА: приватний ключ гаманця використовується лише "
          "один раз для підпису і не зберігається.\n")
    eth_key = getpass.getpass("Приватний ключ гаманця (вводиться приховано): ").strip()
    addr = Account.from_key(eth_key).address
    ex_tmp = LighterEx(network, None, addr, 0, "")
    accs = ex_tmp.find_accounts(addr)
    if not accs:
        print(f"На Lighter ({network}) немає акаунта для {addr}. Спершу зроби депозит.")
        return
    idx = int(sorted(accs, key=lambda a: int(a['index']))[0]["index"])
    key_index = int(input("Номер слота API-ключа (3..254, за замовч. 3): ").strip() or 3)
    priv, pub, err = create_api_key()
    if err:
        print("Помилка генерації:", err)
        return
    client = lighter.SignerClient(url=NETWORKS[network], account_index=idx,
                                  api_private_keys={key_index: priv})
    try:
        resp, err = await client.change_api_key(eth_private_key=eth_key, new_pubkey=pub,
                                                 api_key_index=key_index)
        if err:
            print("Помилка реєстрації ключа:", err)
            return
        print("Ключ зареєстровано, чекаю підтвердження…")
        await asyncio.sleep(10)
        ip = input("IP цього сервера, щоб ключ працював ЛИШЕ з нього (Enter — пропустити): ").strip()
        if ip:
            _, err = await client.set_api_key_restrictions(
                eth_private_key=eth_key, api_key_index=key_index, allowed_ips=[ip])
            print("Обмеження за IP:", "помилка " + str(err) if err else "встановлено ✅")
        e = client.check_client()
        print("Перевірка ключа:", "OK ✅" if e is None else e)
    finally:
        await client.close()
    print("\nДодай у файл .env:\n"
          f"LIGHTER_ACCOUNT_INDEX={idx}\nLIGHTER_API_KEY_INDEX={key_index}\n"
          f"LIGHTER_API_PRIVATE_KEY={priv}\n")


def main():
    ap = argparse.ArgumentParser(prog="hedgebot")
    ap.add_argument("command", choices=["check", "run", "status", "close-all", "setup-key"])
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--env", default=".env")
    args = ap.parse_args()
    cfg = load_config(args.config, args.env)
    setup_logging(cfg.data_dir)

    if args.command == "setup-key":
        asyncio.run(cmd_setup_key(cfg.lighter_network))
        return
    bot = HedgeBot(cfg)
    if args.command == "check":
        sys.exit(cmd_check(bot))
    elif args.command == "status":
        asyncio.run(cmd_status(bot))
    elif args.command == "close-all":
        if cfg.mode == "paper":
            print("Режим paper — на Lighter немає реальних позицій.")
            return
        if input("Закрити ВСІ хедж-позиції на Lighter? Напиши yes: ").strip().lower() == "yes":
            asyncio.run(bot.close_all())
    else:
        asyncio.run(bot.run())


if __name__ == "__main__":
    main()
