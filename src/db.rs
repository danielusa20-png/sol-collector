//! Запись в SQLite (режим WAL). Один поток-писатель, данные приходят через канал.

use crate::decode::{self, Decoded, Program};
use rusqlite::{params, Connection};
use std::sync::mpsc::{Receiver, RecvTimeoutError};
use std::thread::JoinHandle;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

pub fn now_ns() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos() as i64)
        .unwrap_or(0)
}

fn i(x: u64) -> i64 {
    i64::try_from(x).unwrap_or(i64::MAX)
}

pub struct EventRow {
    pub signature: String,
    pub log_idx: u32,
    pub slot: i64,
    pub recv_ts_ns: i64,
    pub program: Program,
    pub payload: Vec<u8>,
}

pub enum Item {
    Event(EventRow),
    Connected { program: &'static str, ts_ns: i64 },
    Disconnected { program: &'static str, ts_ns: i64, reason: String },
}

const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS sessions(
    id INTEGER PRIMARY KEY,
    start_ts_ns INTEGER NOT NULL,
    last_heartbeat_ns INTEGER NOT NULL,
    end_ts_ns INTEGER,
    subscribe TEXT,
    version TEXT
);
CREATE TABLE IF NOT EXISTS connections(
    id INTEGER PRIMARY KEY,
    session_id INTEGER NOT NULL,
    program TEXT NOT NULL,
    connected_ts_ns INTEGER NOT NULL,
    disconnected_ts_ns INTEGER,
    reason TEXT
);
CREATE TABLE IF NOT EXISTS events_raw(
    id INTEGER PRIMARY KEY,
    session_id INTEGER NOT NULL,
    signature TEXT NOT NULL,
    log_idx INTEGER NOT NULL,
    slot INTEGER NOT NULL,
    recv_ts_ns INTEGER NOT NULL,
    program TEXT NOT NULL,
    event_type TEXT NOT NULL,
    payload BLOB NOT NULL,
    UNIQUE(signature, log_idx)
);
CREATE INDEX IF NOT EXISTS ev_type_slot ON events_raw(event_type, slot);
CREATE TABLE IF NOT EXISTS tokens(
    mint TEXT PRIMARY KEY,
    name TEXT, symbol TEXT, uri TEXT,
    bonding_curve TEXT, creator TEXT, user TEXT,
    create_slot INTEGER, create_block_ts INTEGER, create_sig TEXT,
    event_id INTEGER
);
CREATE TABLE IF NOT EXISTS trades(
    event_id INTEGER PRIMARY KEY,
    signature TEXT, slot INTEGER, recv_ts_ns INTEGER, block_ts INTEGER,
    mint TEXT, user TEXT, is_buy INTEGER,
    sol_amount INTEGER, token_amount INTEGER,
    virtual_sol INTEGER, virtual_token INTEGER,
    real_sol INTEGER, real_token INTEGER
);
CREATE INDEX IF NOT EXISTS trades_mint_slot ON trades(mint, slot);
CREATE TABLE IF NOT EXISTS migrations(
    event_id INTEGER PRIMARY KEY,
    signature TEXT, slot INTEGER, recv_ts_ns INTEGER, block_ts INTEGER,
    mint TEXT, pool TEXT, user TEXT
);
";

/// Открывает базу, создаёт таблицы и новую запись сессии.
pub fn open(path: &str, subscribe: &str) -> rusqlite::Result<(Connection, i64)> {
    let conn = Connection::open(path)?;
    conn.busy_timeout(Duration::from_secs(5))?;
    conn.execute_batch("PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;")?;
    conn.execute_batch(SCHEMA)?;
    let t = now_ns();
    conn.execute(
        "INSERT INTO sessions(start_ts_ns, last_heartbeat_ns, subscribe, version) VALUES(?1, ?1, ?2, ?3)",
        params![t, subscribe, env!("CARGO_PKG_VERSION")],
    )?;
    let id = conn.last_insert_rowid();
    Ok((conn, id))
}

fn insert_event(tx: &rusqlite::Transaction, session_id: i64, ev: &EventRow) -> rusqlite::Result<()> {
    let et = decode::event_type(ev.program, &ev.payload[..8]);
    let n = tx.execute(
        "INSERT OR IGNORE INTO events_raw(session_id, signature, log_idx, slot, recv_ts_ns, program, event_type, payload)
         VALUES(?1,?2,?3,?4,?5,?6,?7,?8)",
        params![
            session_id,
            ev.signature,
            ev.log_idx,
            ev.slot,
            ev.recv_ts_ns,
            ev.program.as_str(),
            et,
            ev.payload
        ],
    )?;
    if n == 0 {
        return Ok(()); // дубликат (то же событие пришло по двум подпискам)
    }
    let id = tx.last_insert_rowid();
    match decode::decode(ev.program, &ev.payload) {
        Decoded::Create(c) => {
            tx.execute(
                "INSERT OR IGNORE INTO tokens(mint,name,symbol,uri,bonding_curve,creator,user,create_slot,create_block_ts,create_sig,event_id)
                 VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11)",
                params![c.mint, c.name, c.symbol, c.uri, c.bonding_curve, c.creator, c.user, ev.slot, c.timestamp, ev.signature, id],
            )?;
        }
        Decoded::Trade(t) => {
            let is_buy = t.is_buy as i64;
            tx.execute(
                "INSERT OR IGNORE INTO trades(event_id,signature,slot,recv_ts_ns,block_ts,mint,user,is_buy,sol_amount,token_amount,virtual_sol,virtual_token,real_sol,real_token)
                 VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11,?12,?13,?14)",
                params![
                    id, ev.signature, ev.slot, ev.recv_ts_ns, t.timestamp, t.mint, t.user,
                    is_buy, i(t.sol_amount), i(t.token_amount),
                    i(t.virtual_sol), i(t.virtual_token), i(t.real_sol), i(t.real_token)
                ],
            )?;
        }
        Decoded::Migrate(m) => {
            tx.execute(
                "INSERT OR IGNORE INTO migrations(event_id,signature,slot,recv_ts_ns,block_ts,mint,pool,user)
                 VALUES(?1,?2,?3,?4,?5,?6,?7,?8)",
                params![id, ev.signature, ev.slot, ev.recv_ts_ns, m.timestamp, m.mint, m.pool, m.user],
            )?;
        }
        Decoded::None => {}
    }
    Ok(())
}

