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


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print("OK  ", t.__name__)
    print("\nВСЕ %d ТЕСТОВ ПРОШЛИ" % len(tests))
