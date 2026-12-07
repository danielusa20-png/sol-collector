#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Профиль «взлетевших» токенов (только чтение, стандартная библиотека). Запуск по КОПИИ базы:

    python3 analysis/winners.py                    # по последней копии из data/snapshots
    python3 analysis/winners.py --limit-tokens 800 # быстрая проверка

Идея: победитель — токен, чья цена ПОСЛЕ нашего (запоздалого на 0.8 с) входа достигает ×2 / ×5 за 60 или 300 с.
Для каждого возрастного интервала смотрим только то, что было известно на момент решения (без заглядывания вперёд),
и сравниваем победителей с остальными ТОГО ЖЕ возраста — так нет ошибки «смотрим только на выживших».
Отчёт:
  А. Потолок: какая доля токенов вообще даёт ×1.5 / ×2 / ×3 / ×5 / ×10 после входа (и какая нужна, чтобы выйти в плюс).
  Б. Портрет: медианы признаков у победителей и у остальных (Train+Validation вместе, только описание).
  В. Проверка: AUC каждого признака (0.5 = нет связи) на Train, потом на Validation. Поправка Бонферрони.
Правило считается найденным, если на Train |z| выше порога Бонферрони, на Validation знак тот же и |z| ≥ 1.96,
а доля побед в лучшем квинтиле на Validation выше безубыточной.
"""
import argparse
import importlib.util
import statistics
import sys
import time
from bisect import bisect_right
from collections import Counter
from datetime import datetime
from math import sqrt
from pathlib import Path


def _load_ex():
    spec = importlib.util.spec_from_file_location("ex_mod", Path(__file__).resolve().parent / "explore.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules["ex_mod"] = m
    spec.loader.exec_module(m)
    return m


ex = _load_ex()
sw = ex.sw

LAT = 2                                   # задержка входа, слотов (0.8 с)
TARGETS = [(60, 2.0), (300, 2.0), (300, 5.0)]   # (окно после входа, с; во сколько раз вырастет цена)
CEIL_THR = [1.5, 2.0, 3.0, 5.0, 10.0]
BREAKEVEN = 0.23                          # TP +100% / SL -25%, издержки ~4%: p*1.0 - (1-p)*0.25 >= 0.04


def peak_ratio(rows, slots, i, lat, window_slots, horizon_slot):
    """Максимум цены в окне после входа / цена входа. None — окно не уместилось в данные (цензура)."""
    entry_slot = slots[i] + lat
    end = entry_slot + window_slots
    if end > horizon_slot:
        return None
    j = bisect_right(slots, entry_slot) - 1
    p_in = rows[j][5] / rows[j][6]
    k = bisect_right(slots, end)
    best = p_in
    for m in range(j + 1, k):
        p = rows[m][5] / rows[m][6]
        if p > best:
            best = p
    return best / p_in


def auc_z(pos, neg):
    """AUC (Манн–Уитни, ничьи усреднены) и z-статистика против 0.5."""
    n1, n0 = len(pos), len(neg)
    if n1 < 5 or n0 < 5:
        return float("nan"), 0.0
    allv = sorted([(v, 1) for v in pos] + [(v, 0) for v in neg])
    rsum, i = 0.0, 0
    while i < len(allv):
        j = i
        while j + 1 < len(allv) and allv[j + 1][0] == allv[i][0]:
            j += 1
        avg = (i + j) / 2 + 1
        rsum += avg * sum(1 for t in range(i, j + 1) if allv[t][1] == 1)
        i = j + 1
    a = (rsum - n1 * (n1 + 1) / 2) / (n1 * n0)
    se = sqrt((n1 + n0 + 1) / (12 * n1 * n0))
    return a, (a - 0.5) / se


def collect(con, tokens, horizon, gaps, cfg, limit, side, cls_of):
    """Одно наблюдение = токен × возрастная группа (первая сделка группы). Возвращает список словарей."""
    obs = []
    cnt = Counter()
    for mint, rows in sw.iter_paths(con, limit):
        info = tokens.get(mint)
        if info is None or mint not in side or not rows:
            continue
        if sw.overlaps(gaps, info["recv"], rows[-1][7]):
            cnt["дыра"] += 1
            continue
        slots = [r[0] for r in rows]
        hz = horizon.get(info["session"], slots[-1])
        cnt[(cls_of[mint], side[mint])] += 1
        seen = set()
        for b, i, feats in ex.decisions_for_token(info, rows, cfg):
            g = ex.group_of(feats["age"])
            if g in seen:
                continue
            seen.add(g)
            pk300 = peak_ratio(rows, slots, i, LAT, int(300 / cfg.slot_sec), hz)
            pk60 = peak_ratio(rows, slots, i, LAT, int(60 / cfg.slot_sec), hz)
            if pk300 is None and pk60 is None:
                continue
            obs.append({"mint": mint, "cls": cls_of[mint], "split": side[mint], "grp": g, "f": feats,
                        "pk300": pk300, "pk60": pk60})
    return obs, cnt


def pct(x, d=1):
    return "  нет" if x != x else "%.*f%%" % (d, 100 * x)


def report_ceiling(rep, obs, cls):
    rep.p("")
    rep.p("=" * 78)
    rep.p("А. ПОТОЛОК — класс %s: доля токенов, чья цена за 300 с после входа (через 0.8 с) достигает ×k" % cls)
    rep.p("=" * 78)
    rep.p("  %-24s %6s | %s" % ("возраст на входе", "токен", " ".join("%7s" % ("×%g" % t) for t in CEIL_THR)))
    for gi, (_, _, name) in enumerate(ex.GROUPS):
        sel = [o["pk300"] for o in obs if o["cls"] == cls and o["grp"] == gi and o["pk300"] is not None]
        if not sel:
            continue
        rep.p("  %-24s %6d | %s" % (name, len(sel), " ".join("%7s" % pct(sum(1 for v in sel if v >= t) / len(sel))
                                                              for t in CEIL_THR)))
    rep.p("  Чтобы выйти в плюс со схемой «TP +100%% / SL -25%%», нужно угадывать победителей в ≥ %.0f%% случаев," % (100 * BREAKEVEN))
    rep.p("  то есть отбирать токены, у которых шанс ×2 выше этой доли (сравни со столбцом ×2).")


def report_profile(rep, obs, cls):
    rep.p("")
    rep.p("=" * 78)
    rep.p("Б. ПОРТРЕТ — класс %s: медианы признаков на момент решения, победитель (×2 за 300 с) vs остальные" % cls)
    rep.p("=" * 78)
    rep.p("  (Train+Validation вместе, это только описание, не доказательство)")
    for gi, (_, _, name) in enumerate(ex.GROUPS[:4]):
        w = [o for o in obs if o["cls"] == cls and o["grp"] == gi and o["pk300"] is not None and o["pk300"] >= 2]
        l = [o for o in obs if o["cls"] == cls and o["grp"] == gi and o["pk300"] is not None and o["pk300"] < 2]
        if len(w) < 5:
            rep.p("  %s: победителей %d — мало для портрета" % (name, len(w)))
            continue
        rep.p("  %s: победителей %d, остальных %d (доля %s)" % (name, len(w), len(l), pct(len(w) / (len(w) + len(l)))))
        for f in ex.FEATS:
            mw = statistics.median(o["f"][f] for o in w)
            ml = statistics.median(o["f"][f] for o in l)
            rep.p("      %-28s победители %10.4g | остальные %10.4g" % (ex.FEAT_RU[f], mw, ml))


def report_tests(rep, obs, cls):
    rep.p("")
    rep.p("=" * 78)
    rep.p("В. ПРОВЕРКА — класс %s: AUC признака (0.5 = связи нет). Train → Validation" % cls)
    rep.p("=" * 78)
    rows = []
    for gi in range(len(ex.GROUPS)):
        for tg in TARGETS:
            key = "pk60" if tg[0] == 60 else "pk300"
            thr = tg[1]
            tr = [o for o in obs if o["cls"] == cls and o["grp"] == gi and o["split"] == "train" and o[key] is not None]
            va = [o for o in obs if o["cls"] == cls and o["grp"] == gi and o["split"] == "val" and o[key] is not None]
            for f in ex.FEATS:
                p_tr = [o["f"][f] for o in tr if o[key] >= thr]
                n_tr = [o["f"][f] for o in tr if o[key] < thr]
                a, z = auc_z(p_tr, n_tr)
                if a != a:
                    continue
                p_va = [o["f"][f] for o in va if o[key] >= thr]
                n_va = [o["f"][f] for o in va if o[key] < thr]
                a2, z2 = auc_z(p_va, n_va)
                rows.append({"g": gi, "tg": tg, "f": f, "a": a, "z": z, "a2": a2, "z2": z2, "tr": tr, "va": va,
                             "key": key, "thr": thr, "npos": (len(p_tr), len(p_va))})
    nh = len(rows)
    zb = statistics.NormalDist().inv_cdf(1 - 0.025 / max(1, nh)) if nh else float("nan")
    rep.p("  Проверено гипотез: %d. Порог Бонферрони (двусторонний, α=5%%): |z| ≥ %.2f. Случайно ожидается ~%.0f с |z| ≥ 3." % (
        nh, zb, nh * 0.0027))
    rows.sort(key=lambda r: -abs(r["z"]))
    accepted = 0
    for r in rows[:12]:
        sign = 1 if r["a"] > 0.5 else -1
        vals = sorted(o["f"][r["f"]] for o in r["tr"])
        cut = vals[int(len(vals) * (0.8 if sign > 0 else 0.2))] if vals else 0
        sel = [o for o in r["va"] if (o["f"][r["f"]] >= cut if sign > 0 else o["f"][r["f"]] <= cut)]
        wr = (sum(1 for o in sel if o[r["key"]] >= r["thr"]) / len(sel)) if sel else float("nan")
        base = (sum(1 for o in r["va"] if o[r["key"]] >= r["thr"]) / len(r["va"])) if r["va"] else float("nan")
        same = r["a2"] == r["a2"] and (r["a2"] - 0.5) * (r["a"] - 0.5) > 0
        ok = abs(r["z"]) >= zb and same and abs(r["z2"]) >= 1.96 and wr == wr and wr > BREAKEVEN and len(sel) >= 30
        accepted += ok
        rep.p("  [%s] %s | цель ×%g за %d с | %s (%s квинтиль)" % (
            "ДА" if ok else "нет", ex.GROUPS[r["g"]][2], r["thr"], r["tg"][0], ex.FEAT_RU[r["f"]],
            "верхний" if sign > 0 else "нижний"))
        rep.p("        Train: AUC %.3f (z %+.1f, побед %d) | Validation: AUC %s (z %+.1f, побед %d) | доля побед в квинтиле на Val: %s (n=%d), общая %s, нужно >%s"
              % (r["a"], r["z"], r["npos"][0], ("%.3f" % r["a2"]) if r["a2"] == r["a2"] else "—", r["z2"], r["npos"][1],
                 pct(wr), len(sel), pct(base), pct(BREAKEVEN, 0)))
    rep.p("  ИТОГО принято из 12 лучших по Train: %d" % accepted)
    return nh, accepted


def main(argv=None):
    root = Path(__file__).resolve().parent.parent
    snaps = sorted((root / "data" / "snapshots").glob("collector_*.db"))
    ap = argparse.ArgumentParser(description="Профиль взлетевших токенов")
    ap.add_argument("--db", default=str(snaps[-1]) if snaps else "")
    ap.add_argument("--limit-tokens", type=int, default=0)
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
    rep.p("Профиль взлетевших токенов | база: %s | %s" % (args.db, datetime.now().strftime("%Y-%m-%d %H:%M")))

    class Quiet:
        def p(self, *a):
            pass
    gaps, total_h = sw.section_coverage(con, Quiet(), cfg)
    tokens, horizon, bad, _ = sw.load_tokens(con, args.limit_tokens)
    main_quote = Counter(t["quote"] for t in tokens.values()).most_common(1)[0][0] if tokens else None
    cls_of = {}
    for m, t in tokens.items():
        if t["quote"] == main_quote and t.get("mayhem") in (0, 1):
            cls_of[m] = "mayhem" if t["mayhem"] == 1 else "normal"
    side = {}
    for cls in ("normal", "mayhem"):
        sub = {m: tokens[m] for m, c in cls_of.items() if c == cls}
        s, _ = sw.split_tokens(sub, cfg)
        side.update(s)
    obs, cnt = collect(con, tokens, horizon, gaps, cfg, args.limit_tokens, side, cls_of)
    rep.p("Данные: %.2f ч, токенов с известным классом %d. Вход с задержкой %d слота (%.1f с), окно 60/300 с." % (
        total_h, len(cls_of), LAT, LAT * cfg.slot_sec))
    for cls in ("normal", "mayhem"):
        rep.p("  %-7s токенов Train %d, Validation %d; наблюдений %d" % (
            cls, cnt[(cls, "train")], cnt[(cls, "val")], sum(1 for o in obs if o["cls"] == cls)))
    for cls in ("normal", "mayhem"):
        report_ceiling(rep, obs, cls)
        report_profile(rep, obs, cls)
        report_tests(rep, obs, cls)
    rep.p("")
    rep.p("КАК ЧИТАТЬ: AUC 0.5 — признак не отличает победителей; 0.55–0.60 — слабая связь; >0.65 — заметная.")
    rep.p("Принятое правило — только кандидат для проверки на свежих данных. Конкуренцию ботов не учитываем.")
    out = root / "analysis" / "out" / ("winners_%s.txt" % datetime.now().strftime("%Y%m%d_%H%M"))
    rep.save(out)
    rep.p("Готово за %.0f с. Отчёт: %s" % (time.time() - t0, out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