fn flush(conn: &mut Connection, session_id: i64, batch: &mut Vec<Item>) -> rusqlite::Result<()> {
    if batch.is_empty() {
        return Ok(());
    }
    let tx = conn.transaction()?;
    for item in batch.drain(..) {
        match item {
            Item::Connected { program, ts_ns } => {
                tx.execute(
                    "INSERT INTO connections(session_id, program, connected_ts_ns) VALUES(?1,?2,?3)",
                    params![session_id, program, ts_ns],
                )?;
            }
            Item::Disconnected { program, ts_ns, reason } => {
                tx.execute(
                    "UPDATE connections SET disconnected_ts_ns=?1, reason=?2
                     WHERE id=(SELECT max(id) FROM connections
                               WHERE session_id=?3 AND program=?4 AND disconnected_ts_ns IS NULL)",
                    params![ts_ns, reason, session_id, program],
                )?;
            }
            Item::Event(ev) => insert_event(&tx, session_id, &ev)?,
        }
    }
    tx.commit()
}

/// Запускает поток-писатель. Завершается, когда все отправители канала закрыты.
pub fn spawn_writer(mut conn: Connection, session_id: i64, rx: Receiver<Item>) -> JoinHandle<()> {
    std::thread::spawn(move || {
        let mut batch: Vec<Item> = Vec::new();
        let mut last_flush = Instant::now();
        let mut last_hb = Instant::now();
        loop {
            let mut closed = false;
            match rx.recv_timeout(Duration::from_millis(250)) {
                Ok(item) => batch.push(item),
                Err(RecvTimeoutError::Timeout) => {}
                Err(RecvTimeoutError::Disconnected) => closed = true,
            }
            if closed || batch.len() >= 500 || last_flush.elapsed() >= Duration::from_secs(1) {
                let n = batch.len();
                if let Err(e) = flush(&mut conn, session_id, &mut batch) {
                    eprintln!("[db] ОШИБКА записи пачки из {n} элементов: {e}");
                    batch.clear();
                }
                last_flush = Instant::now();
            }
            if last_hb.elapsed() >= Duration::from_secs(30) {
                let _ = conn.execute(
                    "UPDATE sessions SET last_heartbeat_ns=?1 WHERE id=?2",
                    params![now_ns(), session_id],
                );
                last_hb = Instant::now();
            }
            if closed {
                let t = now_ns();
                let _ = conn.execute(
                    "UPDATE sessions SET last_heartbeat_ns=?1, end_ts_ns=?1 WHERE id=?2",
                    params![t, session_id],
                );
                break;
            }
        }
    })
}
