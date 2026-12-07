#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Автотесты для explore.py. Запуск:  python3 analysis/test_explore.py
Цены строятся вручную, поэтому тесты не зависят от настоящих данных.
"""
import importlib.util
import random
import sys
from pathlib import Path

spec = importlib.util.spec_from_file_location("ex", Path(__file__).resolve().parent / "explore.py")
ex = importlib.util.module_from_spec(spec)
sys.modules["ex"] = ex
spec.loader.exec_module(ex)
sw = ex.sw

BIG = 10 ** 18
P0 = 1e-3


def row(slot, mult, user="u", is_buy=1):
    return (slot, user, is_buy, 10 ** 8, 10 ** 8, BIG, int(BIG / (P0 * mult)), 0)


def cfg0(overhead=0.0006):
    c = sw.Cfg()
    c.tx_overhead_sol, c.position_sol = overhead, 0.08
    return c


def test_fixed_exit_flat_costs():
    rows = [row(s, 1.0) for s in range(0, 200, 10)]
    slots = [r[0] for r in rows]
    ret, run = ex.fixed_exit(rows, slots, 0, 1, 25, cfg0(), 125, 10 ** 9)
    assert -0.041 < ret < -0.037, ret            # комиссия 2×1.25% + накладные 2×0.0006 при 0.08 SOL ≈ -3.9%
    assert abs(run) < 1e-9, run                  # цена не двигалась — ухода нет


def test_fixed_exit_price_doubles():
    rows = [row(0, 1.0), row(10, 1.0), row(20, 2.0), row(30, 2.0), row(40, 2.0), row(50, 2.0)]
    slots = [r[0] for r in rows]
    ret, run = ex.fixed_exit(rows, slots, 0, 1, 30, cfg0(0.0), 0, 10 ** 9)   # вход по цене 1.0, выход (слот 32) по 2.0
    assert 0.99 < ret < 1.001, ret
    rows2 = [row(0, 1.0), row(1, 1.5), row(10, 1.5), row(20, 1.5), row(40, 1.5)]
    ret2, run2 = ex.fixed_exit(rows2, [r[0] for r in rows2], 0, 1, 30, cfg0(0.0), 0, 10 ** 9)
    assert 0.49 < run2 < 0.51, run2              # за 1 слот задержки цена ушла на +50% — это видно
    assert abs(ret2) < 0.01, ret2                # купили уже дорого, дальше флэт: ≈ 0 (а не +50%)


def test_fixed_exit_censored():
    rows = [row(s, 1.0) for s in range(0, 100, 10)]
    assert ex.fixed_exit(rows, [r[0] for r in rows], 0, 1, 30, cfg0(), 125, 20) is None


def test_age_bins():
    assert ex.age_bin(0) == 0 and ex.age_bin(0.79) == 0 and ex.age_bin(0.8) == 1
    assert ex.age_bin(5000) == len(ex.AGE_EDGES) - 1 and ex.age_bin(-3) == 0
    assert ex.group_of(1.0) == 0 and ex.group_of(2.4) == 1 and ex.group_of(9999) == len(ex.GROUPS) - 1


def _info():
    return {"vs0": BIG, "vt0": int(BIG / P0), "create_slot": 0, "creator": "C", "supply": 10 ** 15,
            "prev_launches": 2, "prev_grad": 0}


def _path(n, tail_mult):
    rows = []
    for i in range(n):
        m = 1.0 + 0.05 * i if i < n - 10 else tail_mult
        rows.append(row(3 * i, m, user="C" if i == 0 else "u%d" % (i % 7), is_buy=1 if (i % 3 or i == 0) else 0))
    return rows


def test_features_are_causal():
    cfg = sw.Cfg()
    a = ex.decisions_for_token(_info(), _path(80, 1.0), cfg)
    b = ex.decisions_for_token(_info(), _path(80, 9.0), cfg)     # меняем только ПОСЛЕДНИЕ 10 сделок
    k = 80 - 10
    early_a = [(x[0], x[1], x[2]) for x in a if x[1] < k]
    early_b = [(x[0], x[1], x[2]) for x in b if x[1] < k]
    assert early_a and early_a == early_b, "признаки раннего решения изменились из-за будущего"
    assert all(x[2]["creator_sold"] == 0.0 for x in a if x[1] < 3)


def test_scan_finds_planted_rule_and_ignores_noise():
    rng = random.Random(7)

    def mk(split, n):
        out = []
        for t in range(n):
            f = {k: rng.random() for k in ex.FEATS}
            f["age"] = 1.0
            r = (0.5 if f["mult"] > 0.8 else -0.1) + rng.uniform(-0.05, 0.05)
            out.append({"mint": "%s%d" % (split, t), "cls": "normal", "split": split, "abin": 1, "i": 3, "grp": 0,
                        "f": f, "o": {(1, 10): r}, "run": {1: 0.0}})
        return out
    tr, va = mk("train", 600), mk("val", 600)
    nh, res = ex.scan_rules(tr, va, min_n=40, top=5)
    assert nh > 0 and res
    top = res[0]
    assert top["key"][1] == "mult" and top["key"][2] == 4, top["key"]
    assert top["val"][1] > 0.4 and top["val"][1] - 1.96 * top["val"][2] > 0
    noise = [r for r in res if r["key"][1] != "mult"]
    for r in noise:                                 # шумовые признаки на Validation не должны выглядеть прибыльными
        assert r["val"][1] < 0.2, r


def test_scan_noise_only_gives_no_accepted_rules():
    rng = random.Random(11)

    def mk(split, n):
        return [{"mint": "%s%d" % (split, t), "cls": "normal", "split": split, "abin": 1, "i": 1, "grp": 0,
                 "f": dict({k: rng.random() for k in ex.FEATS}, age=1.0), "o": {(1, 10): rng.uniform(-0.3, 0.1) - 0.05},
                 "run": {1: 0.0}} for t in range(n)]
    nh, res = ex.scan_rules(mk("train", 500), mk("val", 500), min_n=40, top=15)
    ok = [r for r in res if r["val"][0] >= 40 and r["val"][1] - 1.96 * r["val"][2] > 0]
    assert not ok, ok                               # доходность в среднем отрицательна — принять нельзя


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print("OK  ", t.__name__)
    print("\nВСЕ %d ТЕСТОВ ПРОШЛИ" % len(tests))
