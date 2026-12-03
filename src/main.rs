//! Блок 1 (прототип): слушает логи Pump.fun / PumpSwap через WebSocket Helius
//! и пишет события в SQLite. Остановка: Ctrl-C (данные дописываются и сессия закрывается).

mod db;
mod decode;

use decode::Program;
use futures_util::{SinkExt, StreamExt};
use serde_json::{json, Value};
use std::sync::atomic::{AtomicU64, Ordering::Relaxed};
use std::sync::{mpsc, Arc};
use std::time::Duration;
use tokio::sync::watch;
use tokio_tungstenite::{connect_async, tungstenite::Message};

struct Config {
    ws_url: String,
    db_path: String,
    programs: Vec<Program>,
    curve_trades: bool,
    idle_secs: u64,
}

#[derive(Default)]
struct Stats {
    msgs: AtomicU64,
    bytes: AtomicU64,
    events: AtomicU64,
    skipped: AtomicU64,
    failed_tx: AtomicU64,
    reconnects: AtomicU64,
}

/// Читает .env (KEY=VALUE по строкам), не перезаписывая уже заданные переменные окружения.
fn load_dotenv() {
    if let Ok(text) = std::fs::read_to_string(".env") {
        for line in text.lines() {
            let line = line.trim();
            if line.is_empty() || line.starts_with('#') {
                continue;
            }
            if let Some((k, v)) = line.split_once('=') {
                let (k, v) = (k.trim(), v.trim().trim_matches('"'));
                if std::env::var_os(k).is_none() {
                    std::env::set_var(k, v);
                }
            }
        }
    }
}

fn load_config() -> Result<Config, String> {
    load_dotenv();
    let ws_url = match std::env::var("WS_URL") {
        Ok(u) if !u.is_empty() => u,
        _ => {
            let key = std::env::var("HELIUS_API_KEY").unwrap_or_default();
            if key.is_empty() || key.contains("сюда_ключ") {
                return Err("Не задан HELIUS_API_KEY. Впиши ключ в файл .env".into());
            }
            format!("wss://mainnet.helius-rpc.com/?api-key={key}")
        }
    };
    let sub = std::env::var("SUBSCRIBE").unwrap_or_else(|_| "amm,pump".into());
    let mut programs = Vec::new();
    for p in sub.split(',').map(|s| s.trim()) {
        match p {
            "pump" => programs.push(Program::Pump),
            "amm" => programs.push(Program::Amm),
            "" => {}
            other => return Err(format!("SUBSCRIBE: неизвестное значение '{other}' (нужно amm и/или pump)")),
        }
    }
    if programs.is_empty() {
        return Err("SUBSCRIBE пустой".into());
    }
    Ok(Config {
        ws_url,
        db_path: std::env::var("DB_PATH").unwrap_or_else(|_| "data/collector.db".into()),
        programs,
        curve_trades: std::env::var("CURVE_TRADES").map(|v| v != "none").unwrap_or(true),
        idle_secs: std::env::var("IDLE_SECS").ok().and_then(|v| v.parse().ok()).unwrap_or(60),
    })
}

