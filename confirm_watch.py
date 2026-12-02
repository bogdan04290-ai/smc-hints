# -*- coding: utf-8 -*-
"""
SMC MONSTER — СТОРОЖ ПОДТВЕРЖДЕНИЙ («Подсказки» в Telegram)

Ищет тот же вход, что помощник в tradingview/SMC_MONSTER.pine:
  зона POI на старшем ТФ (логика poi_core) -> цена касается зоны ->
  на 15м слом мелкой структуры в сторону сделки -> «✅ Подтверждение».
Присылает только подтверждения с местом до цели не меньше min_room R.

ТОЛЬКО ПОДСКАЗКИ:
  * ордеров не ставит, ключей Bybit не использует (только публичные свечи);
  * Telegram: только sendMessage (getUpdates не вызывает, поэтому не мешает
    MOMENTUM BOT, который принимает команды через тот же бот);
  * токен и chat_id берёт из .env / окружения, в логи их не пишет.

Запуск:
  python confirm_watch.py            — на ПК, проверка каждую минуту (run_hints.bat)
  python confirm_watch.py --once     — один проход (так запускает облако GitHub)
  python confirm_watch.py --test-msg — прислать в Telegram пробное сообщение
"""

import argparse
import calendar
import json
import logging
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)
import poi_core  # noqa: E402

CONFIG_FILE = os.path.join(BASE_DIR, "confirm_watch_config.json")
STATE_FILE = os.path.join(BASE_DIR, "data", "confirm_watch_state.json")
LOG_FILE = os.path.join(BASE_DIR, "logs", "confirm_watch.log")

M15 = 15 * 60_000
TF_MS = {"15": M15, "60": 3_600_000, "240": 14_400_000}
TF_NAME = {"15": "15м", "60": "1H", "240": "4H"}
BINANCE_TF = {"15": "15m", "60": "1h", "240": "4h"}

DEFAULT_CONFIG = {
    # «самые интересные» монеты; добавить/убрать — правьте confirm_watch_config.json
    "symbols": [
        "BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "BNBUSDT", "DOGEUSDT", "ADAUSDT",
        "AVAXUSDT", "LINKUSDT", "AAVEUSDT", "SUIUSDT", "LTCUSDT", "DOTUSDT", "NEARUSDT",
        "ZECUSDT", "ENAUSDT", "1000PEPEUSDT", "WIFUSDT", "TRXUSDT", "BCHUSDT", "ETCUSDT",
        "UNIUSDT", "INJUSDT", "ONDOUSDT",
    ],
    # ТФ зон. На истории (3 года, 24 монеты) плюс дал только 4H с местом до цели >= 2R;
    # 1H и 15м в минусе, поэтому по умолчанию выключены.
    "zone_tfs": ["240"],
    "min_room": 2.0,          # место до ближайшего встречного свинга старшего ТФ, в R
    "poll_sec": 60,
    "fresh_bars": 2,          # слать подтверждение, если оно не старше N свечей 15м (облако — шире)
    "piv": 3,                 # свинг 15м: свечей слева/справа (как cPiv в Pine)
    "wait_conf": 48,          # ждать подтверждение после касания, свечей 15м
    "win": 24,                # свинг для слома должен быть не раньше touch-24 свечей
    "buf": 0.05,              # отступ стопа за экстремум, в ATR старшего ТФ
    "max_ext": 0.5,           # не догонять: вход дальше 0.5 размера зоны от края — пропуск
    "max_wait": 60,           # ждать касания зоны, свечей старшего ТФ
    "room_swing": 5,          # свинги старшего ТФ для «места до цели»
    "source": "bybit",        # bybit | binance (облако США: Bybit может не пускать)
    "heartbeat": True,        # ПК отмечается в описании бота — облако тогда молчит
    "heartbeat_fresh_min": 25,
}

log = logging.getLogger("hints")


# ------------------------------------------------------------------ окружение

def load_env(path):
    """Мини-парсер .env (как в monster_bot.py). Переменные окружения важнее."""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE, encoding="utf-8") as f:
            user = json.load(f)
        cfg.update({k: v for k, v in user.items() if not k.startswith("_")})
    if os.environ.get("HINTS_SOURCE"):
        cfg["source"] = os.environ["HINTS_SOURCE"]
    return cfg


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {}
    st.setdefault("sent", {})
    return st


def save_state(st, now_ms):
    # храним отправленное за 14 дней — дальше не нужно
    st["sent"] = {k: v for k, v in st["sent"].items() if now_ms - v < 14 * 86_400_000}
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_FILE)


