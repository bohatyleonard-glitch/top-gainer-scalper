#!/usr/bin/env python3
"""
APEX backtester: RSI (3 nákupné zóny) + HMA trend filter, SL / Break-Even / TTP.

Pouziva rovnake indikatory a vystupnu logiku ako bot (bot_v3.py), len nad historickymi
sviecami. Len standardna kniznica Pythonu (ziadne pip install).

POUZITIE (spusti u seba, potrebuje internet):
  python backtest.py --fetch --days 365            # stiahne 15m sviecky z OKX do ./data
  python backtest.py                               # backtest s nastaveniami bota
  python backtest.py --optimize                    # hladanie parametrov (train 70 % / test 30 %)
  python backtest.py --quote USDT                  # USDT pary (hlbsia historia nez USDC)
  python backtest.py --synthetic                   # test kodu na umelych datach (vysledky NIC nehovoria)

DOLEZITE: backtest je len odhad. Nezachyti tenku knihu, vypadky ani zmenu trhu. Ak backtest nevyjde
v plus aj na NEVIDENEJ casti dat (test), strategiu nenasadzuj. Ziadny vysledok nezarucuje zisk.
"""
import argparse, csv, json, math, os, random, statistics, sys, time, urllib.request, urllib.error
from collections import defaultdict
from itertools import product

TF_SEC = {"1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800, "1H": 3600, "4H": 14400}

DEFAULT_PAIRS = ["SOL", "ETH", "BTC", "LINK", "SUI", "DOGE", "NEAR", "AAVE", "AVAX", "ADA", "XRP", "BNB"]

# Predvolene nastavenia = profil bota (bot_v3.py); uprav podla seba
PRESET = dict(
    zones=(30.0, 40.0, 50.0), rsi_len=14, sell_level=60.0, rsi_sell_exit=True,
    hma=True, hma_period=65, candle="normal",           # "normal" | "ha"
    sl_pct=1.20, be_enabled=True, be_act=0.60, be_reserve=0.45,
    ttp_enabled=True, ttp_lock=1.00, ttp_trail=0.35,
    cooldown_sec=900, fee_pct=0.10, slip_pct=0.05,      # poplatok a slippage na STRANU (%)
    budget=500.0, max_parallel=4,
    intrabar="worst",   # poradie pohybu vnutri sviecky: "worst" = pesimisticky, "best" = optimisticky
)

# ----------------------------------------------------------------------------------------
# Indikatory (1:1 s botom)
# ----------------------------------------------------------------------------------------
def rsi_tv(closes, length):
    n = len(closes)
    out = [None] * n
    if n <= length or length < 2:
        return out
    gains = [0.0] * n; losses = [0.0] * n
    for i in range(1, n):
        d = closes[i] - closes[i - 1]
        if d > 0: gains[i] = d
        elif d < 0: losses[i] = -d
    ag = sum(gains[1:length + 1]) / length
    al = sum(losses[1:length + 1]) / length
    out[length] = (100.0 if ag > 0 else 50.0) if al == 0 else 100.0 - 100.0 / (1.0 + ag / al)
    a = 1.0 / length
    for i in range(length + 1, n):
        ag = (ag * (length - 1) + gains[i]) * a
        al = (al * (length - 1) + losses[i]) * a
        out[i] = (100.0 if ag > 0 else 50.0) if al == 0 else 100.0 - 100.0 / (1.0 + ag / al)
    return out

def wma(values, period):
    period = max(1, int(period)); out = [None] * len(values)
    den = period * (period + 1) / 2.0
    for i in range(period - 1, len(values)):
        w = values[i - period + 1:i + 1]
        out[i] = sum((j + 1) * v for j, v in enumerate(w)) / den
    return out

def hma(closes, period=65):
    period = max(2, int(period)); half = max(1, math.floor(period / 2)); root = max(1, round(math.sqrt(period)))
    wh, wf = wma(closes, half), wma(closes, period)
    diff = [(2.0 * wh[i] - wf[i]) if wh[i] is not None and wf[i] is not None else 0.0 for i in range(len(closes))]
    raw = wma(diff, root)
    first = period + root - 2
    return [v if i >= first else None for i, v in enumerate(raw)]

def trend_state(ma, closes, slope_bars=1, require_price_pos=True):
    states = [0] * len(ma); state = 0
    for i, m in enumerate(ma):
        if m is not None and i >= slope_bars and ma[i - slope_bars] is not None:
            rising = m > ma[i - slope_bars]; falling = m < ma[i - slope_bars]
            if rising and (not require_price_pos or closes[i] >= m): state = 1
            elif falling and (not require_price_pos or closes[i] <= m): state = -1
        states[i] = state
    return states

def heikin_ashi_closes(c):
    out = []; po = pc = None
    for t, o, h, l, cl in c:
        hc = (o + h + l + cl) / 4.0
        ho = (o + cl) / 2.0 if po is None else (po + pc) / 2.0
        out.append(hc); po, pc = ho, hc
    return out

# ----------------------------------------------------------------------------------------
# Data
# ----------------------------------------------------------------------------------------
BASES = ["https://eea.okx.com", "https://www.okx.com"]

def http_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "apex-backtest/1.0"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8"))

def fetch_candles(inst, bar, days, outdir):
    """Stiahne uzavrete sviecky [ts, o, h, l, c] (vzostupne). Pouziva cache v ./data."""
    os.makedirs(outdir, exist_ok=True)
    path = os.path.join(outdir, f"{inst}_{bar}.json")
    need_from = (time.time() - days * 86400) * 1000
    have = []
    if os.path.exists(path):
        have = json.load(open(path))
    rows = {int(r[0]): r for r in have}
    after = None; calls = 0
    while True:
        q = f"/api/v5/market/history-candles?instId={inst}&bar={bar}&limit=100" + (f"&after={after}" if after else "")
        data = None
        for base in BASES:
            try:
                data = http_json(base + q); break
            except Exception:
                continue
        if not data or data.get("code") != "0" or not data.get("data"):
            break
        batch = data["data"]
        for r in batch:
            if len(r) > 8 and str(r[8]) != "1":
                continue  # neuzavreta sviecka
            rows[int(r[0])] = [int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4])]
        oldest = int(batch[-1][0])
        calls += 1
        if oldest <= need_from or oldest == after:
            break
        after = oldest
        time.sleep(0.12)
    out = [rows[k] for k in sorted(rows) if k >= need_from]
    json.dump(out, open(path, "w"))
    return out

