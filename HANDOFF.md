# Передача контексту (для нової сесії Claude)

Цей файл — підсумок попередньої розмови з користувачем, щоб продовжити роботу в новій сесії.
Спілкування — українською, простими словами (користувач не програміст).

## Мета користувача
Фармити поінти з мінімальними витратами й без ризику руху ціни (дельта-нейтрально).
Початковий депозит: ~$100 на кожній біржі; далі, якщо все добре, — більше.

## Що з'ясували (грудень 2026)
- **Nado** (перп-DEX на Ink): програма поінтів **закінчилась 13.11.2026** (Season 2 [Ended]).
  Зараз торгівля дає лише шанс на PRIME waitlist. Тому Nado відкинули.
- **Kraken Pro, Ink Points**: за офіційною сторінкою підтримки Kraken **торгівля через API
  поінтів не дає**, лише ручна. Wash trading заборонений.
- **Tydro** (лендинг на Ink, форк Aave): Season 2 поінтів, судячи з усього, триває (з 21.05.2026
  до TGE INK). Це пасивний депозит, бот не потрібен. Користувач може зробити це сам.
- **Lighter на Robinhood Chain** (`api.rh.lighter.xyz`, chain id 466324): активна програма
  «Lighter on Robinhood Chain Points» (обсяг, утримання позицій тощо; мультиакаунти й «фарм»
  заборонені). Комісії maker/taker = **0**. Мінімальний ордер: BTC 0.0002 і $10.

## Обрана схема (користувач погодив)
**Kraken Futures вручну + автоматичний хедж на Lighter (Robinhood Chain).**
Користувач сам торгує ф'ючерсами на Kraken Pro (рахуються поінти Ink). Бот читає його позиції
ключем **лише для читання** і тримає протилежну позицію такого ж розміру на Lighter.

## Стан коду
Репозиторій: https://github.com/sergey090977/- , гілка `claude/funny-curie-34knmo`.
- `hedgebot/` — бот (Python): `kraken.py` (лише читання), `lighter_ex.py` (SDK `lighter-sdk`),
  `bot.py` (логіка дзеркалення + захист), `__main__.py` (команди check/run/status/close-all/setup-key).
- `README.md` — повна інструкція українською; `deploy/install.sh` — встановлення + служба systemd.
- Перевірено: логіка на імітації (усі сценарії), реальні публічні API Lighter RH і Kraken Futures.
- **Не перевірено:** зі справжніми ключами користувача та реальні ордери на Lighter.

## Сервер користувача
Ubuntu 22.04.5, Python 3.10.12, 15 ГБ RAM (≈8 ГБ вільно), хост `Tesnet1`, там працюють ноди.
Бот обмежений у службі: MemoryMax=400M, CPUQuota=25 %.

## Наступні кроки
1. На сервері: `apt-get install -y git python3-venv`, потім
   `cd /opt && git clone -b claude/funny-curie-34knmo https://github.com/sergey090977/-.git hedgebot`,
   потім `cd /opt/hedgebot && bash deploy/install.sh`.
2. Користувач створює ключ **Kraken Futures з правом лише «General API — Read Only»** і робить
   депозит ~$100 на Lighter (Robinhood Chain). Ключі він вписує в `/opt/hedgebot/.env` САМ:
   не проси надсилати їх у чат.
3. `.venv/bin/python -m hedgebot check` → виправити помилки.
4. Тест у `mode: paper` (`config.yaml`): користувач відкриває на Kraken 0.0003 BTC
   і дивиться, що пише бот.
5. API-ключ Lighter: через інтерфейс Lighter або `python -m hedgebot setup-key`
   (з обмеженням за IP сервера). Потім `mode: live`, знову `check`,
   `systemctl enable --now hedgebot`.
6. Необов'язково: Telegram-сповіщення (TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID у `.env`).