fn handle_text(
    text: &str,
    program: Program,
    cfg: &Config,
    tx: &mpsc::Sender<db::Item>,
    stats: &Stats,
    connected: &mut bool,
    healthy: &mut bool,
) -> Result<(), String> {
    let v: Value = match serde_json::from_str(text) {
        Ok(v) => v,
        Err(_) => return Ok(()),
    };
    if let Some(err) = v.get("error") {
        return Err(format!("сервер вернул ошибку: {err}"));
    }
    if v.get("method").and_then(|m| m.as_str()) == Some("logsNotification") {
        let res = &v["params"]["result"];
        if !res["value"]["err"].is_null() {
            stats.failed_tx.fetch_add(1, Relaxed);
            return Ok(());
        }
        *healthy = true;
        let slot = res["context"]["slot"].as_u64().unwrap_or(0) as i64;
        let signature = match res["value"]["signature"].as_str() {
            Some(s) => s,
            None => return Ok(()),
        };
        let logs: Vec<String> = res["value"]["logs"]
            .as_array()
            .map(|a| a.iter().filter_map(|x| x.as_str().map(String::from)).collect())
            .unwrap_or_default();
        let recv = db::now_ns();
        for ev in decode::extract_events(&logs) {
            if !cfg.curve_trades
                && ev.program == Program::Pump
                && decode::event_type(ev.program, &ev.payload[..8]) == "trade"
            {
                stats.skipped.fetch_add(1, Relaxed);
                continue;
            }
            stats.events.fetch_add(1, Relaxed);
            let _ = tx.send(db::Item::Event(db::EventRow {
                signature: signature.to_string(),
                log_idx: ev.log_idx,
                slot,
                recv_ts_ns: recv,
                program: ev.program,
                payload: ev.payload,
            }));
        }
    } else if v.get("id").and_then(|i| i.as_u64()) == Some(1) && v.get("result").map(|r| r.is_number()).unwrap_or(false) {
        // подтверждение подписки
        *connected = true;
        let _ = tx.send(db::Item::Connected { program: program.as_str(), ts_ns: db::now_ns() });
        eprintln!("[{}] подписка активна", program.as_str());
    }
    Ok(())
}

async fn session(
    program: Program,
    cfg: &Config,
    tx: &mpsc::Sender<db::Item>,
    stats: &Stats,
    stop: &mut watch::Receiver<bool>,
    connected: &mut bool,
    healthy: &mut bool,
) -> Result<(), String> {
    let (ws, _) = connect_async(cfg.ws_url.as_str())
        .await
        .map_err(|e| format!("не удалось подключиться: {e}"))?;
    let (mut write, mut read) = ws.split();
    let sub = json!({
        "jsonrpc": "2.0", "id": 1, "method": "logsSubscribe",
        "params": [{"mentions": [program.id()]}, {"commitment": "confirmed"}]
    })
    .to_string();
    write.send(Message::Text(sub)).await.map_err(|e| format!("отправка подписки: {e}"))?;

    let mut ping = tokio::time::interval(Duration::from_secs(30));
    let idle = Duration::from_secs(cfg.idle_secs);
    loop {
        tokio::select! {
            _ = stop.changed() => return Ok(()),
            _ = ping.tick() => {
                write.send(Message::Ping(Vec::new())).await.map_err(|e| format!("ping: {e}"))?;
            }
            next = tokio::time::timeout(idle, read.next()) => {
                let msg = match next {
                    Err(_) => return Err(format!("нет данных {} с", cfg.idle_secs)),
                    Ok(None) => return Err("соединение закрыто сервером".into()),
                    Ok(Some(Err(e))) => return Err(format!("ошибка чтения: {e}")),
                    Ok(Some(Ok(m))) => m,
                };
                match msg {
                    Message::Text(t) => {
                        stats.msgs.fetch_add(1, Relaxed);
                        stats.bytes.fetch_add(t.len() as u64, Relaxed);
                        handle_text(&t, program, cfg, tx, stats, connected, healthy)?;
                    }
                    Message::Close(_) => return Err("получен Close".into()),
                    _ => {}
                }
            }
        }
    }
}