def load_candles(inst, bar, outdir):
    path = os.path.join(outdir, f"{inst}_{bar}.json")
    return json.load(open(path)) if os.path.exists(path) else []

def synthetic(n=12000, seed=1, tf_ms=900_000):
    """Umele data (nahodna prechadzka s rezimami). SLUZI LEN NA TEST KODU."""
    rnd = random.Random(seed); p = 100.0; t = 1_700_000_000_000; out = []; drift = 0.0
    for i in range(n):
        if i % 500 == 0: drift = rnd.uniform(-0.0004, 0.0005)
        o = p; ret = drift + rnd.gauss(0, 0.004); c = o * (1 + ret)
        h = max(o, c) * (1 + abs(rnd.gauss(0, 0.0015))); l = min(o, c) * (1 - abs(rnd.gauss(0, 0.0015)))
        out.append([t, o, h, l, c]); p = c; t += tf_ms
    return out

# ----------------------------------------------------------------------------------------
# Simulacia jednej mince
# ----------------------------------------------------------------------------------------
class Precomp:
    """Indikatory sa pocitaju raz na (mincu, typ sviecky, HMA)."""
    def __init__(self, candles):
        self.c = candles
        self.closes = [x[4] for x in candles]
        self._rsi = {}; self._trend = {}
    def rsi(self, candle, length):
        k = (candle, length)
        if k not in self._rsi:
            src = heikin_ashi_closes(self.c) if candle == "ha" else self.closes
            self._rsi[k] = rsi_tv(src, length)
        return self._rsi[k]
    def trend(self, period):
        if period not in self._trend:
            self._trend[period] = trend_state(hma(self.closes, period), self.closes)
        return self._trend[period]