# ------------------------------------------------------------------ данные

def _get_json(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "smc-monster-hints"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def fetch_bybit(symbol, interval, limit):
    host = os.environ.get("BYBIT_PUBLIC_HOST", "https://api.bybit.com")
    q = urllib.parse.urlencode({"category": "linear", "symbol": symbol, "interval": interval, "limit": limit})
    for attempt in range(3):
        try:
            d = _get_json(f"{host}/v5/market/kline?{q}")
            if d.get("retCode") != 0:
                raise RuntimeError(f"bybit {symbol}: {d.get('retMsg')}")
            rows = list(reversed(d["result"]["list"]))
            return [{"timestamp": int(r[0]), "open": float(r[1]), "high": float(r[2]),
                     "low": float(r[3]), "close": float(r[4])} for r in rows]
        except (urllib.error.URLError, TimeoutError, OSError, RuntimeError):
            if attempt == 2:
                raise
            time.sleep(2 * (attempt + 1))


def fetch_binance(symbol, interval, limit):
    """Спот Binance (публичный data-api, открыт и для серверов в США). 1000PEPE -> PEPE x1000."""
    mult, sym = 1.0, symbol
    if sym.startswith("1000"):
        mult, sym = 1000.0, sym[4:]
    elif sym == "SHIB1000USDT":
        mult, sym = 1000.0, "SHIBUSDT"
    q = urllib.parse.urlencode({"symbol": sym, "interval": BINANCE_TF[interval], "limit": min(limit, 1000)})
    rows = _get_json(f"https://data-api.binance.vision/api/v3/klines?{q}")
    return [{"timestamp": int(r[0]), "open": float(r[1]) * mult, "high": float(r[2]) * mult,
             "low": float(r[3]) * mult, "close": float(r[4]) * mult} for r in rows]


def closed_only(bars, tf_ms, now_ms):
    """Только закрытые свечи (последняя у биржи ещё формируется)."""
    return [b for b in bars if b["timestamp"] + tf_ms <= now_ms]


# ------------------------------------------------------------------ логика

def pivots(H, L, n):
    """ph[i] = (цена, индекс) последнего подтверждённого к свече i свинг-хая (как ta.pivothigh)."""
    N = len(H)
    ph, pl = [None] * N, [None] * N
    lh = ll = None
    for i in range(N):
        c = i - n
        if c - n >= 0:
            v = H[c]
            if all(H[j] <= v for j in range(c - n, c)) and all(H[j] < v for j in range(c + 1, i + 1)):
                lh = (v, c)
            v = L[c]
            if all(L[j] >= v for j in range(c - n, c)) and all(L[j] > v for j in range(c + 1, i + 1)):
                ll = (v, c)
        ph[i], pl[i] = lh, ll
    return ph, pl


def scan(symbol, tf, htf, m15, cfg):
    """Все подтверждения в окне свечей. htf / m15 — закрытые свечи (dict), по возрастанию времени.
    Возвращает список событий; живой режим шлёт только свежие."""
    tf_ms = TF_MS[tf]
    if len(htf) < 30 or len(m15) < 50:
        return []
    T = [b["timestamp"] for b in m15]
    H = [b["high"] for b in m15]
    L = [b["low"] for b in m15]
    C = [b["close"] for b in m15]
    ph, pl = pivots(H, L, cfg["piv"])

    # зоны старшего ТФ + EMA100 и свинги для «места до цели»
    hc = [b["close"] for b in htf]
    ema, k = [], 2 / 101
    for j, x in enumerate(hc):
        ema.append(x if j == 0 else ema[-1] + k * (x - ema[-1]))
    SW = cfg["room_swing"]
    HH = [b["high"] for b in htf]
    LL = [b["low"] for b in htf]
    piv_hi, piv_lo = [], []
    for c in range(SW, len(htf) - SW):
        if HH[c] == max(HH[c - SW:c + SW + 1]):
            piv_hi.append((c + SW, HH[c]))
        if LL[c] == min(LL[c - SW:c + SW + 1]):
            piv_lo.append((c + SW, LL[c]))

    def room(hj, d, e, rk):
        lv = [p for (ci, p) in (piv_hi if d == 1 else piv_lo)
              if hj - 200 <= ci <= hj and (p > e if d == 1 else p < e)]
        if not lv:
            return 99.0, None
        t = min(lv) if d == 1 else max(lv)
        return d * (t - e) / rk, t

    st = poi_core.Structure(dict(cancel_ran=True))
    setups = {}
    pos = 0
    for j, b in enumerate(htf):
        su = st.update(b)
        if not su:
            continue
        start = b["timestamp"] + tf_ms          # действует после закрытия свечи старшего ТФ
        if start < T[0]:
            continue                             # 15м истории не хватает, чтобы честно отследить касание
        while pos < len(T) and T[pos] < start:
            pos += 1
        if pos < len(T):
            setups[pos] = dict(su, hj=j)

    events, state, su = [], 0, None
    for i in range(len(T)):
        hi, lo, c = H[i], L[i], C[i]
        if i in setups:
            su = dict(setups[i], i0=i)
            state = 1
        if state != 1:
            continue
        d = su["dir"]
        near, far = (su["top"], su["bot"]) if d == 1 else (su["bot"], su["top"])
        if (i - su["i0"]) * M15 > cfg["max_wait"] * tf_ms:
            state = 0
            continue
        if "t" not in su:
            if (lo <= near) if d == 1 else (hi >= near):
                su["t"], su["ext"] = i, (lo if d == 1 else hi)
            elif (hi >= su["tp1"]) if d == 1 else (lo <= su["tp1"]):
                state = 0                        # ушла к цели без нас
                continue
        if "t" not in su:
            continue
        su["ext"] = min(su["ext"], lo) if d == 1 else max(su["ext"], hi)
        if (c < far) if d == 1 else (c > far):
            state = 0                            # свеча закрылась за дальним краем — «не входить»
            continue
        if i - su["t"] > cfg["wait_conf"]:
            state = 0
            continue
        ref = ph[i - 1] if d == 1 else pl[i - 1]
        if not (ref and i > su["t"] and ref[1] >= su["t"] - cfg["win"] and ((c > ref[0]) if d == 1 else (c < ref[0]))):
            continue
        state = 0
        if cfg["max_ext"] is not None and d * (c - near) > cfg["max_ext"] * (su["top"] - su["bot"]):
            continue                             # ушла далеко от зоны — не догонять
        sl = su["ext"] - d * cfg["buf"] * su["atr"]
        rk = d * (c - sl)
        if rk <= 0:
            continue
        seg = H[su["i0"]:su["t"] + 1] if d == 1 else L[su["i0"]:su["t"] + 1]
        liq = max(seg) if d == 1 else min(seg)
        rr_liq = d * (liq - c) / rk
        rm, rm_px = room(su["hj"], d, c, rk)
        hj = su["hj"]
        events.append({
            "symbol": symbol, "tf": tf, "dir": d, "kind": su["kind"],
            "ts": T[i] + M15,                    # время закрытия свечи подтверждения
            "bar_ts": T[i], "zone_ts": su["ts"],
            "entry": c, "stop": sl, "risk": rk,
            "t2": c + d * 2 * rk, "t3": c + d * 3 * rk,
            "liq": liq, "rr_liq": rr_liq, "room": rm, "room_px": rm_px,
            "top": su["top"], "bot": su["bot"],
            "trend": (hc[hj] > ema[hj]) if d == 1 else (hc[hj] < ema[hj]),
            "swept": bool(su["liq"]), "strong": su["impulse_atr"] >= 3.0,
        })
    return events


def key_of(ev):
    return f"{ev['symbol']}|{ev['tf']}|{ev['dir']}|{ev['bar_ts']}"


# ------------------------------------------------------------------ сообщение

def fmt_px(x):
    a = abs(x)
    dec = 2 if a >= 100 else 3 if a >= 10 else 4 if a >= 1 else 5 if a >= 0.1 else 6 if a >= 0.01 else 8
    return f"{x:.{dec}f}"


def max_leverage(stop_pct):
    """Чтобы ликвидация была заметно дальше стопа: 1/плечо >= 1.5 * стоп + 0.5% (поддержка)."""
    lev = int(1 / (1.5 * stop_pct + 0.005))
    return max(1, min(20, lev))


def kyiv_time(ms):
    try:
        from zoneinfo import ZoneInfo
        import datetime as dt
        return dt.datetime.fromtimestamp(ms / 1000, ZoneInfo("Europe/Kyiv")).strftime("%d.%m %H:%M")
    except Exception:  # на Windows без tzdata — зимнее время Киева (UTC+2)
        return time.strftime("%d.%m %H:%M", time.gmtime(ms / 1000 + 2 * 3600))


def format_event(ev, cfg, last_price=None):
    side = "LONG 🟢" if ev["dir"] == 1 else "SHORT 🔴"
    stop_pct = ev["risk"] / ev["entry"]
    far = ev["liq"] if ev["rr_liq"] > 3 else ev["t3"]
    yes = lambda b: "✓" if b else "✗"  # noqa: E731
    room_txt = "открыто" if ev["room"] >= 99 else f"{ev['room']:.1f}R"
    sym = ev["symbol"]
    lines = [
        "━━━━━━━━━━━━━━━━━━",
        "💡 ПОДСКАЗКА | РУЧНОЙ ВХОД",
        "TradingView · сделка НЕ открыта",
        "━━━━━━━━━━━━━━━━━━",
        "",
        f"✅ Подтверждение {side} · {sym}",
        f"Зона {TF_NAME[ev['tf']]} ({ev['kind']}) · вход по 15м · {kyiv_time(ev['ts'])} Киев",
        "",
        f"Вход ~{fmt_px(ev['entry'])}" + (f" (сейчас {fmt_px(last_price)})" if last_price else ""),
        f"Стоп {fmt_px(ev['stop'])} ({stop_pct * 100:.2f}%)",
        f"2R {fmt_px(ev['t2'])} · 3R {fmt_px(ev['t3'])}",
        f"Ликвидность {fmt_px(ev['liq'])} (RR {ev['rr_liq']:.1f})",
        f"Дальняя цель {fmt_px(far)} · место до встречной зоны: {room_txt}",
        "",
        f"Чек-лист: тренд {TF_NAME[ev['tf']]} {yes(ev['trend'])} · зона ✓ · снятие ликвидности {yes(ev['swept'])}"
        f" · подтверждение ✓ · место ≥{cfg['min_room']:g}R ✓",
        f"Плечо не выше x{max_leverage(stop_pct)} — ликвидация должна быть дальше стопа",
        f"График {TF_NAME[ev['tf']]}: https://www.tradingview.com/chart/?symbol=BYBIT:{sym}.P&interval={ev['tf']}",
        "",
        "Это подсказка, не сигнал на вход. Проверь график — решение за тобой.",
        "#подсказка",
    ]
    if cfg.get("source") == "binance":
        lines.insert(-3, "☁️ Облако (ПК без света): цены Binance спот, на Bybit могут чуть отличаться")
    return "\n".join(lines)


# ------------------------------------------------------------------ Telegram (только отправка)

class Sender:
    def __init__(self, token, chat_id):
        self.token, self.chat_id = token, str(chat_id or "")
        self.enabled = bool(token and self.chat_id)

    def _call(self, method, params):
        data = urllib.parse.urlencode(params).encode()
        req = urllib.request.Request(f"https://api.telegram.org/bot{self.token}/{method}", data=data)
        with urllib.request.urlopen(req, timeout=20) as r:
            out = json.loads(r.read().decode())
        if not out.get("ok"):
            raise RuntimeError(f"telegram {method}: {out.get('description')}")
        return out["result"]

    def send(self, text):
        if not self.enabled:
            log.warning("Telegram не настроен (нет TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID) — сообщение только в логе")
            return False
        for attempt in range(4):
            try:
                self._call("sendMessage", {"chat_id": self.chat_id, "text": text,
                                           "disable_web_page_preview": "true"})
                return True
            except urllib.error.HTTPError as e:
                if e.code in (400, 403):
                    log.warning("Telegram отказал: HTTP %s", e.code)
                    return False
                time.sleep(3 * (attempt + 1))
            except Exception as e:  # сеть
                log.warning("Telegram: %s, повтор %d", type(e).__name__, attempt + 1)
                time.sleep(3 * (attempt + 1))
        return False

    # отметка «ПК на связи» в коротком описании бота (видно в профиле бота)
    HB = "Подсказки SMC: ПК на связи "

    def heartbeat(self, now_ms):
        if not self.token:
            return
        stamp = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(now_ms / 1000))
        try:
            self._call("setMyShortDescription", {"short_description": self.HB + stamp})
        except Exception as e:
            log.warning("heartbeat: %s", type(e).__name__)

    def pc_alive(self, now_ms, fresh_min):
        try:
            txt = self._call("getMyShortDescription", {}).get("short_description", "")
        except Exception:
            return False
        if not txt.startswith(self.HB):
            return False
        try:
            t = calendar.timegm(time.strptime(txt[len(self.HB):], "%Y-%m-%d %H:%M UTC"))
        except ValueError:
            return False
        return now_ms / 1000 - t < fresh_min * 60


