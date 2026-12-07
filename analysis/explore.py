#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Разведка закономерностей БЕЗ заранее заданных порогов (только чтение, стандартная библиотека).

    python3 analysis/explore.py                 # по последней копии из data/snapshots
    python3 analysis/explore.py --limit-tokens 800    # быстрая проверка

Идея: каждая сделка токена — возможная точка входа, признаки считаются ТОЛЬКО по прошлому (как в реальном
времени, без заглядывания вперёд). Исход — доходность через фиксированные горизонты (10/30/60/180 с) после входа
с задержкой L слотов (1 слот = 0.4 с), уже после комиссий, накладных и проскальзывания по кривой.
Для независимости на каждый токен берётся ПЕРВАЯ сделка в каждом возрастном интервале.

Что в отчёте:
  1. Данные: токены и точки решения по классам (normal / mayhem) и по частям (Train / Validation).
  2. КАРТА по возрасту токена: на сколько уходит цена за время задержки и какая доходность по горизонтам.
  3. Чувствительность к задержке (первая волна = первые секунды).
  4. Поиск правил: признак попал в одну из 5 корзин (границы — по Train) внутри возрастной группы. Лучшие по Train
     проверяются на Validation. Число проверенных гипотез и поправка на множественные проверки печатаются.
Правило считается найденным, только если на Validation средняя доходность > 0 и нижняя граница CI95 > 0.
"""
import argparse
import importlib.util
import math
import statistics
import sys
import time
from bisect import bisect_right
from collections import Counter, defaultdict, deque
from datetime import datetime
from pathlib import Path


def _load_sw():
    spec = importlib.util.spec_from_file_location("sw_mod", Path(__file__).resolve().parent / "second_wave.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules["sw_mod"] = m
    spec.loader.exec_module(m)
    return m


sw = _load_sw()

AGE_EDGES = [0, 0.8, 1.6, 2.4, 4, 6, 10, 15, 25, 40, 60, 100, 150, 240, 400, 700, 1200]
GROUPS = [(0, 2.4, "0–2.4 с (первая волна)"), (2.4, 10, "2.4–10 с"), (10, 40, "10–40 с"),
          (40, 150, "40–150 с"), (150, 1e18, "150 с и позже")]
LATS = [1, 2, 3, 5]            # задержка в слотах (0.4 / 0.8 / 1.2 / 2.0 с)
HORIZ = [10, 30, 60, 180]      # горизонт удержания, секунд
FEATS = ["mult", "n_trades", "n_buyers", "buy_share10", "dd_peak", "peak_mult", "mom5", "since_peak_s",
         "prev_launches", "creator_sold", "size_sol", "mcap_sol"]
FEAT_RU = {"mult": "цена/старт", "n_trades": "число сделок", "n_buyers": "уникальных покупателей",
           "buy_share10": "доля покупок (посл. 10)", "dd_peak": "просадка от пика", "peak_mult": "пик/старт",
           "mom5": "изменение за 5 с", "since_peak_s": "секунд с пика", "prev_launches": "прошлых запусков создателя",
           "creator_sold": "создатель продал (доля)", "size_sol": "размер сделки (SOL)", "mcap_sol": "капитализация (SOL)"}


def age_bin(age):
    return max(0, bisect_right(AGE_EDGES, age) - 1)


def age_label(b):
    lo = AGE_EDGES[b]
    hi = AGE_EDGES[b + 1] if b + 1 < len(AGE_EDGES) else None
    return ("%g–%g с" % (lo, hi)) if hi else ("%g с+" % lo)


def group_of(age):
    for gi, (lo, hi, _) in enumerate(GROUPS):
        if lo <= age < hi:
            return gi
    return len(GROUPS) - 1


# ───────────── точки решения и признаки (только прошлое) ─────────────
def decisions_for_token(info, rows, cfg):
    """[(возрастной_интервал, i, признаки)] — первая сделка токена в каждом интервале. Признаки по rows[:i+1]."""
    p0 = info["vs0"] / info["vt0"]
    cslot, creator = info["create_slot"], info["creator"]
    peak, peak_slot = p0, cslot
    buyers = set()
    c_bought = c_sold = 0
    win = deque(maxlen=10)
    hs, hp = [], []
    seen = set()
    out = []
    five = int(5 / cfg.slot_sec)
    for i, (slot, user, is_buy, sol, tok, vs, vt, recv) in enumerate(rows):
        p = vs / vt
        if p > peak:
            peak, peak_slot = p, slot
        if is_buy:
            buyers.add(user)
        if user == creator:
            if is_buy:
                c_bought += tok
            else:
                c_sold += tok
        win.append((is_buy, sol))
        hs.append(slot)
        hp.append(p)
        age = max(0.0, (slot - cslot) * cfg.slot_sec)
        b = age_bin(age)
        if b in seen:
            continue
        seen.add(b)
        j = bisect_right(hs, slot - five) - 1
        p5 = hp[j] if j >= 0 else p0
        tot = sum(s for _, s in win)
        buy_sol = sum(s for ib, s in win if ib)
        out.append((b, i, {
            "age": age, "mult": p / p0, "n_trades": i + 1, "n_buyers": len(buyers),
            "buy_share10": (buy_sol / tot) if tot else 0.5, "dd_peak": 1 - p / peak, "peak_mult": peak / p0,
            "mom5": p / p5 - 1, "since_peak_s": (slot - peak_slot) * cfg.slot_sec,
            "prev_launches": info["prev_launches"],
            "creator_sold": (c_sold / c_bought) if c_bought else (1.0 if c_sold else 0.0),
            "size_sol": sol / 1e9, "mcap_sol": p * info["supply"] / 1e9,
        }))
    return out


def fixed_exit(rows, slots, i, lat, hold_slots, cfg, fee_bps, horizon_slot):
    """Вход после решения на сделке i с задержкой lat слотов, выход через hold_slots (тоже с задержкой).
    Возвращает (доходность, уход цены за время задержки) или None (данные кончились раньше выхода)."""
    entry_slot = slots[i] + lat
    j = bisect_right(slots, entry_slot) - 1
    vs, vt = rows[j][5], rows[j][6]
    budget = int(cfg.position_sol * 1e9)
    overhead = int(cfg.tx_overhead_sol * 1e9)
    sol_in = budget * 10000 // (10000 + fee_bps)
    tokens = sol_in * vt // (vs + sol_in)
    if tokens <= 0:
        return None
    exec_slot = entry_slot + hold_slots + lat
    if exec_slot > horizon_slot:
        return None
    m = bisect_right(slots, exec_slot) - 1
    vs2, vt2 = rows[m][5], rows[m][6]
    gross = tokens * vs2 // (vt2 + tokens)
    net = gross - gross * fee_bps // 10000
    ret = (net - overhead) / (budget + overhead) - 1
    run = (vs / vt) / (rows[i][5] / rows[i][6]) - 1
    return ret, run


# ───────────── статистика и поиск правил ─────────────
def upd(a, r):
    a[0] += 1
    a[1] += r
    a[2] += r * r


def stat(a):
    """(n, среднее, se) из аккумулятора [n, сумма, сумма квадратов]."""
    n = a[0]
    if n == 0:
        return 0, float("nan"), float("nan")
    m = a[1] / n
    if n < 2:
        return n, m, float("nan")
    var = max(0.0, (a[2] - n * m * m) / (n - 1))
    return n, m, math.sqrt(var / n)


def quantile_cuts(vals, k=5):
    s = sorted(vals)
    if not s:
        return []
    return [s[min(len(s) - 1, int(len(s) * q / k))] for q in range(1, k)]


def make_cuts(decs):
    vals = defaultdict(list)
    for d in decs:
        for f in FEATS:
            vals[(d["grp"], f)].append(d["f"][f])
    return {key: quantile_cuts(v) for key, v in vals.items()}


def accumulate(decs, cuts):
    """acc[(группа, признак, корзина, L, H)] = [n, сумма, сумма²]. ALL = базовая линия (первое решение токена в группе).
    Для признака берётся первое по времени решение токена в группе, где признак попал в корзину."""
    by_tok = defaultdict(list)
    for d in decs:
        by_tok[(d["mint"], d["grp"])].append(d)
    acc = defaultdict(lambda: [0, 0.0, 0.0])
    for (_, g), lst in by_tok.items():
        lst.sort(key=lambda d: d["i"])
        for lh, r in lst[0]["o"].items():
            upd(acc[(g, "ALL", 0) + lh], r)
        for f in FEATS:
            cp = cuts.get((g, f), [])
            done = set()
            for d in lst:
                b = bisect_right(cp, d["f"][f])
                if b in done:
                    continue
                done.add(b)
                for lh, r in d["o"].items():
                    upd(acc[(g, f, b) + lh], r)
    return acc


def scan_rules(train, val, min_n=40, top=15):
    """Возвращает (число гипотез, список лучших правил по Train с результатом на Validation)."""
    cuts = make_cuts(train)
    a_tr, a_va = accumulate(train, cuts), accumulate(val, cuts)
    rules = []
    nh = 0
    for key, a in a_tr.items():
        if key[1] == "ALL":
            continue
        n, m, se = stat(a)
        if n < min_n or not (se > 0):
            continue
        nh += 1
        rules.append((m / se, key, (n, m, se)))
    rules.sort(key=lambda x: -x[0])
    res = []
    for t, key, tr in rules[:top]:
        g, f, b, L, H = key
        res.append({"key": key, "t_train": t, "train": tr, "val": stat(a_va.get(key, [0, 0.0, 0.0])),
                    "val_base": stat(a_va.get((g, "ALL", 0, L, H), [0, 0.0, 0.0])),
                    "cuts": cuts.get((g, f), [])})
    return nh, res


# ───────────── сбор данных и отчёт ─────────────
def pct(x, d=1):
    return "   нет" if x != x else "%+.*f%%" % (d, 100 * x)


def collect(con, tokens, horizon, gaps, cfg, fee_bps, limit, side, cls_of, rep):
    decs = []
    cnt = Counter()
    for mint, rows in sw.iter_paths(con, limit):
        info = tokens.get(mint)
        if info is None or mint not in side or not rows:
            continue
        if sw.overlaps(gaps, info["recv"], rows[-1][7]):
            cnt["исключено: дыра в данных"] += 1
            continue
        slots = [r[0] for r in rows]
        hz = horizon.get(info["session"], slots[-1])
        cnt[(cls_of[mint], side[mint])] += 1
        for b, i, feats in decisions_for_token(info, rows, cfg):
            o, run = {}, {}
            for L in LATS:
                for H in HORIZ:
                    r = fixed_exit(rows, slots, i, L, int(H / cfg.slot_sec), cfg, fee_bps, hz)
                    if r:
                        o[(L, H)] = r[0]
                        run[L] = r[1]
            if o:
                decs.append({"mint": mint, "cls": cls_of[mint], "split": side[mint], "abin": b, "i": i,
                             "grp": group_of(feats["age"]), "f": feats, "o": o, "run": run})
    return decs, cnt


def report_maps(rep, decs, cls):
    rep.p("")
    rep.p("=" * 78)
    rep.p("КАРТА ПО ВОЗРАСТУ ТОКЕНА — класс %s (вход через L=2 слота = 0.8 с)" % cls)
    rep.p("=" * 78)
    rep.p("  Колонки: токенов Train/Val | уход цены за задержку (медиана, L=2) | средняя доходность по горизонтам 10/30/60/180 с:")
    rep.p("  слева Train, справа Validation. Доходность — после комиссий 2×1.25%, накладных и проскальзывания.")
    byb = defaultdict(lambda: {"train": [], "val": []})
    for d in decs:
        if d["cls"] == cls:
            byb[d["abin"]][d["split"]].append(d)
    for b in sorted(byb):
        tr, va = byb[b]["train"], byb[b]["val"]
        run = [d["run"][2] for d in tr + va if 2 in d["run"]]
        cells = []
        for part in (tr, va):
            row = []
            for H in HORIZ:
                a = [0, 0.0, 0.0]
                for d in part:
                    if (2, H) in d["o"]:
                        upd(a, d["o"][(2, H)])
                row.append(pct(stat(a)[1], 0) if a[0] else "  —")
            cells.append(" ".join("%6s" % x for x in row))
        rep.p("  %-10s %5d/%-5d  уход %7s | %s | %s" % (age_label(b), len(tr), len(va),
                                                         pct(statistics.median(run), 1) if run else "  —", cells[0], cells[1]))


def report_latency(rep, decs, cls):
    rep.p("")
    rep.p("ЧУВСТВИТЕЛЬНОСТЬ К ЗАДЕРЖКЕ — класс %s (горизонт 30 с; доходность в среднем по токенам, Train | Validation)" % cls)
    rep.p("  %-26s %s" % ("группа возраста", "  ".join("L=%d (%.1f с)" % (L, L * 0.4) for L in LATS)))
    for gi, (_, _, name) in enumerate(GROUPS):
        line = []
        for part in ("train", "val"):
            sel = {}
            for d in sorted((d for d in decs if d["cls"] == cls and d["grp"] == gi and d["split"] == part),
                            key=lambda d: d["i"]):
                sel.setdefault(d["mint"], d)
            row = []
            for L in LATS:
                a = [0, 0.0, 0.0]
                for d in sel.values():
                    if (L, 30) in d["o"]:
                        upd(a, d["o"][(L, 30)])
                row.append(pct(stat(a)[1], 1) if a[0] else "—")
            line.append(" ".join("%8s" % x for x in row))
        rep.p("  %-26s %s | %s" % (name, line[0], line[1]))


def report_rules(rep, decs, cls, min_n, top):
    rep.p("")
    rep.p("=" * 78)
    rep.p("ПОИСК ПРАВИЛ — класс %s" % cls)
    rep.p("=" * 78)
    tr = [d for d in decs if d["cls"] == cls and d["split"] == "train"]
    va = [d for d in decs if d["cls"] == cls and d["split"] == "val"]
    nh, res = scan_rules(tr, va, min_n=min_n, top=top)
    z = statistics.NormalDist().inv_cdf(1 - 0.05 / max(1, nh)) if nh else float("nan")
    rep.p("  Проверено гипотез на Train: %d. Границы корзин — квинтили по Train. Одно наблюдение = один токен." % nh)
    rep.p("  Поправка на множественные проверки (Бонферрони, α=5%%): нужен t ≥ %.2f. Случайно «найдётся» ~%.0f правил с t ≥ 3." % (z, nh * 0.00135))
    rep.p("  Правило принимаем, только если на Validation: среднее > 0 и нижняя граница CI95 > 0, n ≥ %d." % min_n)
    passed = 0
    for r in res:
        g, f, b, L, H = r["key"]
        cp = r["cuts"]
        lo = ("-∞" if b == 0 else "%.4g" % cp[b - 1]) if cp else "?"
        hi = ("+∞" if b >= len(cp) else "%.4g" % cp[b]) if cp else "?"
        n1, m1, s1 = r["train"]
        n2, m2, s2 = r["val"]
        nb, mb, _ = r["val_base"]
        ok = n2 >= min_n and s2 == s2 and m2 - 1.96 * s2 > 0
        passed += ok
        rep.p("  [%s] %s | %s ∈ [%s; %s) | L=%d (%.1f с), H=%d с" % ("ДА" if ok else "нет", GROUPS[g][2], FEAT_RU[f], lo, hi,
                                                                   L, L * 0.4, H))
        rep.p("        Train: n=%d, среднее %s, t=%.1f | Validation: n=%d, среднее %s ±%s | базовая линия группы %s"
              % (n1, pct(m1), r["t_train"], n2, pct(m2), ("%.1f%%" % (196 * s2)) if s2 == s2 else "—", pct(mb)))
    rep.p("  ИТОГО принято правил из лучших %d по Train: %d" % (len(res), passed))
    return nh, passed


def main(argv=None):
    root = Path(__file__).resolve().parent.parent
    snaps = sorted((root / "data" / "snapshots").glob("collector_*.db"))
    ap = argparse.ArgumentParser(description="Разведка закономерностей без заданных порогов")
    ap.add_argument("--db", default=str(snaps[-1]) if snaps else "")
    ap.add_argument("--limit-tokens", type=int, default=0)
    ap.add_argument("--min-n", type=int, default=40)
    ap.add_argument("--top", type=int, default=15)
    args = ap.parse_args(argv)
    if not args.db or not Path(args.db).exists():
        print("Нет копии базы. Сначала: python3 analysis/second_wave.py --snapshot")
        return 1
    p = Path(args.db).resolve()
    if p.name == "collector.db" and p.parent.name == "data":
        print("Работаем только по КОПИИ (data/snapshots/…).")
        return 1
    t0 = time.time()
    cfg = sw.CFG
    con = sw.connect_ro(args.db)
    rep = sw.Report()
    rep.p("Разведка закономерностей | база: %s | %s" % (args.db, datetime.now().strftime("%Y-%m-%d %H:%M")))
    rep.p("Параметры исполнения: позиция %.3f SOL, накладные %.4f SOL/tx, комиссия кривой 1.25%%, слот %.1f с"
          % (cfg.position_sol, cfg.tx_overhead_sol, cfg.slot_sec))

    class Quiet:
        def p(self, *a):
            pass
    gaps, total_h = sw.section_coverage(con, Quiet(), cfg)
    tokens, horizon, bad, _ = sw.load_tokens(con, args.limit_tokens)
    from collections import Counter as C
    main_quote = C(t["quote"] for t in tokens.values()).most_common(1)[0][0] if tokens else None
    cls_of = {}
    for m, t in tokens.items():
        if t["quote"] == main_quote and t.get("mayhem") in (0, 1):
            cls_of[m] = "mayhem" if t["mayhem"] == 1 else "normal"
    side = {}
    for cls in ("normal", "mayhem"):
        sub = {m: tokens[m] for m, c in cls_of.items() if c == cls}
        s, _ = sw.split_tokens(sub, cfg)
        side.update(s)
    fee_bps = 125
    rep.p("Данные: %.2f ч сбора, токенов с известным классом %d (котировка SOL). ВАЖНО: фильтра «не меньше N сделок» нет —"
          " он заглядывал бы в будущее." % (total_h, len(cls_of)))
    decs, cnt = collect(con, tokens, horizon, gaps, cfg, fee_bps, args.limit_tokens, side, cls_of, rep)
    for cls in ("normal", "mayhem"):
        rep.p("  %-7s токенов Train %d, Validation %d; точек решения %d" % (
            cls, cnt[(cls, "train")], cnt[(cls, "val")], sum(1 for d in decs if d["cls"] == cls)))
    rep.p("  исключено из-за дыр в данных: %d токенов" % cnt["исключено: дыра в данных"])
    for cls in ("normal", "mayhem"):
        report_maps(rep, decs, cls)
        report_latency(rep, decs, cls)
        report_rules(rep, decs, cls, args.min_n, args.top)
    rep.p("")
    rep.p("КАК ЧИТАТЬ: если ни одно правило не принято — на этих данных устойчивого перевеса нет. Принятые правила —")
    rep.p("только кандидаты: их проверяют на СВЕЖИХ данных (финальный экзамен) и лишь потом на демо.")
    rep.p("Не учтено: конкуренция ботов за те же сделки, неудачные транзакции, влияние нашего входа на цену.")
    out = root / "analysis" / "out" / ("explore_%s.txt" % datetime.now().strftime("%Y%m%d_%H%M"))
    rep.save(out)
    rep.p("Готово за %.0f с. Отчёт: %s" % (time.time() - t0, out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
