# -*- coding: utf-8 -*-
"""
POI CORE — логика Smart Money, та же, что в tradingview/SMC_MONSTER.pine.

Чистые расчёты без биржи и без сети:
  структура (свинги, BOS / CHoCH) -> импульс -> ордер-блок -> проверка FVG ->
  зона POI -> вход лимитным ордером, стоп за зоной, три тейка в R.

Все решения — только по ЗАКРЫТЫМ свечам. Свеча = dict(timestamp, open, high, low, close).
"""

DEFAULTS = {
    "swing_len": 5,          # длина свинга (свечей слева и справа)
    "trade_choch": True,     # торговать и после смены тренда (CHoCH)
    "ob_body": False,        # ордер-блок по телу свечи
    "ob_search": 5,          # сколько свечей искать ордер-блок до начала импульса
    "need_fvg": True,        # только если в импульсе есть FVG
    "fvg_min": 0.3,          # мин. размер FVG, в ATR
    "disp_min": 2.0,         # мин. сила импульса, в ATR
    "need_sweep": False,     # только после снятия ликвидности
    "direction": "both",     # both | long | short
    "entry_mode": "edge",    # edge — край зоны, mid — середина
    "buf_atr": 0.1,          # отступ стопа за зону, в ATR
    "max_risk_atr": 4.0,     # макс. размер стопа, в ATR
    "max_wait": 60,          # ждать возврата в зону, свечей
    "cancel_ran": False,     # отменять, если цена дошла до TP1 без входа
    "r1": 2.0, "p1": 50.0,   # тейк 1: расстояние в R и доля позиции, %
    "r2": 3.0, "p2": 30.0,   # тейк 2
    "r3": 5.0,               # тейк 3 — остаток позиции
    "use_be": True,          # после тейка 1 стоп в безубыток
}

ATR_LEN = 14
LOOKBACK = 200


def params(over=None):
    p = dict(DEFAULTS)
    p.update({k: v for k, v in (over or {}).items() if k in DEFAULTS})
    return p


