#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Диагностика Д6 (только чтение, стандартная библиотека). Запуск по КОПИИ базы:

    python3 analysis/diag_d6.py                      # последняя копия из data/snapshots

А. Сделки кривой с комиссией 0: чем они отличаются (отношение ΔSOL резерва к sol_amount, текст ix_name).
Б. PumpSwap: проверка схемы полей BuyEvent/SellEvent по ЦЕПОЧКАМ резервов внутри пула
   (резервы в событии «до» или «после» сделки; какое поле суммы реально двигает резерв),
   плюс сколько всего пулов и какая доля событий приходится на самые крупные.
В. PumpSwap CreatePoolEvent: где в payload лежит mint и пул, сколько пулов относятся к НАШИМ токенам
   и какая доля потока PumpSwap приходится на такие пулы (сколько кредитов мы тратим впустую).
Г. Неизвестные события Pump.fun: в каких смещениях payload лежит mint наших токенов.
Отчёт: analysis/out/diag_d6_<время>.txt. База не меняется.
"""
import argparse
import re
import sqlite3
import struct
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

AMM_BUY = bytes.fromhex("67F4521F2CF57777")
AMM_SELL = bytes.fromhex("3E2F370AA503DC2A")
AMM_CREATE = bytes.fromhex("B1310CD2A076A774")
B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def connect_ro(db_path):
    con = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)
    con.execute("PRAGMA query_only=ON")
    return con


def b58dec32(s):
    n = 0
    for ch in s:
        n = n * 58 + B58.index(ch)
    b = n.to_bytes(32, "big") if n < 1 << 256 else b""
    return b


def u64(p, o):
    return struct.unpack_from("<Q", p, o)[0]


def decode_amm_trade(p):
    """BuyEvent/SellEvent PumpSwap. Смещения от начала payload (с 8-байтным дискриминатором).
    Возвращает dict или None."""
    if len(p) < 360:
        return None
    d = bytes(p[:8])
    if d not in (AMM_BUY, AMM_SELL):
        return None
    return {"buy": d == AMM_BUY, "ts": struct.unpack_from("<q", p, 8)[0], "base": u64(p, 16),
            "pb": u64(p, 48), "pq": u64(p, 56), "q64": u64(p, 64), "lp_fee": u64(p, 80), "pr_fee": u64(p, 96),
            "q104": u64(p, 104), "q112": u64(p, 112), "pool": bytes(p[120:152]), "user": bytes(p[152:184]),
            "cfee": u64(p, 352)}


def chain_stats(rows):
    """rows: [(slot, eid, d)] одного пула в порядке (slot, eid). Подсчёт гипотез по соседним парам."""
    st = Counter()
    for (_, _, a), (_, _, b) in zip(rows, rows[1:]):
        st["pairs"] += 1
        # резервы в событии = ДО сделки: pb_b = pb_a -/+ base_a ; ПОСЛЕ сделки: pb_b = pb_a -/+ base_b
        sa = -1 if a["buy"] else 1
        sb = -1 if b["buy"] else 1
        if b["pb"] == a["pb"] + sa * a["base"]:
            st["base: резервы ДО сделки"] += 1
        if b["pb"] == a["pb"] + sb * b["base"]:
            st["base: резервы ПОСЛЕ сделки"] += 1
        dq = b["pq"] - a["pq"]
        sq = 1 if a["buy"] else -1
        for name in ("q64", "q104", "q112"):
            if dq == sq * a[name]:
                st["quote ДО: Δ = %s" % name] += 1
        sq2 = 1 if b["buy"] else -1
        for name in ("q64", "q104", "q112"):
            if dq == sq2 * b[name]:
                st["quote ПОСЛЕ: Δ = %s" % name] += 1
        if b["pool"] != a["pool"]:
            st["другой пул (ошибка группировки)"] += 1
    return st


def part_a(con, max_tokens, out):
    out("=" * 78)
    out("А. СДЕЛКИ КРИВОЙ С КОМИССИЕЙ 0")
    out("=" * 78)
    mints = [r[0] for r in con.execute(
        "SELECT mint FROM tokens WHERE event_id % 4 = 0 ORDER BY event_id LIMIT ?", (max_tokens,))]
    ratio = defaultdict(Counter)
    names = defaultdict(Counter)
    ex = []
    for mint in mints:
        rows = con.execute(
            "SELECT t.is_buy, t.sol_amount, t.virtual_sol, t.virtual_token, t.token_amount, e.payload "
            "FROM trades t JOIN events_raw e ON e.id=t.event_id WHERE t.mint=? ORDER BY t.slot, t.event_id", (mint,)
        ).fetchall()
        for a, b in zip(rows, rows[1:]):
            is_buy, sol, vs, vt, tok, pl = b
            if len(pl) < 8 + 217:
                continue
            fee_bps, cfee_bps = u64(pl, 8 + 153), u64(pl, 8 + 201)
            cls = "комиссия 0" if fee_bps + cfee_bps == 0 else "комиссия >0"
            m = re.findall(rb"[a-z_]{3,30}", bytes(pl[8 + 217:]))
            nm = m[-1].decode() if m else "-"
            names[cls][nm] += 1
            if sol:
                r = abs(vs - a[2]) / sol
                ratio[cls][round(r, 2) if r < 5 else ">5"] += 1
            if cls == "комиссия 0" and len(ex) < 8 and sol:
                ex.append((is_buy, sol, vs - a[2], tok, abs(vt - a[3]), len(pl), nm))
    for cls in ("комиссия >0", "комиссия 0"):
        out("  %s: ix_name %s" % (cls, dict(names[cls].most_common(6))))
        out("  %s: отношение |ΔSOL резерва| / sol_amount (топ значений): %s" % (cls, dict(ratio[cls].most_common(6))))
    out("  примеры сделок с комиссией 0 (is_buy, sol_amount, ΔSOL, token_amount, Δтокенов, длина, ix_name):")
    for e in ex:
        out("    %s" % (e,))


def part_b(con, out):
    out("")
    out("=" * 78)
    out("Б. PUMPSWAP: СХЕМА ПОЛЕЙ ПО ЦЕПОЧКАМ РЕЗЕРВОВ")
    out("=" * 78)
    t0 = time.time()
    cnt = Counter()
    q = ("SELECT payload FROM events_raw WHERE program='amm' AND (substr(payload,1,8)=? OR substr(payload,1,8)=?)")
    n = 0
    for (pl,) in con.execute(q, (AMM_BUY, AMM_SELL)):
        d = decode_amm_trade(pl)
        if d:
            cnt[d["pool"]] += 1
            n += 1
    tot = sum(cnt.values())
    top = [p for p, _ in cnt.most_common(25)]
    out("  Событий Buy/Sell PumpSwap: %s, разных пулов: %s (%.0f с)" % (format(tot, ","), format(len(cnt), ","),
                                                                          time.time() - t0))
    for k in (1, 10, 100, 1000):
        out("  доля событий в %d самых активных пулах: %.1f%%" % (k, 100 * sum(c for _, c in cnt.most_common(k)) / max(1, tot)))
    one = sum(1 for c in cnt.values() if c <= 3)
    out("  пулов с <= 3 событиями: %s (%.1f%% пулов)" % (format(one, ","), 100 * one / max(1, len(cnt))))
    topset = set(top)
    per = defaultdict(list)
    for eid, slot, pl in con.execute(
            "SELECT id, slot, payload FROM events_raw WHERE program='amm' AND (substr(payload,1,8)=? OR substr(payload,1,8)=?)",
            (AMM_BUY, AMM_SELL)):
        d = decode_amm_trade(pl)
        if d and d["pool"] in topset and len(per[d["pool"]]) < 60000:
            per[d["pool"]].append((slot, eid, d))
    agg = Counter()
    for p, rows in per.items():
        rows.sort(key=lambda r: (r[0], r[1]))
        agg.update(chain_stats(rows))
    pairs = max(1, agg["pairs"])
    out("  Пар соседних сделок в топ-25 пулах: %s" % format(agg["pairs"], ","))
    for k, v in agg.most_common():
        if k != "pairs":
            out("    %-40s %6.1f%%" % (k, 100 * v / pairs))
    out("  Чтение: где процент ≈ 99% — это и есть верная схема (ДО/ПОСЛЕ и какое поле суммы SOL двигает резерв).")


def part_c(con, out):
    out("")
    out("=" * 78)
    out("В. PUMPSWAP CreatePoolEvent: КАКИЕ ПУЛЫ — НАШИ")
    out("=" * 78)
    ours = {}
    for (m,) in con.execute("SELECT mint FROM tokens"):
        b = b58dec32(m)
        if b:
            ours[b] = m
    created = [bytes(r[0]) for r in con.execute(
        "SELECT payload FROM events_raw WHERE program='amm' AND substr(payload,1,8)=?", (AMM_CREATE,))]
    mint_off = Counter()
    pool_off = Counter()
    ours_pools = set()
    # пулы из Buy/Sell для сопоставления смещения пула
    seen_pools = set()
    for (pl,) in con.execute(
            "SELECT payload FROM events_raw WHERE program='amm' AND (substr(payload,1,8)=? OR substr(payload,1,8)=?) "
            "AND id % 20 = 0", (AMM_BUY, AMM_SELL)):
        d = decode_amm_trade(pl)
        if d:
            seen_pools.add(d["pool"])
    for p in created:
        for o in range(8, len(p) - 31):
            ch = p[o:o + 32]
            if ch in ours:
                mint_off[o] += 1
            if ch in seen_pools:
                pool_off[o] += 1
    out("  CreatePool событий: %d; смещения mint нашего токена: %s; смещения пула (виден в Buy/Sell): %s"
        % (len(created), dict(mint_off.most_common(3)), dict(pool_off.most_common(3))))
    if mint_off and pool_off:
        mo, po = mint_off.most_common(1)[0][0], pool_off.most_common(1)[0][0]
        for p in created:
            if p[mo:mo + 32] in ours:
                ours_pools.add(p[po:po + 32])
        n_our = 0
        n_all = 0
        for (pl,) in con.execute(
                "SELECT payload FROM events_raw WHERE program='amm' AND (substr(payload,1,8)=? OR substr(payload,1,8)=?)",
                (AMM_BUY, AMM_SELL)):
            n_all += 1
            if bytes(pl[120:152]) in ours_pools:
                n_our += 1
        out("  Пулов НАШИХ токенов (создан пул после выпуска в окне сбора): %d" % len(ours_pools))
        out("  Событий Buy/Sell в этих пулах: %s из %s (%.2f%% потока PumpSwap)"
            % (format(n_our, ","), format(n_all, ","), 100 * n_our / max(1, n_all)))
        out("  => остальное в потоке PumpSwap для нас не нужно, но по кредитам Helius оплачивается.")


def part_d(con, out):
    out("")
    out("=" * 78)
    out("Г. НЕИЗВЕСТНЫЕ СОБЫТИЯ PUMP.FUN: ГДЕ ЛЕЖИТ MINT НАШЕГО ТОКЕНА")
    out("=" * 78)
    ours = {}
    for (m,) in con.execute("SELECT mint FROM tokens"):
        b = b58dec32(m)
        if b:
            ours[b] = m
    for disc in ("E3BED7CEB0B4A584", "742B4DBD117A482B", "9BA768DCD56CF303", "A943276D6686B6E8", "5F72619CD42E9808"):
        hit = Counter()
        n = tot = 0
        for (pl,) in con.execute(
                "SELECT payload FROM events_raw WHERE program='pump' AND substr(payload,1,8)=? LIMIT 3000",
                (bytes.fromhex(disc),)):
            tot += 1
            p = bytes(pl)
            found = False
            for o in range(8, len(p) - 31):
                if p[o:o + 32] in ours:
                    hit[o] += 1
                    found = True
            n += found
        out("  %s: проверено %d, с mint нашего токена %d, смещения: %s" % (disc, tot, n, dict(hit.most_common(3))))


def main():
    root = Path(__file__).resolve().parent.parent
    snaps = sorted((root / "data" / "snapshots").glob("collector_*.db"))
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(snaps[-1]) if snaps else "")
    ap.add_argument("--max-tokens", type=int, default=2000)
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

    part_a(con, args.max_tokens, out)
    part_b(con, out)
    part_c(con, out)
    part_d(con, out)
    rp = root / "analysis" / "out" / ("diag_d6_%s.txt" % datetime.now().strftime("%Y%m%d_%H%M"))
    rp.parent.mkdir(parents=True, exist_ok=True)
    rp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\nОтчёт: %s" % rp)
    return 0


if __name__ == "__main__":
    sys.exit(main())