def simulate_symbol(sym, pc, P, tf_sec=900):
    c = pc.c; n = len(c)
    rsi = pc.rsi(P["candle"], P["rsi_len"])
    tr = pc.trend(P["hma_period"]) if P["hma"] else None
    zones = sorted(P["zones"]); cd_bars = max(1, math.ceil(P["cooldown_sec"] / tf_sec))
    fee = P["fee_pct"] / 100.0; slip = P["slip_pct"] / 100.0
    trades = []; pos = None; last_exit = -10**9; pending_entry = None; pending_exit = None

    def close(idx, price, reason, ts):
        nonlocal pos, last_exit
        exit_px = price * (1 - slip)
        ret = (1 - fee) * (1 - fee) * exit_px / pos["entry"] - 1.0   # fee na vstupe znizuje mnozstvo, fee na vystupe z USDC
        trades.append(dict(sym=sym, entry_ts=pos["ts"], exit_ts=ts, entry=pos["entry"], exit=exit_px,
                           ret_pct=ret * 100.0, zone=pos["zone"], reason=reason,
                           bars=idx - pos["idx"], max_gain_pct=(pos["high"] / pos["entry"] - 1) * 100.0))
        pos = None; last_exit = idx

    for i in range(n):
        ts, o, h, l, cl = c[i]
        # 1) vstup na otvoreni tejto sviecky (signal z predchadzajucej uzavretej)
        if pending_entry is not None and pos is None:
            pos = dict(entry=o * (1 + slip), idx=i, ts=ts, high=o, be=False, ttp=False, zone=pending_entry)
        pending_entry = None
        # 2) RSI SELL signal z predchadzajucej sviecky -> vystup na otvoreni
        if pending_exit and pos is not None:
            close(i, o, "RSI SELL", ts)
        pending_exit = False
        # 3) vystupy v ramci sviecky (pesimisticke poradie: najprv stop, potom aktualizacia a trailing)
        if pos is not None:
            e = pos["entry"]
            def stop_now():
                if P["ttp_enabled"] and pos["ttp"]:
                    return max(e * (1 + P["ttp_lock"] / 100), pos["high"] * (1 - P["ttp_trail"] / 100)), "TTP"
                if P["be_enabled"] and pos["be"]:
                    return e * (1 + P["be_reserve"] / 100), "BE"
                return e * (1 - P["sl_pct"] / 100), "SL"
            s, why = stop_now()
            if l <= s:
                close(i, min(o, s), why, ts)
            else:
                pos["high"] = max(pos["high"], h)
                if P["be_enabled"] and not pos["be"] and (pos["high"] / e - 1) * 100 >= P["be_act"]:
                    pos["be"] = True
                if P["ttp_enabled"] and not pos["ttp"] and pos["high"] >= e * (1 + P["ttp_lock"] / 100):
                    pos["ttp"] = True
                s2, why2 = stop_now()
                # "worst": predpoklad high -> low, takze sprisneny stop sa v tej istej sviecke uz mohol trafit.
                # "best": predpoklad low -> high, sprisneny stop plati az od dalsej sviecky.
                if P.get("intrabar", "worst") == "worst" and s2 > s and l <= s2:
                    close(i, s2, why2, ts)
        # 4) signaly na uzavreti tejto sviecky
        if i >= 1 and rsi[i] is not None and rsi[i - 1] is not None:
            rp, rc = rsi[i - 1], rsi[i]
            if pos is None and i + 1 < n and (i - last_exit) >= cd_bars:
                crossed = [z for z in zones if rp <= z < rc]
                if crossed and (not P["hma"] or tr[i] == 1):
                    idx_z = P["zones"].index(crossed[0]) + 1 if crossed[0] in P["zones"] else 0
                    pending_entry = f"BUY{idx_z}@{crossed[0]:.0f}"
            if pos is not None and P["rsi_sell_exit"] and rp >= P["sell_level"] > rc:
                pending_exit = True
    if pos is not None:  # otvorenu poziciu na konci dat zavrie za posledny close (oznacena)
        close(n - 1, c[-1][4], "KONIEC DAT", c[-1][0])
    return trades

# ----------------------------------------------------------------------------------------
# Portfolio + metriky
# ----------------------------------------------------------------------------------------
def apply_portfolio(trades, max_parallel):
    """Obmedzi sucasne otvorene pozicie na max_parallel (chronologicky)."""
    trades = sorted(trades, key=lambda t: t["entry_ts"]); open_exits = []; kept = []
    for t in trades:
        open_exits = [x for x in open_exits if x > t["entry_ts"]]
        if len(open_exits) < max_parallel:
            kept.append(t); open_exits.append(t["exit_ts"])
    return kept