async fn run_stream(
    program: Program,
    cfg: Arc<Config>,
    tx: mpsc::Sender<db::Item>,
    stats: Arc<Stats>,
    mut stop: watch::Receiver<bool>,
) {
    let mut backoff = 1u64;
    loop {
        if *stop.borrow() {
            break;
        }
        let mut connected = false;
        let mut healthy = false;
        let res = session(program, &cfg, &tx, &stats, &mut stop, &mut connected, &mut healthy).await;
        let reason = match &res {
            Ok(()) => "остановка".to_string(),
            Err(e) => e.clone(),
        };
        if connected {
            let _ = tx.send(db::Item::Disconnected { program: program.as_str(), ts_ns: db::now_ns(), reason: reason.clone() });
        }
        if res.is_ok() || *stop.borrow() {
            break;
        }
        stats.reconnects.fetch_add(1, Relaxed);
        if healthy {
            backoff = 1;
        }
        eprintln!("[{}] разрыв: {reason}. Переподключение через {backoff} с", program.as_str());
        tokio::select! {
            _ = tokio::time::sleep(Duration::from_secs(backoff)) => {}
            _ = stop.changed() => break,
        }
        backoff = (backoff * 2).min(30);
    }
}

#[tokio::main]
async fn main() {
    let cfg = match load_config() {
        Ok(c) => Arc::new(c),
        Err(e) => {
            eprintln!("Ошибка настройки: {e}");
            std::process::exit(1);
        }
    };
    if let Some(dir) = std::path::Path::new(&cfg.db_path).parent() {
        if !dir.as_os_str().is_empty() {
            let _ = std::fs::create_dir_all(dir);
        }
    }
    let subscribe: Vec<&str> = cfg.programs.iter().map(|p| p.as_str()).collect();
    let (conn, session_id) = match db::open(&cfg.db_path, &subscribe.join(",")) {
        Ok(x) => x,
        Err(e) => {
            eprintln!("Не удалось открыть базу {}: {e}", cfg.db_path);
            std::process::exit(1);
        }
    };
    eprintln!(
        "Старт. Сессия #{session_id}, база: {}, подписки: {}, сделки на кривой: {}",
        cfg.db_path,
        subscribe.join("+"),
        if cfg.curve_trades { "пишем" } else { "пропускаем" }
    );

    let (tx, rx) = mpsc::channel::<db::Item>();
    let writer = db::spawn_writer(conn, session_id, rx);
    let stats = Arc::new(Stats::default());
    let (stop_tx, stop_rx) = watch::channel(false);

    let mut handles = Vec::new();
    for &p in &cfg.programs {
        handles.push(tokio::spawn(run_stream(p, cfg.clone(), tx.clone(), stats.clone(), stop_rx.clone())));
    }

    // Печать статистики раз в минуту
    {
        let stats = stats.clone();
        let mut stop = stop_rx.clone();
        handles.push(tokio::spawn(async move {
            let mut tick = tokio::time::interval(Duration::from_secs(60));
            tick.tick().await;
            let (mut last_msgs, mut last_bytes) = (0u64, 0u64);
            loop {
                tokio::select! {
                    _ = stop.changed() => break,
                    _ = tick.tick() => {
                        let (m, b) = (stats.msgs.load(Relaxed), stats.bytes.load(Relaxed));
                        eprintln!(
                            "[stat] за минуту: {} сообщений, {:.2} МБ | всего: {} сообщ., {:.1} МБ, событий {}, пропущено {}, неуспешных tx {}, переподключений {}",
                            m - last_msgs, (b - last_bytes) as f64 / 1e6,
                            m, b as f64 / 1e6,
                            stats.events.load(Relaxed), stats.skipped.load(Relaxed),
                            stats.failed_tx.load(Relaxed), stats.reconnects.load(Relaxed)
                        );
                        last_msgs = m;
                        last_bytes = b;
                    }
                }
            }
        }));
    }

    let _ = tokio::signal::ctrl_c().await;
    eprintln!("\nОстанавливаюсь, дописываю данные в базу...");
    let _ = stop_tx.send(true);
    for h in handles {
        let _ = h.await;
    }
    drop(tx);
    let _ = tokio::task::spawn_blocking(move || {
        let _ = writer.join();
    })
    .await;
    eprintln!(
        "Готово. Всего получено {:.1} МБ, записано событий: {}",
        stats.bytes.load(Relaxed) as f64 / 1e6,
        stats.events.load(Relaxed)
    );
}
