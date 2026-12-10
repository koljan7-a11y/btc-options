"""Сборщик данных для BTC-агента.

Запускается GitHub Actions раз в 4 часа (и вручную).
Берёт с Deribit: индекс BTC и опционную цепочку. Свечи (4ч, 1ч, 1м) — с Binance Futures BTCUSDT.
Пишет в репозиторий:
  data/latest.txt        — сводка опционов (тот же текст, что кнопка «Копировать для Claude»)
  data/latest.json       — то же в машинном виде
  data/snapshots.csv     — история снимков (дописывается)
  data/candles_4h.csv    — последние 120 свечей 4ч
  data/candles_1h.csv    — последние 168 свечей 1ч
  data/candles_1m.csv    — 1-минутные свечи за последние 3 дня (для проверки стоп/тейк)
Только стандартная библиотека Python.
"""
import csv, json, math, os, time, urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

API = "https://www.deribit.com/api/v2/public/"
MON = {m: i + 1 for i, m in enumerate("JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split())}
BERLIN = ZoneInfo("Europe/Berlin")
OUT = os.path.join(os.path.dirname(__file__), "..", "data")


def get(method, **params):
    q = "&".join(f"{k}={v}" for k, v in params.items())
    req = urllib.request.Request(API + method + ("?" + q if q else ""), headers={"User-Agent": "btc-options-collector"})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                j = json.load(r)
            if "error" in j:
                raise RuntimeError(j["error"])
            return j["result"]
        except Exception:
            if attempt == 3:
                raise
            time.sleep(3 * (attempt + 1))


# ---------- форматирование (как в скринере) ----------
def num(n):
    return f"{round(abs(n)):,}".replace(",", " ")

def usd(n):
    return ("−" if n < 0 else "") + "$" + num(n)

def big(n):
    a, s = abs(n), ("−" if n < 0 else "")
    if a >= 1e9: return f"{s}${a/1e9:.2f} млрд"
    if a >= 1e6: return f"{s}${a/1e6:.1f} млн"
    if a >= 1e3: return f"{s}${a/1e3:.0f} тыс"
    return f"{s}${round(a)}"


# ---------- опционная математика ----------
def parse(name):
    p = name.split("-")
    if len(p) != 4: return None
    d = p[1]
    try:
        day, mon, yy = int(d[:-5]), MON[d[-5:-2]], int(d[-2:])
    except (ValueError, KeyError):
        return None
    exp = datetime(2000 + yy, mon, day, 8, tzinfo=timezone.utc).timestamp()
    return {"exp": exp, "expL": d, "k": int(float(p[2])), "type": p[3]}

def gamma(S, K, iv, T):
    if iv <= 0 or T <= 0: return 0.0
    v = iv * math.sqrt(T)
    d1 = (math.log(S / K) + 0.5 * iv * iv * T) / v
    return math.exp(-d1 * d1 / 2) / math.sqrt(2 * math.pi) / (S * v)

def gex_of(r, S, now):
    T = max((r["exp"] - now) / 31536000, 1 / 8760)
    g = gamma(S, r["k"], r["iv"], T) * r["oi"] * S * S * 0.01
    return g if r["type"] == "C" else -g

def gex_at(S, rows, now):
    return sum(gex_of(r, S, now) for r in rows)

def max_pain(rows):
    best, bv = None, float("inf")
    for K in {r["k"] for r in rows}:
        v = sum(r["oi"] * (max(0, K - r["k"]) if r["type"] == "C" else max(0, r["k"] - K)) for r in rows)
        if v < bv: best, bv = K, v
    return best

def gamma_flip(rows, spot, now):
    pts = [(spot * (0.7 + i * 0.005),) for i in range(121)]
    pts = [(S, gex_at(S, rows, now)) for (S,) in pts]
    best = None
    for (a, ga), (b, gb) in zip(pts, pts[1:]):
        if ga == 0 or ga * gb < 0:
            x = a if ga == 0 else a + (b - a) * (ga / (ga - gb))
            if best is None or abs(x - spot) < abs(best - spot): best = x
    return best

def compute(rows, spot, now):
    agg = {}
    for r in rows:
        s = agg.setdefault(r["k"], {"k": r["k"], "c": 0.0, "p": 0.0, "g": 0.0})
        s["c" if r["type"] == "C" else "p"] += r["oi"]
        s["g"] += gex_of(r, spot, now)
    agg = sorted(agg.values(), key=lambda s: -s["k"])
    sc = sum(r["oi"] for r in rows if r["type"] == "C")
    sp = sum(r["oi"] for r in rows if r["type"] == "P")
    up = [s for s in agg if s["k"] > spot]; dn = [s for s in agg if s["k"] < spot]
    cw = max(up, key=lambda s: s["c"]) if up else None
    pw = max(dn, key=lambda s: s["p"]) if dn else None
    return {"agg": agg, "sc": sc, "sp": sp, "cw": cw, "pw": pw, "mp": max_pain(rows),
            "fl": gamma_flip(rows, spot, now), "net": gex_at(spot, rows, now)}


def summary(rows, spot, now):
    dist = lambda k: ("+" if k >= spot else "−") + "$" + num(k - spot) + " от цены"
    u = lambda v: f"{usd(v)} ({dist(v)})" if v else "нет"
    L = compute(rows, spot, now)
    t = datetime.fromtimestamp(now, BERLIN).strftime("%d.%m.%Y, %H:%M:%S")
    out = [f"Опционы BTC, Deribit, {t} (Берлин)",
           f"Цена (индекс): {usd(spot)}",
           f"Все экспирации: OI {big((L['sc']+L['sp'])*spot)}, put/call {L['sp']/L['sc']:.2f}, net GEX {big(L['net'])} на 1% ({'плюс' if L['net']>=0 else 'минус'})",
           f"Max Pain (все): {u(L['mp'])}",
           f"Колл-стена: {u(L['cw'] and L['cw']['k'])}" + (f", {big(L['cw']['c']*spot)}" if L['cw'] else ""),
           f"Пут-стена: {u(L['pw'] and L['pw']['k'])}" + (f", {big(L['pw']['p']*spot)}" if L['pw'] else ""),
           f"Gamma flip: {u(L['fl'] and round(L['fl']))}", "", "Ближайшие экспирации:"]
    for e in sorted({r["exp"] for r in rows})[:4]:
        l = [r for r in rows if r["exp"] == e]; c = compute(l, spot, now); h = (e - now) / 3600
        when = f"{round(h)} ч" if h < 48 else f"{round(h/24)} дн"
        pc = f"{c['sp']/c['sc']:.2f}" if c["sc"] else "-"
        out.append(f"- {l[0]['expL']} (через {when}): OI {big((c['sc']+c['sp'])*spot)}, P/C {pc}, max pain {u(c['mp'])}, "
                   f"колл-стена {u(c['cw'] and c['cw']['k'])}, пут-стена {u(c['pw'] and c['pw']['k'])}")
    # страйки рядом с ценой (±5%) — реальные уровни для часовых сделок
    out += ["", "Страйки рядом с ценой (±5%, экспирации ближайших 14 дней): страйк | коллы OI | путы OI | net GEX на 1% | главная экспирация"]
    near = [r for r in rows if abs(r["k"] - spot) <= spot * 0.05 and r["exp"] - now <= 14 * 86400]
    if near:
        Ln = compute(near, spot, now)
        top_near = sorted(sorted(Ln["agg"], key=lambda s: -(s["c"] + s["p"]))[:8], key=lambda s: -s["k"])
        for s_ in top_near:
            byexp = {}
            for r in near:
                if r["k"] == s_["k"]: byexp[r["expL"]] = byexp.get(r["expL"], 0) + r["oi"]
            main_exp = max(byexp, key=byexp.get)
            out.append(f"{usd(s_['k'])} ({'+' if s_['k']>=spot else '−'}${num(s_['k']-spot)}) | {big(s_['c']*spot)} | {big(s_['p']*spot)} | {big(s_['g'])} | {main_exp}")
    else:
        out.append("нет")
    out += ["", "Крупнейшие страйки (все экспирации): страйк | коллы OI | путы OI | net GEX на 1%"]
    top = sorted(sorted(L["agg"], key=lambda s: -(s["c"] + s["p"]))[:15], key=lambda s: -s["k"])
    for s in top:
        out.append(f"{usd(s['k'])} ({'+' if s['k']>=spot else '−'}${num(s['k']-spot)}) | {big(s['c']*spot)} | {big(s['p']*spot)} | {big(s['g'])}")
    return "\n".join(out), L


# ---------- свечи (Binance Futures BTCUSDT, запасной вариант — Binance spot) ----------
BINANCE_SOURCES = [
    ("Binance Futures BTCUSDT", "https://fapi.binance.com/fapi/v1/klines"),
    ("Binance Spot BTCUSDT (запасной: фьючерсы недоступны)", "https://data-api.binance.vision/api/v3/klines"),
]
CANDLE_SOURCE = None

def _klines(url, interval, start_ms, end_ms):
    out = []
    while start_ms < end_ms:
        q = f"{url}?symbol=BTCUSDT&interval={interval}&startTime={start_ms}&endTime={end_ms}&limit=1000"
        req = urllib.request.Request(q, headers={"User-Agent": "btc-options-collector"})
        with urllib.request.urlopen(req, timeout=30) as r:
            batch = json.load(r)
        if not batch: break
        out += batch
        start_ms = batch[-1][0] + 1
        if len(batch) < 1000: break
    return out

def candles(resolution, seconds_back):
    global CANDLE_SOURCE
    interval = {"60": "1h", "1": "1m"}[resolution]
    end = int(time.time() * 1000); start = end - seconds_back * 1000
    last_err = None
    for name, url in BINANCE_SOURCES:
        try:
            raw = _klines(url, interval, start, end)
            CANDLE_SOURCE = name
            break
        except Exception as e:
            last_err = e
    else:
        raise RuntimeError(f"Binance недоступен: {last_err}")
    return [{"t_utc": datetime.fromtimestamp(k[0] / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M"),
             "t_berlin": datetime.fromtimestamp(k[0] / 1000, BERLIN).strftime("%Y-%m-%d %H:%M"),
             "o": round(float(k[1]), 1), "h": round(float(k[2]), 1), "l": round(float(k[3]), 1), "c": round(float(k[4]), 1)}
            for k in raw]

def to_4h(h1):
    """1ч свечи -> 4ч, границы 00/04/08/12/16/20 UTC (как на Binance)."""
    out = {}
    for r in h1:
        d = datetime.strptime(r["t_utc"], "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
        k = d.replace(hour=d.hour - d.hour % 4)
        b = out.get(k)
        if b is None:
            out[k] = {"t_utc": k.strftime("%Y-%m-%d %H:%M"), "t_berlin": k.astimezone(BERLIN).strftime("%Y-%m-%d %H:%M"),
                      "o": r["o"], "h": r["h"], "l": r["l"], "c": r["c"]}
        else:
            b["h"] = max(b["h"], r["h"]); b["l"] = min(b["l"], r["l"]); b["c"] = r["c"]
    return [out[k] for k in sorted(out)]

def write_csv(path, rows, fields):
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields); w.writeheader(); w.writerows(rows)

def merge_1m(path, new, keep_minutes=3 * 24 * 60):
    old = []
    if os.path.exists(path):
        with open(path) as f: old = list(csv.DictReader(f))
    by_t = {r["t_utc"]: r for r in old}
    by_t.update({r["t_utc"]: r for r in new})
    return sorted(by_t.values(), key=lambda r: r["t_utc"])[-keep_minutes:]


def main():
    os.makedirs(OUT, exist_ok=True)
    now = time.time()
    spot = float(get("get_index_price", index_name="btc_usd")["index_price"])
    book = get("get_book_summary_by_currency", currency="BTC", kind="option")
    rows = []
    for b in book:
        p = parse(b["instrument_name"])
        oi = float(b.get("open_interest") or 0)
        if p and p["exp"] > now and oi > 0:
            p.update(oi=oi, iv=float(b.get("mark_iv") or 0) / 100); rows.append(p)
    if not rows:
        raise RuntimeError("Пустая опционная цепочка")

    text, L = summary(rows, spot, now)
    with open(os.path.join(OUT, "latest.txt"), "w") as f: f.write(text + "\n")
    with open(os.path.join(OUT, "latest.json"), "w") as f:
        json.dump({"time_utc": datetime.fromtimestamp(now, timezone.utc).isoformat(), "spot": spot,
                   "maxpain": L["mp"], "callwall": L["cw"] and L["cw"]["k"], "putwall": L["pw"] and L["pw"]["k"],
                   "flip": L["fl"] and round(L["fl"]), "pcr": round(L["sp"] / L["sc"], 3), "netgex": round(L["net"])},
                  f, ensure_ascii=False, indent=1)

    snap = os.path.join(OUT, "snapshots.csv"); new = not os.path.exists(snap)
    with open(snap, "a", newline="") as f:
        w = csv.writer(f, delimiter=";")
        if new: w.writerow(["time_berlin", "spot", "maxpain_all", "callwall", "putwall", "flip", "pcr", "netgex"])
        w.writerow([datetime.fromtimestamp(now, BERLIN).strftime("%Y-%m-%d %H:%M"), round(spot), L["mp"],
                    L["cw"] and L["cw"]["k"], L["pw"] and L["pw"]["k"], L["fl"] and round(L["fl"]),
                    round(L["sp"] / L["sc"], 3), round(L["net"])])

    f = ["t_utc", "t_berlin", "o", "h", "l", "c"]
    h1 = candles("60", 120 * 4 * 3600)  # 4ч собираем из 1ч (границы 00/04/08/12/16/20 UTC)
    write_csv(os.path.join(OUT, "candles_4h.csv"), to_4h(h1), f)
    write_csv(os.path.join(OUT, "candles_1h.csv"), h1[-168:], f)
    p1 = os.path.join(OUT, "candles_1m.csv")
    write_csv(p1, merge_1m(p1, candles("1", 8 * 3600)), f)
    with open(os.path.join(OUT, "candles_source.txt"), "w") as fh:
        fh.write(f"{CANDLE_SOURCE}\n")
    print(text); print("Свечи:", CANDLE_SOURCE)


if __name__ == "__main__":
    main()
