#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Диагностика Д5 + выгрузка образцов событий (только чтение, только стандартная библиотека).

    python3 analysis/diag_d5.py                      # по последней копии из data/snapshots
    python3 analysis/diag_d5.py --db путь/к/копии.db

Что делает:
  А. Для сделок на кривой Pump.fun: сопоставляет комиссию события (fee_bps) с тем, как изменился резерв SOL.
     Отвечает на вопрос: откуда расхождение по SOL (~30%) — нулевые комиссии, или sol_amount считается иначе.
  Б. Выгружает по 2 образца СЫРЫХ payload для каждого типа события (дискриминатор + длина) в
     analysis/out/payload_samples_<время>.txt — по ним я восстановлю формат событий PumpSwap без IDL.
Файлы только создаются в analysis/out; база не меняется. Запускать по КОПИИ остановленной базы.
"""
import argparse
import sqlite3
import struct
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path


def connect_ro(db_path):
    con = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)
    con.execute("PRAGMA query_only=ON")
    return con


def u64(p, o):
    return struct.unpack_from("<Q", p, o)[0] if len(p) >= o + 8 else None


def part_a(con, max_tokens, out):
    out("=" * 78)
    out("А. КОМИССИЯ СОБЫТИЯ × ИЗМЕНЕНИЕ РЕЗЕРВА SOL (кривая Pump.fun)")
    out("=" * 78)
    mints = [r[0] for r in con.execute(
        "SELECT mint FROM tokens WHERE event_id % 4 = 0 ORDER BY event_id LIMIT ?", (max_tokens,))]
    lens = Counter()
    # (сторона, класс комиссии) -> счётчики гипотез
    stat = defaultdict(Counter)
    for mint in mints:
        rows = con.execute(
            "SELECT t.is_buy, t.sol_amount, t.virtual_sol, e.payload FROM trades t JOIN events_raw e ON e.id=t.event_id "
            "WHERE t.mint=? ORDER BY t.slot, t.event_id", (mint,)).fetchall()
        for a, b in zip(rows, rows[1:]):
            is_buy, sol, vs, pl = b
            lens[len(pl)] += 1
            fee_bps, cfee_bps = u64(pl, 8 + 153), u64(pl, 8 + 201)
            fee, cfee = u64(pl, 8 + 161), u64(pl, 8 + 209)
            if None in (fee_bps, cfee_bps, fee, cfee) or not sol:
                stat[("?", "короткий payload")]["n"] += 1
                continue
            d = abs(vs - a[2])
            side = "покупка" if is_buy else "продажа"
            cls = "комиссия 0" if fee_bps + cfee_bps == 0 else "комиссия >0"
            s = stat[(side, cls)]
            s["n"] += 1
            tol = max(1, int(sol * 1e-6))
            if abs(d - sol) <= tol:
                s["Δ = sol_amount"] += 1
            elif abs(d - (sol + fee + cfee)) <= tol:
                s["Δ = sol_amount + fee + creator_fee"] += 1
            elif abs(d - (sol - fee - cfee)) <= tol:
                s["Δ = sol_amount - fee - creator_fee"] += 1
            elif abs(d - (sol + fee)) <= tol:
                s["Δ = sol_amount + fee"] += 1
            elif abs(d - (sol - fee)) <= tol:
                s["Δ = sol_amount - fee"] += 1
            else:
                s["другое"] += 1
    out("  Токенов в выборке: %d. Длины payload сделок: %s" % (len(mints), dict(lens.most_common(5))))
    for (side, cls), s in sorted(stat.items()):
        n = s["n"]
        parts = ", ".join("%s %.1f%%" % (k, 100 * v / n) for k, v in s.most_common() if k != "n")
        out("  %-8s | %-16s | n=%-8s | %s" % (side, cls, format(n, ","), parts))
    out("  Чтение: если у «комиссия >0» почти всё в одном классе, а у «комиссия 0» в другом — расхождение ~30%")
    out("  объясняется нулевыми комиссиями, и бэктест (он идёт по резервам, не по sol_amount) не страдает.")


def part_b(con, out_path, out):
    out("")
    out("=" * 78)
    out("Б. ОБРАЗЦЫ СЫРЫХ СОБЫТИЙ (по типам: программа + дискриминатор + длина)")
    out("=" * 78)
    cnt = Counter()
    samples = defaultdict(list)
    for eid, prog, sig, slot, pl in con.execute("SELECT id, program, signature, slot, payload FROM events_raw"):
        key = (prog, bytes(pl[:8]).hex().upper(), len(pl))
        cnt[key] += 1
        if len(samples[key]) < 2:
            samples[key].append((sig, slot, bytes(pl)))
    lines = []
    for key, n in cnt.most_common(60):
        prog, disc, ln = key
        out("  %-5s %s len=%-5d событий: %s" % (prog, disc, ln, format(n, ",")))
        for sig, slot, pl in samples[key]:
            lines.append("### %s disc=%s len=%d count=%d slot=%d sig=%s" % (prog, disc, ln, n, slot, sig))
            lines.append("HEX " + pl.hex())
            if len(pl) <= 600:
                words = ["%d:%d" % (o, struct.unpack_from("<Q", pl, o)[0]) for o in range(8, len(pl) - 7, 8)]
                lines.append("U64@offset(от начала payload) " + " ".join(words))
            lines.append("")
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    Path(out_path).write_text("\n".join(lines) + "\n", encoding="utf-8")
    out("  Образцы записаны: %s" % out_path)


def main():
    root = Path(__file__).resolve().parent.parent
    snaps = sorted((root / "data" / "snapshots").glob("collector_*.db"))
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(snaps[-1]) if snaps else "")
    ap.add_argument("--max-tokens", type=int, default=4000)
    args = ap.parse_args()
    if not args.db or not Path(args.db).exists():
        print("Нет копии базы. Сначала: python3 analysis/second_wave.py --snapshot")
        return 1
    p = Path(args.db).resolve()
    if p.name == "collector.db" and p.parent.name == "data":
        print("Работаем только по КОПИИ (data/snapshots/…). Сначала: python3 analysis/second_wave.py --snapshot")
        return 1
    con = connect_ro(args.db)
    lines = []

    def out(s=""):
        print(s)
        lines.append(s)

    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    part_a(con, args.max_tokens, out)
    part_b(con, root / "analysis" / "out" / ("payload_samples_%s.txt" % stamp), out)
    rp = root / "analysis" / "out" / ("diag_d5_%s.txt" % stamp)
    rp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\nОтчёт: %s" % rp)
    return 0


if __name__ == "__main__":
    sys.exit(main())
