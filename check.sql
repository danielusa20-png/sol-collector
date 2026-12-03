.headers on
.mode column

-- 1. Сессии (если end пустой, а программа не работает, то её выключили жёстко; ориентируйся на heartbeat)
SELECT id,
       datetime(start_ts_ns/1000000000, 'unixepoch', 'localtime') AS start,
       datetime(COALESCE(end_ts_ns, last_heartbeat_ns)/1000000000, 'unixepoch', 'localtime') AS last_seen,
       subscribe
FROM sessions;

-- 2. Сколько каких событий записано
SELECT program, event_type, count(*) AS n FROM events_raw GROUP BY 1,2 ORDER BY n DESC;

-- 3. ПРОВЕРКА ДЕКОДЕРА: сырых событий и разобранных строк должно быть примерно поровну
SELECT
  (SELECT count(*) FROM events_raw WHERE event_type='create')  AS raw_create,
  (SELECT count(*) FROM tokens)                                AS tokens_decoded,
  (SELECT count(*) FROM events_raw WHERE program='pump' AND event_type='trade') AS raw_trade,
  (SELECT count(*) FROM trades)                                AS trades_decoded,
  (SELECT count(*) FROM events_raw WHERE event_type='migrate') AS raw_migrate,
  (SELECT count(*) FROM migrations)                            AS migrations_decoded;

-- 4. Последние 5 новых токенов
SELECT symbol, name, mint, datetime(create_block_ts,'unixepoch','localtime') AS created FROM tokens ORDER BY event_id DESC LIMIT 5;

-- 5. Последние 5 сделок на кривой (SOL = sol_amount / 1e9)
SELECT substr(mint,1,8) AS mint, is_buy, sol_amount/1e9 AS sol, virtual_sol/1e9 AS vsol FROM trades ORDER BY event_id DESC LIMIT 5;

-- 6. Темп записи по минутам (последние 10 минут)
SELECT strftime('%H:%M', recv_ts_ns/1000000000, 'unixepoch', 'localtime') AS minute, count(*) AS events
FROM events_raw GROUP BY minute ORDER BY minute DESC LIMIT 10;

-- 7. Разрывы соединения
SELECT program, datetime(connected_ts_ns/1000000000,'unixepoch','localtime') AS connected,
       datetime(disconnected_ts_ns/1000000000,'unixepoch','localtime') AS disconnected, reason
FROM connections ORDER BY id DESC LIMIT 10;

-- 8. Размер базы, МБ
SELECT round(page_count * page_size / 1048576.0, 1) AS db_mb FROM pragma_page_count(), pragma_page_size();
