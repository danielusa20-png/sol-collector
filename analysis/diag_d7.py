#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Диагностика Д7 (только чтение, стандартная библиотека). Запуск по КОПИИ базы:

    python3 analysis/diag_d7.py

Вопрос: почему резерв SOL в ~40% сделок «допущенных» токенов не двигается на sol_amount (x*y=k «строго» ~59%),
хотя токены сходятся в 99.8%. Скрипт делит токены на «чистые» (расхождений <5%), «плохие» (>95%) и «смешанные»
и показывает, чем они отличаются: флаги создания (mayhem/cashback), котировка, длина payload создания,
комиссия 0, отношение ΔSOL/sol_amount. Для смешанных — «лента» o/x первых 70 сделок (o = совпало, x = нет).
Отчёт: analysis/out/diag_d7_<время>.txt
"""
import argparse
import sqlite3
import struct
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from statistics import median


def connect_ro(db_path):
    con = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)
    con.execute("PRAGMA query_only=ON")
    return con


def create_flags(p):
    """(is_mayhem, is_cashback, quote_hex8, token_program_hex8, длина payload) или None."""
    try:
        o = 8
        for _ in range(3):
            (n,) = struct.unpack_from("<I", p, o)
            if n > 2048:
                return None
            o += 4 + n
        o += 32 * 4 + 40
        if len(p) < o + 66:
            return (None, None, "нет", bytes(p[o:o + 4]).hex() if len(p) >= o + 4 else "нет", len(p))
        return (p[o + 32], p[o + 33], bytes(p[o + 34:o + 38]).hex(), bytes(p[o:o + 4]).hex(), len(p))
    except struct.error:
        return None


def trade_rows(con, mint):
    return con.execute(
        "SELECT t.is_buy, t.sol_amount, t.virtual_sol, t.virtual_token, e.payload "
        "FROM trades t JOIN events_raw e ON e.id=t.event_id WHERE t.mint=? ORDER BY t.slot, t.event_id", (mint,)
    ).fetchall()


def classify(rows):
    """Возвращает (лента 'o'/'x', доля несовпадений, медиана ΔSOL/sol_amount среди несовпадений, доля комиссии 0 среди несовпадений)."""
    tape = []
    ratios = []
    fee0_in_bad = bad = 0
    for a, b in zip(rows, rows[1:]):
        sol = b[1]
        d = abs(b[2] - a[2])
        ok = bool(sol) and abs(d - sol) <= 0.02 * sol
        tape.append("o" if ok else "x")
        if not ok:
            bad += 1
            if sol:
                ratios.append(d / sol)
            pl = b[4]
            if len(pl) >= 8 + 209 and struct.unpack_from("<Q", pl, 8 + 153)[0] + struct.unpack_from("<Q", pl, 8 + 201)[0] == 0:
                fee0_in_bad += 1
    n = len(tape)
    return "".join(tape), (bad / n if n else 0.0), (median(ratios) if ratios else 0.0), (fee0_in_bad / bad if bad else 0.0)


def main():
    root = Path(__file__).resolve().parent.parent
    snaps = sorted((root / "data" / "snapshots").glob("collector_*.db"))
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(snaps[-1]) if snaps else "")
    ap.add_argument("--max-tokens", type=int, default=2500)
    args = ap.parse_args()
    if not args.db or not Path(args.db).exists():
        print("Нет копии базы. Сначала: python3 analysis/second_wave.py --snapshot")
        return 1
    p = Path(args.db).resolve()
    if p.name == "collector.db" and p.parent.name == "data":
        print("Работаем только по КОПИИ (data/snapshots/…).")
        return 1
    con = connect_ro(args.db)
    lines = []

    def out(s=""):
        print(s, flush=True)
        lines.append(s)

    out("=" * 78)
    out("Д7. ПОЧЕМУ РЕЗЕРВ SOL НЕ ДВИГАЕТСЯ НА sol_amount")
    out("=" * 78)
    groups = defaultdict(Counter)       # ключ флагов -> {чистый/плохой/смешанный}
    stats = defaultdict(list)
    mixed_examples = []
    pair_share = defaultdict(Counter)   # ключ флагов -> пары o/x
    n_tok = 0
    for mint, payload in con.execute(
            "SELECT k.mint, e.payload FROM tokens k JOIN events_raw e ON e.id=k.event_id WHERE k.event_id % 3 = 0 "
            "ORDER BY k.event_id"):
        if n_tok >= args.max_tokens:
            break
        rows = trade_rows(con, mint)
        if len(rows) < 30:
            continue
        fl = create_flags(payload)
        if fl is None:
            continue
        n_tok += 1
        tape, share, med_ratio, fee0 = classify(rows)
        kind = "чистый" if share < 0.05 else ("плохой" if share > 0.95 else "смешанный")
        key = "mayhem=%s cashback=%s quote=%s prog=%s" % fl[:4]
        groups[key][kind] += 1
        pair_share[key]["o"] += tape.count("o")
        pair_share[key]["x"] += tape.count("x")
        stats[(key, kind)].append((med_ratio, fee0, fl[4]))
        if kind == "смешанный" and len(mixed_examples) < 6:
            mixed_examples.append((mint[:8], key, len(rows), tape[:70]))
    out("  Токенов разобрано: %d (каждый 3-й по порядку создания, >= 30 сделок)" % n_tok)
    out("")
    for key, c in sorted(groups.items(), key=lambda kv: -sum(kv[1].values())):
        ps = pair_share[key]
        out("  %-58s токенов %-5d чистых %-5d плохих %-5d смешанных %-5d | пар x: %.0f%%"
            % (key, sum(c.values()), c["чистый"], c["плохой"], c["смешанный"], 100 * ps["x"] / max(1, ps["o"] + ps["x"])))
        for kind in ("плохой", "смешанный"):
            v = stats.get((key, kind))
            if v:
                out("      %-10s медиана ΔSOL/sol_amount среди несовпадений: %.1f, доля комиссии 0 среди несовпадений: %.0f%%, "
                    "типичная длина create: %s" % (kind, median(x[0] for x in v), 100 * median(x[1] for x in v),
                                                   Counter(x[2] for x in v).most_common(2)))
    out("")
    out("  Ленты смешанных токенов (o = ΔSOL совпало с sol_amount, x = нет; первые 70 сделок):")
    for m, key, n, tape in mixed_examples:
        out("    %s %s n=%d" % (m, key, n))
        out("      " + tape)
    rp = root / "analysis" / "out" / ("diag_d7_%s.txt" % datetime.now().strftime("%Y%m%d_%H%M"))
    rp.parent.mkdir(parents=True, exist_ok=True)
    rp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\nОтчёт: %s" % rp)
    return 0


if __name__ == "__main__":
    sys.exit(main())