def metrics(trades, budget, max_parallel):
    if not trades:
        return dict(n=0)
    rets = [t["ret_pct"] for t in trades]
    wins = [r for r in rets if r > 0]; losses = [r for r in rets if r <= 0]
    pnl = [budget * r / 100.0 for r in rets]
    gp = sum(p for p in pnl if p > 0); gl = -sum(p for p in pnl if p < 0)
    ordered = sorted(trades, key=lambda t: t["exit_ts"])
    eq = 0.0; peak = 0.0; mdd = 0.0; streak = 0; worst_streak = 0
    for t in ordered:
        p = budget * t["ret_pct"] / 100.0; eq += p; peak = max(peak, eq); mdd = max(mdd, peak - eq)
        streak = streak + 1 if p <= 0 else 0; worst_streak = max(worst_streak, streak)
    capital = budget * max_parallel
    days = max(1.0, (ordered[-1]["exit_ts"] - ordered[0]["entry_ts"]) / 86_400_000)
    return dict(n=len(trades), win_rate=len(wins) / len(rets) * 100, avg_win=(statistics.mean(wins) if wins else 0.0),
                avg_loss=(statistics.mean(losses) if losses else 0.0), expectancy=statistics.mean(rets),
                profit_factor=(gp / gl if gl > 0 else float("inf")), total_pnl=sum(pnl), ret_on_capital=sum(pnl) / capital * 100,
                max_dd=mdd, max_dd_pct=mdd / capital * 100, worst_loss_streak=worst_streak, days=days,
                trades_per_day=len(trades) / days, avg_hold_h=statistics.mean(t["bars"] for t in trades) * 0.25)

def fmt(m):
    if not m.get("n"):
        return "ziadne obchody"
    return (f"obchodov={m['n']:4d} | win={m['win_rate']:5.1f}% | avgW={m['avg_win']:+.2f}% avgL={m['avg_loss']:+.2f}% | "
            f"expectancy={m['expectancy']:+.3f}%/obchod | PF={m['profit_factor']:.2f} | PnL={m['total_pnl']:+.0f} USDC "
            f"({m['ret_on_capital']:+.1f}% kapitalu) | maxDD={m['max_dd']:.0f} USDC ({m['max_dd_pct']:.1f}%) | "
            f"max serie strat={m['worst_loss_streak']}")

def run(data, P, tf_sec=900, pre=None):
    pre = pre or {s: Precomp(c) for s, c in data.items()}
    allt = []
    for s, pc in pre.items():
        if len(pc.c) > 200:
            allt += simulate_symbol(s, pc, P, tf_sec)
    return apply_portfolio(allt, P["max_parallel"]), pre

def split_by_time(trades, frac, t0, t1):
    cut = t0 + (t1 - t0) * frac
    return [t for t in trades if t["entry_ts"] < cut], [t for t in trades if t["entry_ts"] >= cut]

def breakdown(trades, key, budget):
    g = defaultdict(list)
    for t in trades: g[t[key]].append(t["ret_pct"])
    lines = []
    for k, v in sorted(g.items(), key=lambda kv: -len(kv[1])):
        lines.append(f"   {k:<14s} n={len(v):4d} win={sum(1 for x in v if x > 0) / len(v) * 100:5.1f}% "
                     f"avg={statistics.mean(v):+.3f}% suma={sum(budget * x / 100 for x in v):+.0f} USDC")
    return "\n".join(lines)

def buy_and_hold(data):
    rets = []
    for s, c in data.items():
        if len(c) > 2: rets.append((c[-1][4] / c[0][4] - 1) * 100)
    return statistics.mean(rets) if rets else 0.0