# ------------------------------------------------------------------ проход

def run_once(cfg, state, sender, now_ms=None, fetch=None, fresh_bars=None):
    now_ms = now_ms or int(time.time() * 1000)
    real_net = fetch is None
    fetch = fetch or (fetch_binance if cfg["source"] == "binance" else fetch_bybit)
    fresh = (fresh_bars or cfg["fresh_bars"]) * M15
    sent_now = []
    for sym in cfg["symbols"]:
        try:
            m15 = closed_only(fetch(sym, "15", 1000), M15, now_ms)
        except Exception as e:
            log.warning("%s: нет свечей 15м (%s)", sym, e)
            continue
        if not m15 or now_ms - (m15[-1]["timestamp"] + M15) > 3 * M15:
            log.warning("%s: свечи 15м устарели", sym)
            continue
        for tf in cfg["zone_tfs"]:
            try:
                htf = closed_only(fetch(sym, tf, 300), TF_MS[tf], now_ms)
            except Exception as e:
                log.warning("%s %s: нет свечей (%s)", sym, tf, e)
                continue
            for ev in scan(sym, tf, htf, m15, cfg):
                k = key_of(ev)
                if k in state["sent"] or now_ms - ev["ts"] > fresh:
                    continue
                if ev["room"] < cfg["min_room"]:
                    log.info("пропуск %s: место до цели %.1fR < %.1fR", k, ev["room"], cfg["min_room"])
                    state["sent"][k] = now_ms     # отмечаем, чтобы не логировать каждую минуту
                    continue
                text = format_event(ev, cfg, last_price=m15[-1]["close"])
                log.info("ПОДТВЕРЖДЕНИЕ %s вход %s стоп %s место %.1fR", k, fmt_px(ev["entry"]),
                         fmt_px(ev["stop"]), ev["room"])
                if sender.send(text):
                    state["sent"][k] = now_ms
                    sent_now.append(ev)
        if real_net:
            time.sleep(0.15)                      # бережём лимиты биржи
    return sent_now