class Structure:
    """Пошаговый разбор структуры. update(bar) возвращает сетап (dict) или None.
    Сетап НЕ учитывает, есть ли уже сделка — это решает тот, кто торгует."""

    def __init__(self, p=None):
        self.p = params(p)
        self.b = []
        self.atr = None
        self._tr = []
        self.trend = 0
        self.last_high = self.prev_high = None
        self.last_high_bar = None
        self.high_broken = True
        self.last_low = self.prev_low = None
        self.last_low_bar = None
        self.low_broken = True
        self.event = None        # что случилось на последней свече: None | (dir, "BOS"/"CHoCH")

    # --- ATR как в TradingView (RMA 14) ---
    def _atr_step(self, bar):
        if len(self.b) >= 2:
            pc = self.b[-2]["close"]
            tr = max(bar["high"] - bar["low"], abs(bar["high"] - pc), abs(bar["low"] - pc))
        else:
            tr = bar["high"] - bar["low"]
        if self.atr is None:
            self._tr.append(tr)
            if len(self._tr) == ATR_LEN:
                self.atr = sum(self._tr) / ATR_LEN
        else:
            self.atr = (self.atr * (ATR_LEN - 1) + tr) / ATR_LEN

    def _pivot(self, key, sign):
        """Подтверждённый свинг на свече t-L (как ta.pivothigh / ta.pivotlow)."""
        L, t = self.p["swing_len"], len(self.b) - 1
        c = t - L
        if c - L < 0:
            return None
        v = self.b[c][key] * sign
        for i in range(c - L, c):
            if self.b[i][key] * sign > v:
                return None
        for i in range(c + 1, t + 1):
            if self.b[i][key] * sign >= v:
                return None
        return self.b[c][key]

    def update(self, bar):
        self.b.append(bar)
        if len(self.b) > 1200:                      # память не растёт бесконечно
            cut = len(self.b) - 800
            self.b = self.b[cut:]
            if self.last_high_bar is not None:
                self.last_high_bar -= cut
            if self.last_low_bar is not None:
                self.last_low_bar -= cut
        self._atr_step(bar)
        t = len(self.b) - 1
        L = self.p["swing_len"]
        self.event = None

        ph = self._pivot("high", 1)
        pl = self._pivot("low", -1)
        if ph is not None:
            self.prev_high, self.last_high = self.last_high, ph
            self.last_high_bar, self.high_broken = t - L, False
        if pl is not None:
            self.prev_low, self.last_low = self.last_low, pl
            self.last_low_bar, self.low_broken = t - L, False

        c = bar["close"]
        bull = (not self.high_broken) and self.last_high is not None and c > self.last_high
        bear = (not self.low_broken) and self.last_low is not None and c < self.last_low
        setup = None
        if bull:
            choch = self.trend == -1
            self.trend, self.high_broken = 1, True
            self.event = (1, "CHoCH" if choch else "BOS")
            if self.p["direction"] != "short" and (self.p["trade_choch"] or not choch):
                setup = self._setup(1, choch) or setup
        if bear:
            choch = self.trend == 1
            self.trend, self.low_broken = -1, True
            self.event = (-1, "CHoCH" if choch else "BOS")
            if self.p["direction"] != "long" and (self.p["trade_choch"] or not choch):
                setup = self._setup(-1, choch) or setup
        return setup

    def _setup(self, d, choch):
        p, b, t, atr = self.p, self.b, len(self.b) - 1, self.atr
        if atr is None or atr <= 0:
            return None
        ext, opp = ("low", "high") if d == 1 else ("high", "low")
        piv_bar = self.last_high_bar if d == 1 else self.last_low_bar
        n = min(t - piv_bar, LOOKBACK, t)
        # начало импульса: крайняя точка с момента пробитого свинга
        o_off, o_px = 0, b[t][ext]
        for i in range(1, n + 1):
            v = b[t - i][ext]
            if (v < o_px) if d == 1 else (v > o_px):
                o_px, o_off = v, i
        # ордер-блок: последняя встречная свеча у начала импульса
        ob_off = o_off
        for j in range(o_off, o_off + p["ob_search"] + 1):
            if t - j < 0:
                break
            x = b[t - j]
            if (x["close"] < x["open"]) if d == 1 else (x["close"] > x["open"]):
                ob_off = j
                break
        ob = b[t - ob_off]
        if d == 1:
            z_top = max(ob["open"], ob["close"]) if p["ob_body"] else ob["high"]
            z_bot = ob["low"]
        else:
            z_bot = min(ob["open"], ob["close"]) if p["ob_body"] else ob["low"]
            z_top = ob["high"]
        # FVG внутри импульса
        has_fvg = False
        for i in range(0, o_off):
            if t - i - 2 < 0:
                break
            gap = (b[t - i]["low"] - b[t - i - 2]["high"]) if d == 1 else (b[t - i - 2]["low"] - b[t - i]["high"])
            if gap > 0 and gap >= p["fvg_min"] * atr:
                has_fvg = True
                break
        # снятие ликвидности
        if d == 1:
            ll, pv = self.last_low, self.prev_low
            swept = (ll is not None and o_px < ll) or (ll is not None and pv is not None and o_px == ll and o_px < pv)
        else:
            lh, pv = self.last_high, self.prev_high
            swept = (lh is not None and o_px > lh) or (lh is not None and pv is not None and o_px == lh and o_px > pv)
        c = b[t]["close"]
        if d == 1:
            entry = z_top if p["entry_mode"] == "edge" else (z_top + z_bot) / 2
            stop = min(z_bot, o_px) - p["buf_atr"] * atr
        else:
            entry = z_bot if p["entry_mode"] == "edge" else (z_top + z_bot) / 2
            stop = max(z_top, o_px) + p["buf_atr"] * atr
        risk = d * (entry - stop)
        ok = (d * (c - entry) > 0 and risk > 0 and risk <= p["max_risk_atr"] * atr
              and d * (c - o_px) >= p["disp_min"] * atr
              and (not p["need_fvg"] or has_fvg) and (not p["need_sweep"] or swept))
        if not ok:
            return None
        return {
            "dir": d, "kind": "CHoCH" if choch else "BOS", "entry": entry, "stop": stop, "risk": risk,
            "tp1": entry + d * p["r1"] * risk, "tp2": entry + d * p["r2"] * risk, "tp3": entry + d * p["r3"] * risk,
            "top": z_top, "bot": z_bot, "ob_ts": ob["timestamp"], "ts": b[t]["timestamp"],
            "liq": bool(swept), "fvg": has_fvg, "atr": atr, "impulse_atr": d * (c - o_px) / atr,
        }