# ----------------------------------------------------------------------------------------
def optimize(data, base, tf_sec):
    pre = {s: Precomp(c) for s, c in data.items()}
    t0 = min(c[0][0] for c in data.values() if c); t1 = max(c[-1][0] for c in data.values() if c)
    grid = dict(sl_pct=[1.2, 2.0, 2.55], ttp_lock=[1.0, 1.5], ttp_trail=[0.35, 0.6],
                zones=[(30.0, 40.0, 50.0), (25.0, 30.0, 35.0)], hma=[True, False], rsi_sell_exit=[True, False])
    keys = list(grid); rows = []
    combos = list(product(*[grid[k] for k in keys])); print(f"Skusam {len(combos)} kombinacii...")
    for n_i, vals in enumerate(combos):
        P = dict(base); P.update(dict(zip(keys, vals)))
        trades, _ = run(data, P, tf_sec, pre)
        tr, te = split_by_time(trades, 0.7, t0, t1)
        rows.append((P, metrics(tr, P["budget"], P["max_parallel"]), metrics(te, P["budget"], P["max_parallel"])))
        if (n_i + 1) % 20 == 0: print(f"  {n_i + 1}/{len(combos)}", flush=True)
    ok = [r for r in rows if r[1].get("n", 0) >= 30 and r[2].get("n", 0) >= 10]
    ok.sort(key=lambda r: r[1]["expectancy"], reverse=True)
    print("\nTOP 5 podla TRAIN (prvych 70 % casu) a ich vysledok na TESTE (poslednych 30 %, nevidene pri vybere):")
    for P, a, b in ok[:5]:
        diff = {k: P[k] for k in keys}
        print(f"\n parametre: {diff}\n   TRAIN: {fmt(a)}\n   TEST : {fmt(b)}")
        if a["expectancy"] <= 0:
            print("   i ani na train nema vyhodu (expectancy <= 0 po poplatkoch)")
        elif b["expectancy"] < 0.5 * a["expectancy"]:
            print("   ! test vyrazne horsi nez train -> pravdepodobne preoptimalizovane (overfitting)")
        else:
            print("   OK test drzi aspon polovicu train vysledku (stale to nie je zaruka zisku)")
    pos_test = sum(1 for r in ok if r[2]["expectancy"] > 0)
    print(f"\nZ {len(ok)} kombinacii malo kladnu expectancy na teste: {pos_test}. "
          "Ak je to mala cast, vyber parametrov je len sum.")

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fetch", action="store_true"); ap.add_argument("--days", type=int, default=365)
    ap.add_argument("--pairs", default=",".join(DEFAULT_PAIRS)); ap.add_argument("--quote", default="USDC")
    ap.add_argument("--tf", default="15m"); ap.add_argument("--data", default="data")
    ap.add_argument("--optimize", action="store_true"); ap.add_argument("--synthetic", action="store_true")
    ap.add_argument("--intrabar", choices=["worst", "best"], default="worst")
    ap.add_argument("--budget", type=float, default=PRESET["budget"]); ap.add_argument("--parallel", type=int, default=PRESET["max_parallel"])
    ap.add_argument("--fee", type=float, default=PRESET["fee_pct"]); ap.add_argument("--slip", type=float, default=PRESET["slip_pct"])
    a = ap.parse_args()
    P = dict(PRESET, budget=a.budget, max_parallel=a.parallel, fee_pct=a.fee, slip_pct=a.slip, intrabar=a.intrabar)
    tf_sec = TF_SEC.get(a.tf, 900); data = {}
    if a.synthetic:
        for i, s in enumerate(a.pairs.split(",")[:6]): data[s] = synthetic(seed=i + 1, tf_ms=tf_sec * 1000)
        print("!! UMELE DATA - vysledky nemaju ziadnu vypovednu hodnotu, sluzi to len na test kodu !!\n")
    else:
        for s in a.pairs.split(","):
            inst = f"{s}-{a.quote}"
            if a.fetch:
                print(f"Stahujem {inst}...", flush=True); c = fetch_candles(inst, a.tf, a.days, a.data)
            else:
                c = load_candles(inst, a.tf, a.data)
            if c: data[s] = c; print(f"  {inst}: {len(c)} sviecok")
        if not data:
            sys.exit("Ziadne data. Najprv spusti:  python backtest.py --fetch --days 365")
    if a.optimize:
        return optimize(data, P, tf_sec)
    trades, pre0 = run(data, P, tf_sec)
    other = dict(P, intrabar=("best" if P["intrabar"] == "worst" else "worst"))
    trades_other, _ = run(data, other, tf_sec, pre0)
    t0 = min(c[0][0] for c in data.values()); t1 = max(c[-1][0] for c in data.values())
    tr, te = split_by_time(trades, 0.7, t0, t1)
    rep = ["", "=== NASTAVENIA ===", str({k: v for k, v in P.items()}),
           "", f"=== CELE OBDOBIE (intrabar={P['intrabar']}) ===", fmt(metrics(trades, P["budget"], P["max_parallel"])),
           f"--- rovnake, ale intrabar={other['intrabar']} (hranica citlivosti na poradie pohybu v sviecke) ---",
           fmt(metrics(trades_other, P["budget"], P["max_parallel"])),
           "=== PRVYCH 70 % (train) ===", fmt(metrics(tr, P["budget"], P["max_parallel"])),
           "=== POSLEDNYCH 30 % (test) ===", fmt(metrics(te, P["budget"], P["max_parallel"])),
           "", "Podla dovodu vystupu:", breakdown(trades, "reason", P["budget"]),
           "", "Podla nakupnej zony:", breakdown(trades, "zone", P["budget"]),
           "", "Podla meny:", breakdown(trades, "sym", P["budget"]),
           "", f"Porovnanie: kupit a drzat (priemer minci) za cele obdobie = {buy_and_hold(data):+.1f}%"]
    text = "\n".join(rep); print(text)
    open("backtest_report.txt", "w", encoding="utf-8").write(text)
    with open("backtest_trades.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(trades[0].keys()) if trades else ["none"]); w.writeheader()
        for t in trades: w.writerow(t)
    print("\nUlozene: backtest_report.txt, backtest_trades.csv")

if __name__ == "__main__":
    main()
