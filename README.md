# sol-collector: Этап 0, живой сборщик (Блок 1, прототип)

Слушает логи Pump.fun и PumpSwap через WebSocket Helius и пишет события в SQLite (WAL).

## Запуск (Mac)
1. `cp .env.example .env` и впиши HELIUS_API_KEY
2. `cargo test`            (первая сборка, 3–6 минут; тесты разбора должны пройти)
3. `caffeinate -i cargo run --release`   (caffeinate не даёт Mac уснуть)
4. Остановка: Ctrl-C (данные дописываются, сессия закрывается)
5. Проверка в другой вкладке: `sqlite3 data/collector.db < check.sql`

## Таблицы
- events_raw: ВСЕ события, сырой payload (BLOB) + слот + время получения (нс). Источник истины.
- tokens / trades / migrations: удобный разбор событий pump.fun (bonding curve).
- sessions / connections: когда сборщик работал и когда были разрывы (для Python: где в данных дыры).

PumpSwap (amm) пока хранится только сырым: поля разбираем в Python по IDL.

## Чтение из Python
    import sqlite3, pandas as pd
    con = sqlite3.connect("data/collector.db")
    df = pd.read_sql("SELECT * FROM trades WHERE mint = ?", con, params=[mint])
