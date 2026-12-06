#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Автотесты для second_wave.py. Запуск:  python3 analysis/test_second_wave.py

Запускать после ЛЮБОГО изменения second_wave.py: если тесты не проходят, версию нельзя использовать
для выводов о стратегии. Тесты строят цены вручную, поэтому не зависят от настоящих данных.
"""
import importlib.util
import sys
from pathlib import Path

spec = importlib.util.spec_from_file_location("sw", Path(__file__).resolve().parent / "second_wave.py")
sw = importlib.util.module_from_spec(spec)
sys.modules["sw"] = sw
spec.loader.exec_module(sw)

BIG = 10 ** 18          # огромные резервы => проскальзывание ≈ 0
P0 = 1e-3


# ───────────── Исполнение: комиссии, накладные, проскальзывание, задержка ─────────────
def row(slot, mult, vs=BIG):
    return (slot, "u", 1, 1, 1, vs, int(vs / (P0 * mult)), 0)


def run(path_mults, fee, ex, latency=0, overhead=0.0, horizon=10 ** 9, step=10):
    cfg = sw.Cfg()
    cfg.latency_slots, cfg.tx_overhead_sol, cfg.amm_extra_fee_bps, cfg.position_sol = latency, overhead, 0, 0.08
    rows = [row(i * step, m) for i, m in enumerate(path_mults)]
    return sw.run_trade(rows, 0, {"mig_slot": None}, cfg, fee, ex, horizon)


def test_execution():
    ex = {"tp": 0.30, "sl": 0.20, "timeout_s": 40}
    r = run([1.0, 1.1, 1.25, 1.4, 1.4, 1.4], 0, ex)
    assert r["reason"] == "tp" and abs(r["ret"] - 0.40) < 0.01, r          # TP срабатывает на первой цене >= +30%
    r = run([1.0, 0.95, 0.85, 0.7, 0.7], 0, ex)
    assert r["reason"] == "sl" and r["ret"] < -0.19, r                      # SL
    r = run([1.0, 1.01, 0.99, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0], 0, ex)
    assert r["reason"] == "timeout" and abs(r["ret"]) < 0.001, r            # флэт => таймаут, ≈ 0
    r = run([1.0] * 9, 125, ex)
    assert -0.0255 < r["ret"] < -0.0245, r                                  # комиссия 1.25% туда-обратно ≈ -2.5%
    r = run([1.0] * 9, 0, ex, overhead=0.0006)
    assert -0.0155 < r["ret"] < -0.0145, r                                  # накладные 2 tx по 0.0006 при 0.08 SOL ≈ -1.5%
    r = run([1.0, 1.0, 1.0], 0, ex, horizon=15)
    assert r["reason"] == "censored", r                                     # данные кончились раньше выхода


def test_slippage_on_thin_pool():
    cfg = sw.Cfg()
    cfg.latency_slots, cfg.tx_overhead_sol, cfg.position_sol = 0, 0.0, 0.08
    ex = {"tp": 0.30, "sl": 0.20, "timeout_s": 40}
    prev = 0
    for pool in (30, 1, 0.2):  # чем тоньше пул, тем больше потери
        rows = [row(i * 10, 1.0, vs=int(pool * 1e9)) for i in range(9)]
        r = sw.run_trade(rows, 0, {"mig_slot": None}, cfg, 0, ex, 10 ** 9)
        assert r["ret"] < prev, (pool, r)
        prev = r["ret"]
    # пул 30 SOL, позиция 0.08 SOL: вход ≈ +0.27%
    rows = [row(i * 10, 1.0, vs=int(30e9)) for i in range(9)]
    r = sw.run_trade(rows, 0, {"mig_slot": None}, cfg, 0, ex, 10 ** 9)
    assert 0.0024 < r["slip_in"] < 0.0030, r


def test_latency_changes_entry_price():
    cfg = sw.Cfg()
    cfg.latency_slots, cfg.tx_overhead_sol, cfg.amm_extra_fee_bps, cfg.position_sol = 2, 0.0, 0, 0.08
    rows = [(0, "u", 1, 1, 1, BIG, int(BIG / P0), 0), (1, "u", 1, 1, 1, BIG, int(BIG / (1.2 * P0)), 0),
            (2, "u", 1, 1, 1, BIG, int(BIG / (1.2 * P0)), 0)] + [row(10 + i, 1.2) for i in range(60)]
    r = sw.run_trade(rows, 0, {"mig_slot": None}, cfg, 0, {"tp": 0.30, "sl": 0.20, "timeout_s": 8}, 10 ** 9)
    assert abs(r["ret"]) < 0.001, r   # вход уже по цене +20%, дальше флэт => ≈ 0, а не +20%


# ───────────── Детектор «второй волны» ─────────────
INFO = {"vs0": BIG, "vt0": int(BIG / P0), "create_slot": 0, "creator": "CREATOR", "supply": 10 ** 15,
        "prev_launches": 0, "prev_grad": 0}


def mk(points, cfg):
    return [(int(sec / cfg.slot_sec), user, 1 if buy else 0, 10 ** 8, 10 ** 8, BIG, int(BIG / (P0 * m)), 0)
            for sec, m, user, buy in points]


def wave_path(cfg, pump_to=3.0, dip_to=1.8, dip_at=60, rebound_at=None, rebound_mult=1.15):
    pts = [(0.4, 1.0, "CREATOR", True)]
    for i in range(1, 11):
        pts.append((i * 1.0, 1 + (pump_to - 1) * i / 10, "early%d" % (i % 3), True))
    pts.append((12.0, pump_to * 0.9, "early1", False))
    pts.append((dip_at, dip_to, "w_sell", False))
    t = rebound_at if rebound_at is not None else dip_at + 20
    for i in range(8):
        pts.append((t + i, dip_to * (1 + (rebound_mult - 1) * (i + 1) / 8), "new%d" % i, True))
    return mk(pts, cfg)


def test_detector():
    cfg = sw.Cfg()
    s = sw.find_signal(INFO, wave_path(cfg), cfg)
    assert s and s["new_buyers"] >= 3 and s["retained"] >= 0.3, s                     # здоровая вторая волна
    assert sw.find_signal(INFO, wave_path(cfg, dip_to=0.15), cfg) is None             # «дохлая кошка» (-95%)
    assert sw.find_signal(INFO, wave_path(cfg, dip_at=15.0, rebound_at=16.0), cfg) is None   # слишком быстро
    assert sw.find_signal(INFO, wave_path(cfg, dip_at=100, rebound_at=900), cfg) is None      # слишком долго
    assert sw.find_signal(INFO, wave_path(cfg, pump_to=1.5, dip_to=1.2), cfg) is None         # слабая первая волна


def test_filters():
    cfg = sw.Cfg()
    base = wave_path(cfg)
    only_early = [(r[0], ("early%d" % (i % 3) if i > 12 else r[1]), r[2], r[3], r[4], r[5], r[6], r[7])
                  for i, r in enumerate(base)]
    s = sw.find_signal(INFO, only_early, cfg)
    assert s and s["early_share"] > 0.9 and not sw.passes_filters(s, cfg), s          # покупают одни ранние кошельки
    s = sw.find_signal(INFO, base, cfg)
    assert sw.passes_filters(s, cfg), s                                               # органический разворот проходит
    rows = list(base)
    rows.append((int(50 / cfg.slot_sec), "CREATOR", 0, 10 ** 8, 2 * 10 ** 8, BIG, int(BIG / (P0 * 2.2)), 0))
    rows.sort(key=lambda r: r[0])
    s = sw.find_signal(INFO, rows, cfg)
    assert s and s["creator_sold"] > 0.5 and not sw.passes_filters(s, cfg), s         # создатель сливает свою долю


# ───────────── Разбор payload ─────────────
def test_payload_parsing():
    import struct
    D = bytes([27, 114, 169, 77, 222, 235, 99, 118])
    def st(t):
        b = t.encode()
        return struct.pack("<I", len(b)) + b
    p = D + st("Name") + st("SYM") + st("uri") + bytes(128) + struct.pack("<qQQQQ", 1, 111, 222, 333, 10 ** 15) \
        + bytes(32) + b"\x00\x01" + bytes([6] * 32) + struct.pack("<Q", 0)
    c = sw.parse_create(p)
    assert c and c["vt0"] == 111 and c["vs0"] == 222 and c["supply"] == 10 ** 15 and c["quote"] == "06" * 32, c
    assert sw.parse_create(p[:20]) is None                                             # обрезанный payload не роняет скрипт
    t = bytearray(8 + 300)
    struct.pack_into("<Q", t, 8 + 153, 95)
    struct.pack_into("<Q", t, 8 + 201, 30)
    assert sw.parse_trade_fee_bps(bytes(t)) == (95, 30)


# ───────────── v2: подтверждение K, признаки, деление Train/Validation, порядок, снимок ─────────────
def test_confirm_k():
    cfg = sw.Cfg()
    s0 = sw.find_signal(INFO, wave_path(cfg), cfg)
    cfg.confirm_k = 7
    s5 = sw.find_signal(INFO, wave_path(cfg), cfg)
    assert s0 and s5 and s5["new_buyers"] >= 7 and s5["i"] > s0["i"], (s0, s5)    # сигнал приходит позже, после подтверждения
    cfg.confirm_k = 20
    assert sw.find_signal(INFO, wave_path(cfg), cfg) is None                       # подтверждения не набралось


def test_features_finite():
    cfg = sw.Cfg()
    s = sw.find_signal(INFO, wave_path(cfg), cfg)
    assert 0.0 <= s["buy_share"] <= 1.0 and s["creator_bought"] == 1, s            # вместо inf — доля покупок в [0,1]
    rows = list(wave_path(cfg))
    r0 = rows[0]
    rows[0] = (r0[0], r0[1], 0, r0[3], r0[4], r0[5], r0[6], r0[7])                 # создатель только ПРОДАЁТ
    s = sw.find_signal(INFO, rows, cfg)
    assert s and s["creator_bought"] == 0 and s["creator_sold"] == 1.0 and not sw.passes_filters(s, cfg), s


def test_split_and_calibrate():
    cfg = sw.Cfg()
    cfg.split_embargo_s = 10
    toks = {"m%d" % i: {"recv": i * 10 ** 9 * 5} for i in range(20)}   # раз в 5 с
    side, cut = sw.split_tokens(toks, cfg)
    assert side["m0"] == "train" and side["m19"] == "val" and "m10" not in side and "m9" not in side, side   # ±10 с вокруг границы выброшено
    assert all(side[m] == "train" for m in side if int(m[1:]) < 8) and all(side[m] == "val" for m in side if int(m[1:]) > 11)
    assert sw.calibrate_k([1, 2, 10]) == 3 and sw.calibrate_k([5, 7, 9]) == 7 and sw.calibrate_k([]) == 3


def test_ordering_slot_then_event_id():
    import sqlite3
    con = sqlite3.connect(":memory:")
    con.executescript("CREATE TABLE tokens(mint TEXT, event_id INTEGER);"
                      "CREATE TABLE trades(event_id INTEGER, mint TEXT, slot INTEGER, user TEXT, is_buy INTEGER, sol_amount INTEGER,"
                      " token_amount INTEGER, virtual_sol INTEGER, virtual_token INTEGER, recv_ts_ns INTEGER);")
    con.execute("INSERT INTO tokens VALUES('M',1)")
    con.execute("INSERT INTO trades VALUES(1,'M',6,'u',1,1,1,1,1,0)")    # раньше записан, но слот позже
    con.execute("INSERT INTO trades VALUES(2,'M',5,'u',1,1,1,1,1,0)")
    con.execute("INSERT INTO trades VALUES(3,'M',5,'u',0,1,1,1,1,0)")
    (_, rows), = list(sw.iter_paths(con, 0))
    assert [r[0] for r in rows] == [5, 5, 6] and [r[2] for r in rows][:2] == [1, 0], rows


def test_curve_model_by_side():
    from collections import Counter
    acc = Counter()
    a = (0, "u", 1, 0, 0, 1000, 1000, 0)
    b = (1, "u", 1, 100, 91, 1100, 909, 0)        # покупка: ΔSOL=100, Δтокенов=91
    c = (2, "u", 0, 50, 43, 1050, 952, 0)         # продажа: ΔSOL=50, Δтокенов=43
    sw.check_curve_model([a, b, c], acc)
    assert acc["buy_pairs"] == 1 and acc["sell_pairs"] == 1 and acc["buy_tok_ok"] == 1 and acc["sell_sol_ok"] == 1, acc


def test_collector_guard():
    import sqlite3
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE sessions(id INTEGER PRIMARY KEY, end_ts_ns INTEGER, last_heartbeat_ns INTEGER)")
    now = 10 ** 18
    con.execute("INSERT INTO sessions VALUES(1, NULL, ?)", (now - 10 ** 9 * 20,))
    assert sw.collector_running(con, now) is True                                   # пульс 20 с назад, конца нет
    con.execute("UPDATE sessions SET end_ts_ns=?", (now,))
    assert sw.collector_running(con, now) is False                                  # корректно остановлен
    con.execute("UPDATE sessions SET end_ts_ns=NULL, last_heartbeat_ns=?", (now - 10 ** 9 * 600,))
    assert sw.collector_running(con, now) is False                                  # убит давно: пульса нет


def test_mayhem_flag_and_class_filter():
    import struct
    D = bytes([27, 114, 169, 77, 222, 235, 99, 118])
    def st(s):
        b = s.encode()
        return struct.pack("<I", len(b)) + b
    def mk_create(m):
        return D + st("N") + st("S") + st("u") + bytes(128) + struct.pack("<qQQQQ", 1, 111, 222, 333, 10 ** 15) \
            + bytes(32) + bytes([m, 0]) + bytes(32)
    assert sw.parse_create(mk_create(1))["mayhem"] == 1 and sw.parse_create(mk_create(0))["mayhem"] == 0


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print("OK  ", t.__name__)
    print("\nВСЕ %d ТЕСТОВ ПРОШЛИ" % len(tests))
