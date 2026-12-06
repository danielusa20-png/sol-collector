#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Первичный анализ базы коллектора: проверка экономики «второй волны» на кривой Pump.fun.

Только стандартная библиотека Python (3.8+), ничего устанавливать не нужно.
База открывается ТОЛЬКО на чтение. Запуск:

    python3 analysis/second_wave.py                # полный анализ
    python3 analysis/second_wave.py --limit-tokens 3000   # быстрый прогон для проверки

В VS Code: открыть файл и нажать ▶ (Run Python File) либо запустить из терминала.
Блоки с «# %%» можно запускать по одному (нужно расширение Jupyter, необязательно).

Что считает скрипт (по порядку отчёта):
  1. Покрытие данных: сессии, дыры, отношение сырых событий к разобранным.
  2. Проверка модели: выполняется ли x*y=k на реальных сделках, какая комиссия на кривой.
  3. Воронка токенов: сколько попало в анализ и почему остальные отброшены.
  4. Бэктест «второй волны» с честным исполнением (резервы пула, задержка в слотах, комиссии).
  5. Четыре варианта входа: два контроля (случайный вход) / сигнал по шаблону /
     сигнал + «органические» фильтры.

ГЛАВНОЕ ПРАВИЛО ЧТЕНИЯ: стратегия имеет смысл, только если она заметно лучше СЛУЧАЙНОГО входа
при тех же правилах выхода и тех же издержках. Прибыль «вообще» ничего не доказывает.
"""
from __future__ import annotations

import argparse
import csv
import math
import random
import sqlite3
import statistics
import struct
import sys
import time
from collections import Counter
from datetime import datetime
from itertools import groupby
from pathlib import Path


# %% ───────────────────────── Настройки (меняй здесь) ─────────────────────────
class Cfg:
    # --- деньги и исполнение ---
    sol_usd = 150.0              # курс SOL, только для пересчёта в доллары в отчёте
    position_sol = 0.08          # размер позиции в SOL (~$12 при курсе 150)
    tx_overhead_sol = 0.0006     # приоритетная комиссия + чаевые Jito + базовая, НА КАЖДУЮ транзакцию
    latency_slots = 2            # задержка исполнения в слотах (1–2 слота ≈ 400–800 мс)
    slot_sec = 0.4               # длительность слота
    curve_fee_bps_default = 125  # комиссия кривой (если не удалось определить по данным)
    amm_extra_fee_bps = 40       # доп. штраф для сделок, закрытых «на выходе в AMM» (оценка)

    # --- отбор токенов ---
    min_trades = 30              # минимум сделок у токена, чтобы он попал в анализ
    gap_sec = 10                 # пауза в потоке дольше этого = дыра в данных

    # --- определение «второй волны» (задано ДО просмотра результатов; не подгонять под них) ---
    wave1_mult = 2.0             # пик первой волны >= во столько раз выше стартовой цены
    retain_min = 0.30            # после отката должно удерживаться >= 30% от первого движения
    dd_min = 0.15                # откат от пика не меньше 15% (должна быть настоящая пауза)
    consol_min_s = 10            # от пика до дна не быстрее 10 с (иначе это шум первого пампа)
    consol_max_s = 600           # от пика до сигнала не дольше 10 мин (иначе интерес ушёл)
    rebound = 0.10               # сигнал: цена выше дна на 10%
    confirm_k = 0                # сигнал лишь когда уже >= K РАЗНЫХ покупателей, впервые купивших токен после дна.
                                 # 0 = без подтверждения; в обычном запуске K считается по Train (calibrate_k)
    split_embargo_s = 600        # токены, созданные ближе 10 мин к границе Train/Validation, не используются
    min_signals_validation = 150 # меньше сигналов на Validation = выборка мала для жёсткого вывода

    # --- «органические» фильтры (документ: кто покупает на развороте) ---
    min_new_buyers = 5           # новых покупателей (не торговавших раньше) между дном и сигналом
    max_early_share = 0.50       # доля объёма покупок от «ранних» кошельков не больше 50%
    max_creator_sold = 0.50      # создатель не продал более 50% купленного
    max_bundle_buyers = 6        # покупателей в первых слотах создания (признак бандла)
    early_sec = 15               # «ранний кошелёк» = торговал в первые 15 с жизни токена

    # --- правила выхода (две схемы) ---
    exits = [
        {"name": "скальп TP+30% SL-20% 3мин", "tp": 0.30, "sl": 0.20, "timeout_s": 180},
        {"name": "бегун  TP+100% SL-25% 10мин", "tp": 1.00, "sl": 0.25, "timeout_s": 600},
    ]

    # --- контроль и статистика ---
    control_min_idx = 8          # случайный вход не раньше 8-й сделки токена
    bootstrap = 1000
    seed = 12345


CFG = Cfg()


# %% ───────────────────────── Вспомогательное ─────────────────────────
def fmt_pct(x, d=1):
    return "%+.*f%%" % (d, x * 100)


def sol(lamports):
    return lamports / 1e9


class Report:
    def __init__(self):
        self.lines = []

    def p(self, s=""):
        print(s)
        self.lines.append(s)

    def save(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text("\n".join(self.lines) + "\n", encoding="utf-8")


def connect_ro(db_path):
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    con.execute("PRAGMA query_only=ON")
    return con


def local_time(ns):
    return datetime.fromtimestamp(ns / 1e9).strftime("%Y-%m-%d %H:%M:%S")


# ───────── разбор сырых payload (формат подтверждён по IDL Pump.fun) ─────────
def parse_create(p):
    """CreateEvent: name,symbol,uri, mint,bonding_curve,user,creator, ts, vtok, vsol, rtok, supply,
    token_program, is_mayhem, is_cashback, quote_mint, virtual_quote_reserves."""
    try:
        o = 8
        for _ in range(3):
            (n,) = struct.unpack_from("<I", p, o)
            if n > 2048:
                return None
            o += 4 + n
        o += 32 * 4
        ts, vtok, vsol, rtok, supply = struct.unpack_from("<qQQQQ", p, o)
        o += 40
        quote = None
        mayhem = p[o + 32] if len(p) > o + 32 else None   # режим mayhem: сделки агента с комиссией 0 двигают цену иначе
        if len(p) >= o + 32 + 1 + 1 + 32:
            quote = bytes(p[o + 34:o + 66]).hex()
        return {"vs0": vsol, "vt0": vtok, "supply": supply, "quote": quote, "mayhem": mayhem}
    except struct.error:
        return None


def parse_trade_fee_bps(p):
    """TradeEvent: fee_basis_points (тело+153) и creator_fee_basis_points (тело+201); +8 байт дискриминатора."""
    if len(p) < 8 + 217:
        return None
    (fee,) = struct.unpack_from("<Q", p, 8 + 153)
    (cfee,) = struct.unpack_from("<Q", p, 8 + 201)
    return fee, cfee


# %% ───────────────────────── 1. Покрытие данных ─────────────────────────
def section_coverage(con, rep, cfg):
    rep.p("=" * 78)
    rep.p("1. ПОКРЫТИЕ ДАННЫХ")
    rep.p("=" * 78)
    sessions = con.execute(
        "SELECT id, start_ts_ns, COALESCE(end_ts_ns, last_heartbeat_ns), subscribe FROM sessions ORDER BY id"
    ).fetchall()
    total_h = 0.0
    for sid, s, e, sub in sessions:
        hrs = (e - s) / 3.6e12
        total_h += hrs
        cnt = con.execute("SELECT count(*) FROM events_raw WHERE session_id=?", (sid,)).fetchone()[0]
        rep.p("  сессия #%d: %s → %s (%.2f ч), подписки: %s, событий: %s"
              % (sid, local_time(s), local_time(e), hrs, sub, format(cnt, ",")))
    rep.p("  Всего времени сбора: %.2f ч" % total_h)
    if total_h < 24:
        rep.p("  ⚠ Меньше суток данных: любые выводы о стратегии предварительные. Рынок мог быть в одной фазе.")

    rows = con.execute("SELECT program, event_type, count(*) FROM events_raw GROUP BY 1,2 ORDER BY 3 DESC").fetchall()
    rep.p("  События по типам: " + ", ".join("%s/%s=%s" % (a, b, format(c, ",")) for a, b, c in rows))

    pairs = [
        ("create → tokens", "SELECT count(*) FROM events_raw WHERE event_type='create'", "SELECT count(*) FROM tokens"),
        ("trade → trades", "SELECT count(*) FROM events_raw WHERE program='pump' AND event_type='trade'",
         "SELECT count(*) FROM trades"),
        ("migrate → migrations", "SELECT count(*) FROM events_raw WHERE event_type='migrate'",
         "SELECT count(*) FROM migrations"),
    ]
    for name, q1, q2 in pairs:
        a = con.execute(q1).fetchone()[0]
        b = con.execute(q2).fetchone()[0]
        ratio = (b / a) if a else float("nan")
        flag = "" if a == 0 or ratio > 0.99 else "  ⚠ декодер разобрал не всё"
        rep.p("  Разбор %s: сырых %s, разобрано %s (%.2f%%)%s" % (name, format(a, ","), format(b, ","), ratio * 100, flag))

    # Дыры по данным: секунды без событий pump внутри сессии
    gaps = []
    for sid, s, e, sub in sessions:
        secs = [r[0] for r in con.execute(
            "SELECT DISTINCT recv_ts_ns/1000000000 FROM events_raw WHERE session_id=? AND program='pump' ORDER BY 1",
            (sid,))]
        for a, b in zip(secs, secs[1:]):
            if b - a > cfg.gap_sec:
                gaps.append((a * 10 ** 9, b * 10 ** 9))
    # Дыры по таблице connections (разрыв и повторное подключение)
    for prog, d, c, reason in con.execute(
        "SELECT program, disconnected_ts_ns, connected_ts_ns, reason FROM connections WHERE disconnected_ts_ns IS NOT NULL"
    ):
        gaps.append((d, d + 1))  # точка разрыва; интервал до переподключения уже виден по данным
    gaps.sort()
    rep.p("  Дыр в потоке pump (пауза > %d с): %d" % (cfg.gap_sec, len(gaps)))
    for a, b in [g for g in gaps if g[1] - g[0] > 10 ** 9][:5]:
        rep.p("    %s → %s (%.0f с)" % (local_time(a), local_time(b), (b - a) / 1e9))
    return gaps, total_h


# %% ───────────────────────── 2. Комиссия кривой ─────────────────────────
def infer_fee(con, rep, cfg):
    cnt = Counter()
    for (pl,) in con.execute(
        "SELECT payload FROM events_raw WHERE program='pump' AND event_type='trade' AND id % 400 = 0 LIMIT 3000"
    ):
        r = parse_trade_fee_bps(pl)
        if r and r[0] + r[1] < 500:
            cnt[r[0] + r[1]] += 1
    if cnt and cnt.most_common(1)[0][1] >= 0.5 * sum(cnt.values()):
        fee = cnt.most_common(1)[0][0]
        rep.p("  Комиссия кривой, определена по данным: %d bps (%.2f%%), примеры: %s"
              % (fee, fee / 100, dict(cnt.most_common(3))))
        return fee
    rep.p("  ⚠ Комиссию по данным определить не удалось, беру по умолчанию %d bps." % cfg.curve_fee_bps_default)
    return cfg.curve_fee_bps_default


# %% ───────────────────────── Загрузка токенов ─────────────────────────
def load_tokens(con, limit):
    q = """SELECT k.mint, k.creator, k.user, k.create_slot, k.event_id, e.session_id, e.recv_ts_ns, e.payload
           FROM tokens k JOIN events_raw e ON e.id = k.event_id ORDER BY k.event_id"""
    if limit:
        q += " LIMIT %d" % int(limit)
    tokens = {}
    bad = 0
    launches = {}
    graduated_creators = set()
    migrated = {m: s for m, s in con.execute("SELECT mint, min(slot) FROM migrations GROUP BY mint")}
    for mint, creator, user, cslot, eid, sess, recv, payload in con.execute(q):
        c = parse_create(payload)
        if not c or c["vt0"] <= 0 or c["vs0"] <= 0:
            bad += 1
            continue
        prev = launches.get(creator, 0)
        launches[creator] = prev + 1
        c.update({
            "mint": mint, "creator": creator, "create_slot": cslot, "session": sess, "recv": recv,
            "prev_launches": prev, "prev_grad": 1 if creator in graduated_creators else 0,
            "mig_slot": migrated.get(mint),
        })
        if mint in migrated:
            graduated_creators.add(creator)
        tokens[mint] = c
    horizon = {s: m for s, m in con.execute("SELECT session_id, max(slot) FROM events_raw GROUP BY session_id")}
    return tokens, horizon, bad, launches


def iter_paths(con, limit):
    if limit:
        q = """SELECT t.mint, t.slot, t.user, t.is_buy, t.sol_amount, t.token_amount, t.virtual_sol, t.virtual_token, t.recv_ts_ns
               FROM trades t JOIN (SELECT mint FROM tokens ORDER BY event_id LIMIT %d) k ON k.mint = t.mint
               ORDER BY t.mint, t.slot, t.event_id""" % int(limit)
    else:
        q = """SELECT t.mint, t.slot, t.user, t.is_buy, t.sol_amount, t.token_amount, t.virtual_sol, t.virtual_token, t.recv_ts_ns
               FROM trades t JOIN tokens k ON k.mint = t.mint ORDER BY t.mint, t.slot, t.event_id"""
    cur = con.execute(q)
    for mint, grp in groupby(cur, key=lambda r: r[0]):
        yield mint, [r[1:] for r in grp]  # (slot,user,is_buy,sol,tok,vs,vt,recv)


# %% ───────────────────────── Модель кривой и исполнение ─────────────────────────
def check_curve_model(rows, acc):
    """Проверка по сторонам (покупка/продажа): x*y=k, Δтокенов и ΔSOL резервов против полей события.
    Строки уже отсортированы по (slot, event_id)."""
    for a, b in zip(rows, rows[1:]):
        k1 = a[5] * a[6]
        k2 = b[5] * b[6]
        side = "buy" if b[2] == 1 else "sell"
        acc["pairs"] += 1
        acc[side + "_pairs"] += 1
        dev = abs(k2 - k1) / k1 if k1 else 1.0
        if dev < 1e-3:
            acc[side + "_k_loose"] += 1
        dtok, dsol = abs(b[6] - a[6]), abs(b[5] - a[5])
        if b[4] and abs(dtok - b[4]) <= max(1, b[4] * 1e-6):
            acc[side + "_tok_ok"] += 1
        if b[3] and abs(dsol - b[3]) <= max(1, b[3] * 1e-6):
            acc[side + "_sol_ok"] += 1
        if b[3] and abs(dsol - b[3]) <= 0.02 * b[3]:
            acc[side + "_sol_close"] += 1
        if dev < 1e-6:
            acc[side + "_k_ok"] += 1
            acc["k_ok"] += 1
        if b[2] == 1:  # покупка
            pred = b[3] * a[6] // (a[5] + b[3])
            acc["buys"] += 1
            if b[4] and abs(pred - b[4]) / b[4] < 1e-4:
                acc["buy_ok"] += 1


def find_signal(info, rows, cfg):
    p0 = info["vs0"] / info["vt0"]
    cslot = info["create_slot"]
    creator = info["creator"]
    peak = p0
    peak_slot = cslot
    trough = None
    trough_i = trough_slot = None
    first_seen = {}
    early = set()
    c_bought = c_sold = 0
    bundle_buyers = set()
    for i, (slot, user, is_buy, sol_amt, tok, vs, vt, recv) in enumerate(rows):
        if user not in first_seen:
            first_seen[user] = i
        if (slot - cslot) * cfg.slot_sec <= cfg.early_sec:
            early.add(user)
        if slot - cslot <= 1 and is_buy and user != creator:
            bundle_buyers.add(user)
        if user == creator:
            if is_buy:
                c_bought += tok
            else:
                c_sold += tok
        p = vs / vt
        if p > peak:
            peak, peak_slot, trough, trough_i, trough_slot = p, slot, None, None, None
            continue
        if peak < cfg.wave1_mult * p0:
            continue
        if (slot - peak_slot) * cfg.slot_sec > cfg.consol_max_s:
            return None
        if trough is None or p < trough:
            trough, trough_i, trough_slot = p, i, slot
            continue
        retained = (trough - p0) / (peak - p0)
        dd = 1 - trough / peak
        if (retained >= cfg.retain_min and dd >= cfg.dd_min
                and (trough_slot - peak_slot) * cfg.slot_sec >= cfg.consol_min_s
                and p >= trough * (1 + cfg.rebound)):
            buyers = set()
            new_buyers = set()
            buy_sol = early_buy_sol = sell_sol = 0
            for (s2, u2, b2, sol2, tok2, vs2, vt2, r2) in rows[trough_i + 1:i + 1]:
                if b2:
                    buy_sol += sol2
                    buyers.add(u2)
                    if first_seen[u2] > trough_i:
                        new_buyers.add(u2)
                    if u2 in early:
                        early_buy_sol += sol2
                else:
                    sell_sol += sol2
            # new_buyers = покупатели между дном и сигналом, чья ПЕРВАЯ сделка по токену случилась после дна
            if len(new_buyers) < cfg.confirm_k:
                continue  # подтверждения мало: ждём следующих новых покупателей (дно/пик при этом не сбрасываются)
            return {
                "i": i, "slot": slot, "peak_mult": peak / p0, "retained": retained, "dd": dd,
                "t_sig_s": (slot - cslot) * cfg.slot_sec,
                "consol_s": (trough_slot - peak_slot) * cfg.slot_sec,
                "mcap_sol": p * info["supply"] / 1e9,
                "unique_buyers": len(buyers), "new_buyers": len(new_buyers),
                "early_share": (early_buy_sol / buy_sol) if buy_sol else 0.0,
                "buy_share": (buy_sol / (buy_sol + sell_sol)) if (buy_sol + sell_sol) else 0.0,
                "creator_bought": int(c_bought > 0),
                "creator_sold": (c_sold / c_bought) if c_bought else (1.0 if c_sold else 0.0),
                "bundle_buyers": len(bundle_buyers),
                "prev_launches": info["prev_launches"], "prev_grad": info["prev_grad"],
            }
    return None


def first_wave_idx(info, rows, cfg):
    """Индекс сделки, на которой цена впервые выросла в wave1_mult раз от стартовой (иначе None)."""
    target = cfg.wave1_mult * info["vs0"] / info["vt0"]
    for i, r in enumerate(rows):
        if r[5] / r[6] >= target:
            return i
    return None


def passes_filters(sig, cfg):
    return (sig["new_buyers"] >= cfg.min_new_buyers
            and sig["early_share"] <= cfg.max_early_share
            and sig["creator_sold"] <= cfg.max_creator_sold
            and sig["bundle_buyers"] <= cfg.max_bundle_buyers)


def split_tokens(tokens, cfg):
    """Время создания токена: первая половина = Train, вторая = Validation; полоса ±embargo у границы выброшена."""
    recs = sorted((t["recv"], m) for m, t in tokens.items())
    if not recs:
        return {}, None
    cut = recs[len(recs) // 2][0]
    emb = int(cfg.split_embargo_s * 1e9)
    side = {}
    for r, m in recs:
        if r < cut - emb:
            side[m] = "train"
        elif r > cut + emb:
            side[m] = "val"
    return side, cut


def calibrate_k(values, floor=3):
    """K = медиана new_buyers среди кандидатов на Train (без подтверждения), но не меньше floor."""
    return max(floor, int(statistics.median(values))) if values else floor


def overlaps(gaps, t0n, t1n):
    return any(a < t1n and b > t0n for a, b in gaps)


def collector_running(con, now_ns=None):
    """Коллектор считается запущенным, если у последней сессии нет конца и пульс свежее 120 с."""
    r = con.execute("SELECT end_ts_ns, last_heartbeat_ns FROM sessions ORDER BY id DESC LIMIT 1").fetchone()
    if not r:
        return False
    now_ns = now_ns if now_ns is not None else int(time.time() * 1e9)
    return r[0] is None and now_ns - r[1] < 120 * 10 ** 9


def make_snapshot(live_db, out_dir):
    """Копия БД через sqlite backup (безопасно для WAL). Живую БД не меняет. Возвращает путь копии."""
    src = connect_ro(live_db)
    if collector_running(src):
        src.close()
        raise RuntimeError("Коллектор, похоже, ещё запущен (свежий пульс). Остановите его (Ctrl-C) и повторите.")
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    dst_path = out_dir / ("collector_%s.db" % datetime.now().strftime("%Y%m%d_%H%M%S"))
    dst = sqlite3.connect(str(dst_path))
    src.backup(dst)
    n_src = src.execute("SELECT count(*) FROM events_raw").fetchone()[0]
    n_dst = dst.execute("SELECT count(*) FROM events_raw").fetchone()[0]
    dst.close()
    src.close()
    if n_src != n_dst:
        raise RuntimeError("Копия не совпала с оригиналом: %d != %d" % (n_src, n_dst))
    return dst_path


def run_trade(rows, i_sig, info, cfg, fee_bps, ex, horizon_slot):
    """Покупка по кривой через latency_slots после сигнала, выход по TP/SL/таймауту тоже с задержкой."""
    n = len(rows)
    entry_slot = rows[i_sig][0] + cfg.latency_slots
    j = i_sig
    while j + 1 < n and rows[j + 1][0] <= entry_slot:
        j += 1
    vs, vt = rows[j][5], rows[j][6]
    budget = int(cfg.position_sol * 1e9)
    overhead = int(cfg.tx_overhead_sol * 1e9)
    sol_in = budget * 10000 // (10000 + fee_bps)
    tokens = sol_in * vt // (vs + sol_in)
    if tokens <= 0:
        return None
    spot_in = vs / vt
    slip_in = (sol_in / tokens) / spot_in - 1
    eff = budget / tokens
    tp_p, sl_p = eff * (1 + ex["tp"]), eff * (1 - ex["sl"])
    timeout_slot = entry_slot + int(ex["timeout_s"] / cfg.slot_sec)

    reason, trig_slot, k = None, None, j + 1
    while k < n and rows[k][0] <= timeout_slot:
        p = rows[k][5] / rows[k][6]
        if p >= tp_p:
            reason, trig_slot = "tp", rows[k][0]
            break
        if p <= sl_p:
            reason, trig_slot = "sl", rows[k][0]
            break
        k += 1
    if reason is None:
        reason, trig_slot = "timeout", timeout_slot
    exec_slot = trig_slot + cfg.latency_slots
    mig = info["mig_slot"]
    grad = mig is not None and mig <= exec_slot
    if not grad and exec_slot > horizon_slot:
        return {"reason": "censored"}
    m = max(j, min(k, n - 1) if reason != "timeout" else k - 1)
    while m + 1 < n and rows[m + 1][0] <= exec_slot:
        m += 1
    if grad:
        m = n - 1
    vs2, vt2 = rows[m][5], rows[m][6]
    gross = tokens * vs2 // (vt2 + tokens)
    fee = gross * fee_bps // 10000
    if grad:
        fee += gross * cfg.amm_extra_fee_bps // 10000
    net = gross - fee
    slip_out = gross / (tokens * vs2 / vt2) - 1
    ret = (net - overhead) / (budget + overhead) - 1
    return {"reason": "grad" if grad else reason, "ret": ret, "slip_in": slip_in, "slip_out": slip_out,
            "hold_s": (exec_slot - entry_slot) * cfg.slot_sec, "grad": grad}


# %% ───────────────────────── Статистика ─────────────────────────
def summarize(rets, rng, boot):
    n = len(rets)
    if n == 0:
        return None
    wins = [r for r in rets if r > 0]
    losses = [-r for r in rets if r <= 0]
    s = sorted(rets)
    out = {
        "n": n, "win": len(wins) / n, "mean": sum(rets) / n, "median": statistics.median(rets),
        "p10": s[int(0.10 * (n - 1))], "p90": s[int(0.90 * (n - 1))],
        "avg_win": (sum(wins) / len(wins)) if wins else 0.0,
        "avg_loss": (sum(losses) / len(losses)) if losses else 0.0,
    }
    if n >= 5:
        means = sorted(sum(rng.choices(rets, k=n)) / n for _ in range(boot))
        out["ci"] = (means[int(0.025 * boot)], means[int(0.975 * boot) - 1])
    else:
        out["ci"] = (float("nan"), float("nan"))
    w, l = out["avg_win"], out["avg_loss"]
    out["be_win"] = (l / (w + l)) if (w + l) > 0 else float("nan")
    return out


def print_table(rep, title, groups, rng, boot):
    rep.p("  " + title)
    rep.p("    %-34s %6s %6s %8s %8s %8s %8s %-18s %7s" % (
        "вариант", "N", "win%", "mean", "median", "p10", "p90", "CI95 среднего", "БУ-win%"))
    for name, rets in groups:
        st = summarize(rets, rng, boot)
        if not st:
            rep.p("    %-34s %6d  (нет данных)" % (name, 0))
            continue
        ci = "[%s; %s]" % (fmt_pct(st["ci"][0], 0), fmt_pct(st["ci"][1], 0)) if st["n"] >= 5 else "—"
        rep.p("    %-34s %6d %5.0f%% %8s %8s %8s %8s %-18s %6.0f%%" % (
            name, st["n"], st["win"] * 100, fmt_pct(st["mean"]), fmt_pct(st["median"]),
            fmt_pct(st["p10"], 0), fmt_pct(st["p90"], 0), ci, st["be_win"] * 100))


# %% ───────────────────────── Главный сценарий ─────────────────────────
def main(argv=None):
    ap = argparse.ArgumentParser(description="Анализ второй волны по базе коллектора")
    data_dir = Path(__file__).resolve().parent.parent / "data"
    snaps = sorted((data_dir / "snapshots").glob("collector_*.db"))
    ap.add_argument("--db", default=str(snaps[-1]) if snaps else str(data_dir / "collector.db"),
                    help="по умолчанию — последняя КОПИЯ из data/snapshots (создаётся командой --snapshot)")
    ap.add_argument("--snapshot", action="store_true",
                    help="сделать копию data/collector.db в data/snapshots и выйти (коллектор должен быть остановлен)")
    ap.add_argument("--allow-live", action="store_true", help="разрешить анализ живой data/collector.db (не рекомендуется)")
    ap.add_argument("--k", type=int, default=-1, help="K подтверждения; -1 = посчитать по Train")
    ap.add_argument("--token-class", choices=["all", "normal", "mayhem"], default="all",
                    help="какие токены анализировать: обычные, режим mayhem (сделки агента с комиссией 0) или все")
    ap.add_argument("--limit-tokens", type=int, default=0, help="только первые N токенов (быстрая проверка)")
    ap.add_argument("--sol-usd", type=float, default=CFG.sol_usd)
    ap.add_argument("--position-sol", type=float, default=CFG.position_sol)
    ap.add_argument("--latency", type=int, default=CFG.latency_slots)
    ap.add_argument("--tx-overhead-sol", type=float, default=CFG.tx_overhead_sol)
    ap.add_argument("--min-trades", type=int, default=CFG.min_trades)
    ap.add_argument("--seed", type=int, default=CFG.seed)
    args = ap.parse_args(argv)
    if args.snapshot:
        try:
            print("Копия готова: %s" % make_snapshot(data_dir / "collector.db", data_dir / "snapshots"))
            return 0
        except RuntimeError as e:
            print(str(e))
            return 1
    p_db = Path(args.db).resolve()
    if p_db.name == "collector.db" and p_db.parent.name == "data" and not args.allow_live:
        print("Анализ идёт только по КОПИИ остановленной базы. Сначала: python3 analysis/second_wave.py --snapshot")
        return 1
    cfg = CFG
    cfg.sol_usd, cfg.position_sol, cfg.latency_slots = args.sol_usd, args.position_sol, args.latency
    cfg.tx_overhead_sol, cfg.min_trades, cfg.seed = args.tx_overhead_sol, args.min_trades, args.seed
    rng = random.Random(cfg.seed)
    t0 = time.time()

    if not Path(args.db).exists():
        print("Не найдена база: %s" % args.db)
        return 1
    con = connect_ro(args.db)
    rep = Report()
    rep.p("Анализ второй волны | база: %s | %s" % (args.db, datetime.now().strftime("%Y-%m-%d %H:%M")))
    rep.p("Параметры: позиция %.3f SOL (~$%.0f), задержка %d слота, накладные %.4f SOL/tx, курс SOL $%.0f"
          % (cfg.position_sol, cfg.position_sol * cfg.sol_usd, cfg.latency_slots, cfg.tx_overhead_sol, cfg.sol_usd))

    gaps, total_h = section_coverage(con, rep, cfg)

    rep.p("")
    rep.p("=" * 78)
    rep.p("2. ПРОВЕРКА МОДЕЛИ КРИВОЙ")
    rep.p("=" * 78)
    fee_bps = infer_fee(con, rep, cfg)

    tokens, horizon, bad_create, launches = load_tokens(con, args.limit_tokens)
    quotes = Counter(t["quote"] for t in tokens.values())
    main_quote = quotes.most_common(1)[0][0] if quotes else None

    cls_want = {"all": None, "mayhem": 1, "normal": 0}[args.token_class]
    rep.p("  Класс токенов: %s" % args.token_class)
    side, cut = split_tokens({m: t for m, t in tokens.items() if cls_want is None or t.get("mayhem") == cls_want}, cfg)
    rep.p("  Деление по времени создания токена: Train = %d, Validation = %d токенов (полоса ±%d с у границы выброшена)"
          % (sum(1 for v in side.values() if v == "train"), sum(1 for v in side.values() if v == "val"),
             cfg.split_embargo_s))
    if args.k >= 0:
        cfg.confirm_k = args.k
        rep.p("  K подтверждения задан вручную: %d" % cfg.confirm_k)
    else:
        cfg.confirm_k, cand = 0, []
        for mint, rows in iter_paths(con, args.limit_tokens):
            info = tokens.get(mint)
            if (info is None or side.get(mint) != "train" or info["quote"] != main_quote
                    or (cls_want is not None and info.get("mayhem") != cls_want)
                    or len(rows) < cfg.min_trades or overlaps(gaps, info["recv"], rows[-1][7])):
                continue
            s0 = find_signal(info, rows, cfg)
            if s0:
                cand.append(s0["new_buyers"])
        cfg.confirm_k = calibrate_k(cand)
        q = statistics.quantiles(cand, n=4) if len(cand) >= 4 else []
        rep.p("  K ПОДТВЕРЖДЕНИЯ посчитан по Train (до просмотра Validation): кандидатов %d, квартили new_buyers %s,"
              " K = %d (медиана, не меньше 3)" % (len(cand), [round(x, 1) for x in q], cfg.confirm_k))
        rep.p("  После фильтра K на Train осталось бы кандидатов: %d из %d (правило заморожено)"
              % (sum(1 for v in cand if v >= cfg.confirm_k), len(cand)))
        rep.p("  Примечание: K действует внутри детектора — сигнал приходит позже, когда подтверждение набралось.")

    funnel = Counter()
    funnel["токенов с событием создания"] = len(tokens)
    funnel["не разобран payload создания"] = bad_create
    model = Counter()
    gap_list = gaps

    def overlaps_gap(t0n, t1n):
        for a, b in gap_list:
            if a < t1n and b > t0n:
                return True
        return False

    records = []   # по одной записи на (вариант, схема выхода)
    sig_rows = []
    for mint, rows in iter_paths(con, args.limit_tokens):
        info = tokens.get(mint)
        if info is None:
            continue
        funnel["есть сделки"] += 1
        if cls_want is not None and info.get("mayhem") != cls_want:
            funnel["исключено: другой класс токенов"] += 1
            continue
        sp = side.get(mint)
        if sp is None:
            funnel["исключено: полоса у границы Train/Validation"] += 1
            continue
        if info["quote"] != main_quote:
            funnel["исключено: котировка не SOL"] += 1
            continue
        if len(rows) < cfg.min_trades:
            funnel["исключено: меньше %d сделок" % cfg.min_trades] += 1
            continue
        if overlaps_gap(info["recv"], rows[-1][7]):
            funnel["исключено: пересекает дыру в данных"] += 1
            continue
        funnel["В АНАЛИЗЕ (допустимые токены)"] += 1
        if info.get("mayhem"):
            funnel["  из допущенных — режим mayhem"] += 1
        check_curve_model(rows, model)
        hz = horizon.get(info["session"], rows[-1][0])

        # контроль: случайный вход
        if len(rows) > cfg.control_min_idx + 3:
            ci_ = rng.randrange(cfg.control_min_idx, len(rows) - 2)
            for ex in cfg.exits:
                r = run_trade(rows, ci_, info, cfg, fee_bps, ex, hz)
                if r:
                    r["split"] = sp
                if r and r["reason"] != "censored":
                    records.append(("контроль: случайный вход", ex["name"], r))
                elif r:
                    funnel["контроль: цензурировано"] += 1

        # контроль 2: та же популяция (у токена была первая волна), но случайный момент входа после неё
        w1 = first_wave_idx(info, rows, cfg)
        if w1 is not None:
            funnel["токенов с первой волной >= %.1fx" % cfg.wave1_mult] += 1
            if len(rows) > w1 + 4:
                i2 = rng.randrange(w1 + 1, len(rows) - 2)
                for ex in cfg.exits:
                    r = run_trade(rows, i2, info, cfg, fee_bps, ex, hz)
                    if r:
                        r["split"] = sp
                    if r and r["reason"] != "censored":
                        records.append(("контроль 2: случайно после 1-й волны", ex["name"], r))

        sig = find_signal(info, rows, cfg)
        if not sig:
            continue
        funnel["сигнал «вторая волна» (по шаблону)"] += 1
        sig["split"] = sp
        funnel["сигналы по шаблону: в %s" % ("Train" if sp == "train" else "Validation")] += 1
        ok = passes_filters(sig, cfg)
        if ok:
            funnel["сигнал + органические фильтры"] += 1
        sig_rows.append((mint, sig, ok))
        for xi, ex in enumerate(cfg.exits):
            sig["ret_exit%d" % (xi + 1)] = ""
            r = run_trade(rows, sig["i"], info, cfg, fee_bps, ex, hz)
            if r is None:
                continue
            r["split"] = sp
            if r["reason"] == "censored":
                funnel["сигналы: цензурировано (данные кончились)"] += 1
                continue
            records.append(("сигнал по шаблону", ex["name"], r))
            if ok:
                records.append(("сигнал + фильтры", ex["name"], r))
            sig["ret_exit%d" % (xi + 1)] = round(r["ret"], 5)

    rep.p("  Пары последовательных сделок (порядок слот, event_id): %s" % format(model["pairs"], ","))
    for sd, nm in (("buy", "покупки"), ("sell", "продажи")):
        n = max(1, model[sd + "_pairs"])
        pc = lambda key: 100 * model[sd + "_" + key] / n
        rep.p("  %-8s n=%s | x*y=k строго %.1f%%, допуск 0.1%% %.1f%% | Δтокенов = полю токенов %.1f%% | "
              "ΔSOL = sol_amount точно %.1f%%, ±2%% %.1f%%"
              % (nm, format(model[sd + "_pairs"], ","), pc("k_ok"), pc("k_loose"), pc("tok_ok"), pc("sol_ok"),
                 pc("sol_close")))
    rep.p("  Токены покупки: предсказание формулой по резервам совпало в %.2f%% из %s покупок"
          % (100 * model["buy_ok"] / max(1, model["buys"]), format(model["buys"], ",")))
    rep.p("  Цена в бэктесте = vs/vt из резервов. Токены сходятся с резервами. Расхождение по SOL сосредоточено в токенах")
    rep.p("  режима mayhem: там сделки с комиссией 0 двигают резерв SOL в десятки раз сильнее sol_amount (см. diag_d7.py).")
    rep.p("  К порядку событий оно не относится. Поэтому mayhem и обычные токены лучше разбирать отдельно: --token-class.")
    tok_ok = min(model["buy_tok_ok"] / max(1, model["buy_pairs"]), model["sell_tok_ok"] / max(1, model["sell_pairs"]))
    if model["pairs"] and tok_ok < 0.95:
        rep.p("  ⚠ Токены сходятся с резервами менее чем в 95% пар: результаты бэктеста считать ориентировочными.")

    rep.p("")
    rep.p("=" * 78)
    rep.p("3. ВОРОНКА ТОКЕНОВ")
    rep.p("=" * 78)
    order = ["токенов с событием создания", "не разобран payload создания", "есть сделки",
             "исключено: котировка не SOL", "исключено: меньше %d сделок" % cfg.min_trades,
             "исключено: пересекает дыру в данных", "В АНАЛИЗЕ (допустимые токены)",
             "токенов с первой волной >= %.1fx" % cfg.wave1_mult,
             "сигнал «вторая волна» (по шаблону)", "сигнал + органические фильтры",
             "сигналы: цензурировано (данные кончились)", "контроль: цензурировано"]
    for k in order + [k for k in funnel if k not in order]:
        if k in funnel:
            rep.p("  %-48s %s" % (k, format(funnel[k], ",")))

    # --- Издержки ---
    rep.p("")
    rep.p("=" * 78)
    rep.p("4. СТОИМОСТЬ КРУГОВОЙ СДЕЛКИ (до проскальзывания)")
    rep.p("=" * 78)
    fixed = 2 * fee_bps / 10000 + 2 * cfg.tx_overhead_sol / cfg.position_sol
    rep.p("  Комиссия кривой туда-обратно: %.2f%% | накладные (приоритет+чаевые) 2 tx: %.2f%% | ИТОГО фиксированно ≈ %.2f%%"
          % (2 * fee_bps / 100, 100 * 2 * cfg.tx_overhead_sol / cfg.position_sol, fixed * 100))
    slips_in = [r["slip_in"] for _, _, r in records if "slip_in" in r]
    slips_out = [r["slip_out"] for _, _, r in records if "slip_out" in r]
    if slips_in:
        rep.p("  Реальное проскальзывание на кривой при позиции %.3f SOL: вход median %s, выход median %s (p90 входа %s)"
              % (cfg.position_sol, fmt_pct(statistics.median(slips_in), 2), fmt_pct(statistics.median(slips_out), 2),
                 fmt_pct(sorted(slips_in)[int(0.9 * (len(slips_in) - 1))], 2)))

    # --- Бэктест ---
    rep.p("")
    rep.p("=" * 78)
    rep.p("5. БЭКТЕСТ «ВТОРОЙ ВОЛНЫ» (после комиссий, накладных, проскальзывания и задержки)")
    rep.p("=" * 78)
    rep.p("  Читать так: 'mean' — средний результат сделки, 'CI95' — разброс среднего (если включает 0, преимущество")
    rep.p("  не доказано), 'БУ-win%' — доля прибыльных сделок, нужная для нуля при ТАКИХ средних выигрыше и проигрыше.")
    rng2 = random.Random(cfg.seed + 1)
    variants = ["контроль: случайный вход", "контроль 2: случайно после 1-й волны", "сигнал по шаблону", "сигнал + фильтры"]
    for sp_name, sp_label in (("train", "TRAIN (здесь подобран только K)"),
                              ("val", "VALIDATION (проверка; пороги не трогаем)")):
        rep.p("  ─── %s ───" % sp_label)
        for ex in cfg.exits:
            groups = []
            for v in variants:
                rets = [r["ret"] for (vn, en, r) in records
                        if vn == v and en == ex["name"] and r.get("split") == sp_name]
                groups.append((v, rets))
            print_table(rep, "Схема выхода: " + ex["name"], groups, rng2, cfg.bootstrap)
            for v in variants[2:]:
                sel = [r for (vn, en, r) in records if vn == v and en == ex["name"] and r.get("split") == sp_name]
                if sel:
                    c = Counter(r["reason"] for r in sel)
                    rep.p("      исходы «%s»: %s" % (v, ", ".join("%s=%d" % kv for kv in c.most_common())))
            rep.p("")
        if sp_name == "val":
            for v in variants[2:]:
                nv = sum(1 for (vn, en, r) in records
                         if vn == v and en == cfg.exits[0]["name"] and r.get("split") == "val")
                if nv < cfg.min_signals_validation:
                    rep.p("  ⚠ «%s»: на Validation всего %d сделок при нужных ≥%d. ВЫБОРКА МАЛА для жёсткого вывода:"
                          % (v, nv, cfg.min_signals_validation))
                    rep.p("    доверительные интервалы выше широкие, это ориентир, а не доказательство.")

    # Доля сделок, закрытых «через выход на AMM» (допущение!)
    gr = [r for (_, _, r) in records if r.get("grad")]
    if gr:
        rep.p("  ⚠ %d сделок закрыты вблизи миграции в AMM. Их результат оценён по последнему состоянию кривой"
              % len(gr))
        rep.p("    (оптимистичное допущение): после миграции данные PumpSwap у нас пока не разбираются.")

    # --- Серийные создатели ---
    rep.p("=" * 78)
    rep.p("6. СОЗДАТЕЛИ (профиль по нашим данным)")
    rep.p("=" * 78)
    top = sorted(launches.items(), key=lambda kv: -kv[1])[:5]
    serial = sum(1 for v in launches.values() if v >= 3)
    rep.p("  Уникальных создателей: %s; запустивших >= 3 токенов за окно сбора: %s (%.1f%%)"
          % (format(len(launches), ","), format(serial, ","), 100 * serial / max(1, len(launches))))
    rep.p("  Топ-5 по числу запусков: " + ", ".join("%s…=%d" % (c[:6], n) for c, n in top))
    rep.p("  (Откуда у создателя первые SOL — граф финансирования — в этих данных нет: нужны запросы к RPC, этап позже.)")

    # --- Вывод ---
    rep.p("")
    rep.p("=" * 78)
    rep.p("7. ЧТО ЭТО ЗНАЧИТ")
    rep.p("=" * 78)
    n_sig = sum(1 for (vn, en, r) in records
                if vn == "сигнал по шаблону" and en == cfg.exits[0]["name"] and r.get("split") == "val")
    rep.p("  • Сигналов по шаблону с исполнением на Validation: %d. Для надёжных выводов нужно порядка сотен сделок" % n_sig)
    rep.p("    на схему выхода (одна сделка на токен) и данные из разных дней и часов.")
    rep.p("  • Если «сигнал» не лучше «случайного входа» — шаблон второй волны сам по себе преимущества не даёт,")
    rep.p("    а положительный средний результат у обоих значит лишь, что рынок в этот период рос.")
    rep.p("  • Любую перенастройку порогов в разделе Настройки делать на ОДНОЙ части данных, а проверять на другой")
    rep.p("    (например, подбирать на сессиях до даты X, проверять на сессиях после X).")
    rep.p("  • Не учтено: очередь внутри слота, неудачные транзакции, конкуренция ботов за те же сигналы, обстановка")
    rep.p("    при перегрузке сети, влияние нашего входа на последующие сделки. Реальный результат хуже модели.")

    # --- Файлы ---
    out_dir = Path(__file__).resolve().parent / "out"
    stamp = datetime.now().strftime("%Y%m%d_%H%M") + "_" + args.token_class
    rep.save(out_dir / ("report_%s.txt" % stamp))
    csv_path = out_dir / ("signals_%s.csv" % stamp)
    if sig_rows:
        keys = ["mint"] + sorted(sig_rows[0][1].keys()) + ["passes_filters"]
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=keys, extrasaction="ignore")
            w.writeheader()
            for mint, sig, ok in sig_rows:
                d = dict(sig)
                d["mint"] = mint
                d["passes_filters"] = int(ok)
                w.writerow(d)
    rep.p("")
    rep.p("Готово за %.0f с. Отчёт: %s" % (time.time() - t0, out_dir / ("report_%s.txt" % stamp)))
    if sig_rows:
        print("Сигналы с признаками: %s" % csv_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
