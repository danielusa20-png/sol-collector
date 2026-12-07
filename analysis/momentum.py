#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Экономическая проверка «импульса» (только чтение, стандартная библиотека). Запуск по КОПИИ базы:

    python3 analysis/momentum.py                  # по последней копии из data/snapshots
    python3 analysis/momentum.py --limit-tokens 800

Ничего не выбираем «на глаз». Перебирается СЕТКА правил входа и выхода, всё считается как в реальном времени:
  вход  — токен впервые одновременно: цена ≥ M × стартовой, ≥ B разных покупателей, возраст ≤ A секунд;
  выход — TP / SL / таймаут по резервам кривой, с задержкой, комиссиями и проскальзыванием (как в бэктесте).
Лучшие по Train проверяются на Validation. Главное — не одна «победившая» комбинация, а вся ПОВЕРХНОСТЬ:
если эффект настоящий, комбинации, прибыльные на Train, должны быть прибыльны и на Validation (корреляция > 0).
Контроль: вход без фильтра (первая сделка после возраста 10 с / 40 с) с теми же выходами.
"""
import argparse
import importlib.util
import math
import statistics
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path


def _load_ex():
    spec = importlib.util.spec_from_file_location("ex_mod", Path(__file__).resolve().parent / "explore.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules["ex_mod"] = m
    spec.loader.exec_module(m)
    return m


ex = _load_ex()
sw = ex.sw

MULTS = [1.5, 2.0, 3.0, 4.0]
BUYERS = [5, 10, 20]
AGES = [30, 60, 150]
TPS = [0.3, 0.5, 1.0]
SLS = [0.15, 0.25, 0.35]
TIMEOUTS = [120, 300]
EXITS = [{"tp": tp, "sl": sl, "timeout_s": to} for tp in TPS for sl in SLS for to in TIMEOUTS]
CONTROL_AGES = [10, 40]
FEE_BPS = 125


def exit_key(e):
    return "TP+%d%% SL-%d%% %dс" % (round(100 * e["tp"]), round(100 * e["sl"]), e["timeout_s"])


def entry_points(rows, info, cfg):
    """{ключ входа: индекс сделки} — первый момент, когда правило выполнено (только по прошлому)."""
    p0 = info["vs0"] / info["vt0"]
    cslot = info["create_slot"]
    buyers = set()
    pend = {(m, b, a) for m in MULTS for b in BUYERS for a in AGES}
    pend_c = set(CONTROL_AGES)
    out = {}
    for i, (slot, user, is_buy, sol, tok, vs, vt, recv) in enumerate(rows):
        if is_buy:
            buyers.add(user)
        age = (slot - cslot) * cfg.slot_sec
        if pend_c:
            for a in [a for a in pend_c if age >= a]:
                out[("ctl", a)] = i
                pend_c.discard(a)
        if pend:
            mult = vs / vt / p0
            nb = len(buyers)
            for key in [k for k in pend if age <= k[2] and mult >= k[0] and nb >= k[1]]:
                out[key] = i
                pend.discard(key)
            pend = {k for k in pend if age <= k[2]}
        if not pend and not pend_c:
            break
    return out


def upd(a, r):
    a[0] += 1
    a[1] += r
    a[2] += r * r


def stat(a):
    n = a[0]
    if n == 0:
        return 0, float("nan"), float("nan")
    m = a[1] / n
    if n < 2:
        return n, m, float("nan")
    return n, m, math.sqrt(max(0.0, (a[2] - n * m * m) / (n - 1)) / n)


def collect(con, tokens, horizon, gaps, cfg, limit, side, cls_of):
    acc = defaultdict(lambda: [0, 0.0, 0.0])      # (cls, split, entry, exit_idx) -> [n, sum, sum²]
    fired = Counter()
    cnt = Counter()
    for mint, rows in sw.iter_paths(con, limit):
        info = tokens.get(mint)
        if info is None or mint not in side or not rows:
            continue
        if sw.overlaps(gaps, info["recv"], rows[-1][7]):
            cnt["дыра"] += 1
            continue
        cls, sp = cls_of[mint], side[mint]
        cnt[(cls, sp)] += 1
        hz = horizon.get(info["session"], rows[-1][0])
        for key, i in entry_points(rows, info, cfg).items():
            fired[(cls, sp, key)] += 1
            for xi, e in enumerate(EXITS):
                r = sw.run_trade(rows, i, info, cfg, FEE_BPS, e, hz)
                if r and "ret" in r:
                    upd(acc[(cls, sp, key, xi)], r["ret"])
    return acc, fired, cnt


def pct(x, d=1):
    return "  нет" if x != x else "%+.*f%%" % (d, 100 * x)


def corr(xs, ys):
    if len(xs) < 5:
        return float("nan")
    mx, my = statistics.mean(xs), statistics.mean(ys)
    sx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    sy = math.sqrt(sum((y - my) ** 2 for y in ys))
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / (sx * sy) if sx > 0 and sy > 0 else float("nan")


def report_class(rep, acc, fired, cls, min_n, top):
    rep.p("")
    rep.p("=" * 78)
    rep.p("КЛАСС %s" % cls)
    rep.p("=" * 78)
    rep.p("  Контроль (вход без фильтра, те же выходы), средняя доходность на Validation:")
    for a in CONTROL_AGES:
        vals = [stat(acc.get((cls, "val", ("ctl", a), xi), [0, 0.0, 0.0])) for xi in range(len(EXITS))]
        ms = [v[1] for v in vals if v[1] == v[1]]
        n = max((v[0] for v in vals), default=0)
        rep.p("    вход после %2d с (n≈%d): лучший из выходов %s, худший %s" % (
            a, n, pct(max(ms), 0) if ms else "нет", pct(min(ms), 0) if ms else "нет"))
    ctl = {}
    for xi in range(len(EXITS)):
        vals = [stat(acc.get((cls, "val", ("ctl", a), xi), [0, 0.0, 0.0]))[1] for a in CONTROL_AGES]
        vals = [v for v in vals if v == v]
        ctl[xi] = statistics.mean(vals) if vals else float("nan")
    combos = []
    for m in MULTS:
        for b in BUYERS:
            for a in AGES:
                for xi in range(len(EXITS)):
                    key = (m, b, a)
                    tr = stat(acc.get((cls, "train", key, xi), [0, 0.0, 0.0]))
                    va = stat(acc.get((cls, "val", key, xi), [0, 0.0, 0.0]))
                    combos.append((key, xi, tr, va))
    ok = [c for c in combos if c[2][0] >= min_n and c[3][0] >= min_n]
    rep.p("  Комбинаций вход×выход: %d, из них с n ≥ %d и на Train, и на Validation: %d (гипотез для поправки)." % (
        len(combos), min_n, len(ok)))
    if not ok:
        rep.p("  Слишком мало сигналов ни в одной комбинации.")
        return 0
    pos_tr = sum(1 for c in ok if c[2][1] > 0)
    pos_va = sum(1 for c in ok if c[3][1] > 0)
    cr = corr([c[2][1] for c in ok], [c[3][1] for c in ok])
    rep.p("  ПОВЕРХНОСТЬ: прибыльных на Train %d из %d, на Validation %d из %d; корреляция Train↔Validation = %.2f." % (
        pos_tr, len(ok), pos_va, len(ok), cr))
    rep.p("  (корреляция около 0 = то, что хорошо на Train, на Validation не повторяется; заметно > 0 = эффект устойчив)")
    ok.sort(key=lambda c: -c[2][1])
    z = statistics.NormalDist().inv_cdf(1 - 0.05 / len(ok))
    rep.p("  Лучшие %d по Train (вход: цена ≥M×старт, покупателей ≥B, возраст ≤A):" % top)
    passed = 0
    for key, xi, tr, va in ok[:top]:
        n2, m2, s2 = va
        good = n2 >= min_n and s2 == s2 and m2 - z * s2 > 0
        passed += good
        rep.p("   [%s] M=%g B=%d A=%d с | %s | Train n=%d %s | Val n=%d %s ±%s | контроль %s" % (
            "ДА" if good else "нет", key[0], key[1], key[2], exit_key(EXITS[xi]), tr[0], pct(tr[1]), n2, pct(m2),
            ("%.1f%%" % (100 * z * s2)) if s2 == s2 else "—", pct(ctl[xi], 0)))
    rep.p("  ИТОГО принято (Validation: нижняя граница CI с поправкой Бонферрони > 0): %d" % passed)
    return passed


def main(argv=None):
    root = Path(__file__).resolve().parent.parent
    snaps = sorted((root / "data" / "snapshots").glob("collector_*.db"))
    ap = argparse.ArgumentParser(description="Экономическая проверка импульса")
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
    rep.p("Экономическая проверка импульса | база: %s | %s" % (args.db, datetime.now().strftime("%Y-%m-%d %H:%M")))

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
    acc, fired, cnt = collect(con, tokens, horizon, gaps, cfg, args.limit_tokens, side, cls_of)
    rep.p("Данные: %.2f ч. Позиция %.2f SOL, комиссия 1.25%% × 2, накладные %.4f SOL/tx, задержка %d слота. Сетка: входов %d, выходов %d."
          % (total_h, cfg.position_sol, cfg.tx_overhead_sol, cfg.latency_slots, len(MULTS) * len(BUYERS) * len(AGES), len(EXITS)))
    for cls in ("normal", "mayhem"):
        rep.p("  %-7s токенов Train %d, Validation %d" % (cls, cnt[(cls, "train")], cnt[(cls, "val")]))
    for cls in ("normal", "mayhem"):
        report_class(rep, acc, fired, cls, args.min_n, args.top)
    rep.p("")
    rep.p("КАК ЧИТАТЬ: принято ≥1 правило И корреляция Train↔Validation заметно положительна — есть кандидат для свежих данных.")
    rep.p("Иначе импульс реален статистически, но не окупает издержки. mayhem — с осторожностью: резервы искажены сделками агента.")
    rep.p("Не учтено: конкуренция ботов, неудачные транзакции, влияние нашего входа на цену.")
    out = root / "analysis" / "out" / ("momentum_%s.txt" % datetime.now().strftime("%Y%m%d_%H%M"))
    rep.save(out)
    rep.p("Готово за %.0f с. Отчёт: %s" % (time.time() - t0, out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