def setup_logging():
    os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fh = logging.FileHandler(LOG_FILE, encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root.addHandler(fh)
    root.addHandler(sh)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="один проход (облако)")
    ap.add_argument("--cloud", action="store_true", help="облако: молчать, если ПК на связи")
    ap.add_argument("--test-msg", action="store_true", help="пробное сообщение в Telegram")
    args = ap.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    setup_logging()
    load_env(os.path.join(BASE_DIR, ".env"))
    cfg = load_config()
    sender = Sender(os.environ.get("TELEGRAM_BOT_TOKEN", ""), os.environ.get("TELEGRAM_CHAT_ID", ""))

    if args.test_msg:
        ok = sender.send("💡 Подсказки SMC MONSTER подключены.\nБуду присылать только «✅ Подтверждение» "
                         f"по зонам {', '.join(TF_NAME[t] for t in cfg['zone_tfs'])} с местом до цели "
                         f"≥{cfg['min_room']:g}R. Монет: {len(cfg['symbols'])}.")
        print("отправлено" if ok else "НЕ отправлено — проверьте TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID в .env")
        return

    if args.once:
        now = int(time.time() * 1000)
        if args.cloud and cfg["heartbeat"] and sender.pc_alive(now, cfg["heartbeat_fresh_min"]):
            log.info("ПК на связи — облако пропускает проход")
            save_state(load_state(), now)        # файл нужен шагу «Save sent list»
            return
        state = load_state()
        # облако запускается раз в 5–20 мин (GitHub опаздывает) — окно свежести шире
        run_once(cfg, state, sender, now_ms=now, fresh_bars=6 if args.cloud else None)
        save_state(state, now)
        return

    log.info("Сторож подтверждений запущен: %d монет, зоны %s, место >= %sR",
             len(cfg["symbols"]), ",".join(TF_NAME[t] for t in cfg["zone_tfs"]), cfg["min_room"])
    state = load_state()
    last_hb, done_slot = 0, None
    while True:
        now = int(time.time() * 1000)
        try:
            if cfg["heartbeat"] and now - last_hb > 10 * 60_000:
                sender.heartbeat(now)
                last_hb = now
            # проход — один раз после закрытия каждой 15м свечи (+15 с, чтобы биржа успела её отдать)
            slot = now // M15
            if slot != done_slot and now % M15 >= 15_000:
                run_once(cfg, state, sender, now_ms=now)
                save_state(state, now)
                done_slot = slot
        except Exception:
            log.exception("ошибка прохода — повторю через минуту")
        time.sleep(cfg["poll_sec"])


if __name__ == "__main__":
    main()