def analyze(bars, p=None):
    """Прогон по окну закрытых свечей. Возвращает (structure, setup_на_последней_свече | None)."""
    s = Structure(p)
    setup = None
    for bar in bars:
        setup = s.update(bar)
    return s, setup


# --------------------------------------------------------------------------- проверка на истории
def backtest(bars, p=None, fee=0.00055, slip=0.0005, entry_bar="path"):
    """Прогон тех же правил, что в TradingView. Результат сделки — в R (доля риска).
    Осторожные допуски: если в одной свече задеты и стоп, и тейк — считаем стоп.
    Свеча входа (главная неопределённость 4H-теста): entry_bar =
      "none" — тейки на свече входа не засчитываем (пессимистично),
      "all"  — засчитываем всегда (оптимистично: максимум мог быть ДО входа),
      "path" — как тестер TradingView: если открытие ближе к минимуму, свеча шла вниз-вверх
               (лонг: вход, потом максимум — тейк засчитан), иначе вверх-вниз (не засчитан)."""
    p = params(p)
    s = Structure(p)
    state, su, trades = 0, None, []
    pos = be = t1 = t2 = 0
    r_sum = 0.0
    for k, bar in enumerate(bars):
        hi, lo = bar["high"], bar["low"]
        if state == 1:
            d = su["dir"]
            if (lo <= su["entry"]) if d == 1 else (hi >= su["entry"]):
                state, pos, be, t1, t2, r_sum = 2, 1.0, False, False, False, 0.0
                su["in_k"] = k
                cost = su["entry"] * fee / su["risk"]
                r_sum -= cost
            elif k - su["k"] > p["max_wait"] or (p["cancel_ran"] and ((hi >= su["tp1"]) if d == 1 else (lo <= su["tp1"]))):
                state = 0
        if state == 2:
            d, e, rk = su["dir"], su["entry"], su["risk"]
            stop = e if be else su["stop"]
            hit_stop = (lo <= stop) if d == 1 else (hi >= stop)
            if hit_stop:
                px = stop * (1 - d * slip)
                r_sum += pos * (d * (px - e) / rk - px * fee / rk)
                pos = 0
            else:
                hi_tp, lo_tp = hi, lo
                if su["in_k"] == k and entry_bar != "all":
                    low_first = (bar["open"] - lo) < (hi - bar["open"])
                    fav_after = entry_bar == "path" and (low_first if d == 1 else not low_first)
                    if not fav_after:                    # после входа цена дошла только до закрытия
                        hi_tp = lo_tp = bar["close"]
                for flag, tp, share in ((1, su["tp1"], p["p1"] / 100), (2, su["tp2"], p["p2"] / 100), (3, su["tp3"], None)):
                    if pos <= 0:
                        break
                    done = t1 if flag == 1 else t2 if flag == 2 else False
                    if done:
                        continue
                    if (hi_tp >= tp) if d == 1 else (lo_tp <= tp):
                        q = pos if share is None else min(share, pos)
                        r_sum += q * (d * (tp - e) / rk - tp * fee / rk)
                        pos -= q
                        if flag == 1:
                            t1 = True
                        elif flag == 2:
                            t2 = True
                if t1 and p["use_be"]:
                    be = True                       # действует со следующей свечи
            if pos <= 1e-9:
                trades.append({"ts": su["ts"], "in_ts": bars[su["in_k"]]["timestamp"], "out_ts": bar["timestamp"],
                               "dir": d, "r": r_sum, "kind": su["kind"], "risk_pct": rk / e})
                state = 0
        new = s.update(bar)
        if new and state != 2:
            su = dict(new, k=k)
            state = 1
    return trades
