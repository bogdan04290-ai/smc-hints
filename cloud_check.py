#!/usr/bin/env python3
"""Проверка: пускает ли Bybit серверы GitHub (для переноса MOMENTUM BOT в облако).
Ключи не нужны: только публичные запросы. Результат — в Telegram."""
import json
import os
import urllib.parse
import urllib.request

CHECKS = [
    ("Bybit публичные данные (api.bybit.com)", "https://api.bybit.com/v5/market/kline?category=linear&symbol=BTCUSDT&interval=240&limit=2"),
    ("Bybit запасной домен (api.bytick.com)", "https://api.bytick.com/v5/market/kline?category=linear&symbol=BTCUSDT&interval=240&limit=2"),
    ("Bybit DEMO (api-demo.bybit.com)", "https://api-demo.bybit.com/v5/market/time"),
    ("Binance спот (для подсказок)", "https://data-api.binance.vision/api/v3/time"),
]


def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "smc-check"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode())


def main():
    try:
        d = get("https://ipinfo.io/json")
        where = f"{d.get('country')}, {d.get('org')}"
    except Exception:
        where = "неизвестно"
    lines, ok = [f"🔎 Проверка облака GitHub\nСервер: {where}"], {}
    for name, url in CHECKS:
        try:
            d = get(url)
            good = d.get("retCode", 0) == 0 if isinstance(d, dict) else True
            ok[name] = good
            lines.append(("✅ " if good else "❌ ") + name + ("" if good else f": {str(d)[:120]}"))
        except Exception as e:
            ok[name] = False
            lines.append(f"❌ {name}: {str(e)[:120]}")
    demo = ok[CHECKS[2][0]]
    public = ok[CHECKS[0][0]] or ok[CHECKS[1][0]]
    if demo and public:
        lines.append("\n🎉 MOMENTUM BOT может работать в облаке GitHub.")
    else:
        lines.append("\n⛔ Bybit не пускает серверы GitHub — для MOMENTUM BOT нужен план Б (сервер в Европе).")
    text = "\n".join(lines)
    print(text)
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if token and chat:
        data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
        try:
            urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=20)
        except Exception as e:
            print("telegram:", type(e).__name__)


if __name__ == "__main__":
    main()
