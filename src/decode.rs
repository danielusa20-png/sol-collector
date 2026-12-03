//! Разбор логов транзакций Pump.fun и PumpSwap. Только стандартная библиотека.
//!
//! Принцип: сырой payload события (8 байт дискриминатора + тело) сохраняется ВСЕГДА,
//! а декодированные поля это удобная надстройка. Если смещения полей когда-нибудь
//! изменятся из-за обновления программы, сырые данные позволят перечитать историю.

pub const PUMP_PROGRAM: &str = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P";
pub const AMM_PROGRAM: &str = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA";

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Program {
    Pump,
    Amm,
}

impl Program {
    pub fn as_str(&self) -> &'static str {
        match self {
            Program::Pump => "pump",
            Program::Amm => "amm",
        }
    }
    pub fn id(&self) -> &'static str {
        match self {
            Program::Pump => PUMP_PROGRAM,
            Program::Amm => AMM_PROGRAM,
        }
    }
}

// Дискриминаторы Anchor-событий = первые 8 байт sha256("event:<Имя>").
const D_CREATE: [u8; 8] = [27, 114, 169, 77, 222, 235, 99, 118]; // CreateEvent
const D_TRADE: [u8; 8] = [189, 219, 127, 211, 78, 230, 97, 238]; // TradeEvent
const D_MIGRATE: [u8; 8] = [189, 233, 93, 185, 92, 148, 234, 148]; // CompletePumpAmmMigrationEvent
const D_AMM_BUY: [u8; 8] = [103, 244, 82, 31, 44, 245, 119, 119]; // BuyEvent
const D_AMM_SELL: [u8; 8] = [62, 47, 55, 10, 165, 3, 220, 42]; // SellEvent
const D_AMM_CREATE_POOL: [u8; 8] = [177, 49, 12, 210, 160, 118, 167, 116]; // CreatePoolEvent

pub fn event_type(program: Program, disc: &[u8]) -> &'static str {
    match program {
        Program::Pump => {
            if disc == D_CREATE {
                "create"
            } else if disc == D_TRADE {
                "trade"
            } else if disc == D_MIGRATE {
                "migrate"
            } else {
                "other"
            }
        }
        Program::Amm => {
            if disc == D_AMM_BUY {
                "buy"
            } else if disc == D_AMM_SELL {
                "sell"
            } else if disc == D_AMM_CREATE_POOL {
                "create_pool"
            } else {
                "other"
            }
        }
    }
}

pub struct RawEvent {
    pub log_idx: u32,
    pub program: Program,
    /// 8 байт дискриминатора + тело события
    pub payload: Vec<u8>,
}

/// Достаёт события из логов транзакции. Событие принадлежит программе,
/// которая в этот момент находится на вершине стека вызовов.
pub fn extract_events(logs: &[String]) -> Vec<RawEvent> {
    let mut stack: Vec<&str> = Vec::new();
    let mut out = Vec::new();
    for (idx, line) in logs.iter().enumerate() {
        if let Some(b64) = line.strip_prefix("Program data: ") {
            let program = match stack.last() {
                Some(&PUMP_PROGRAM) => Program::Pump,
                Some(&AMM_PROGRAM) => Program::Amm,
                _ => continue,
            };
            if let Some(payload) = base64_decode(b64.trim()) {
                if payload.len() >= 8 {
                    out.push(RawEvent { log_idx: idx as u32, program, payload });
                }
            }
            continue;
        }
        let mut it = line.split_whitespace();
        if it.next() != Some("Program") {
            continue;
        }
        let id = match it.next() {
            Some(x) => x,
            None => continue,
        };
        match it.next() {
            Some("invoke") => stack.push(id),
            Some("success") => {
                stack.pop();
            }
            Some(w) if w.starts_with("failed") => {
                stack.pop();
            }
            _ => {}
        }
    }
    out
}

// ---------- декодирование полей ----------

pub struct CreateData {
    pub name: String,
    pub symbol: String,
    pub uri: String,
    pub mint: String,
    pub bonding_curve: String,
    pub user: String,
    pub creator: String,
    pub timestamp: i64,
}

pub struct TradeData {
    pub mint: String,
    pub sol_amount: u64,
    pub token_amount: u64,
    pub is_buy: bool,
    pub user: String,
    pub timestamp: i64,
    pub virtual_sol: u64,
    pub virtual_token: u64,
    pub real_sol: u64,
    pub real_token: u64,
}

pub struct MigrateData {
    pub user: String,
    pub mint: String,
    pub pool: Option<String>,
    pub timestamp: Option<i64>,
}

pub enum Decoded {
    Create(CreateData),
    Trade(TradeData),
    Migrate(MigrateData),
    None,
}

struct Cur<'a> {
    b: &'a [u8],
    p: usize,
}

impl<'a> Cur<'a> {
    fn take(&mut self, n: usize) -> Option<&'a [u8]> {
        if self.p + n > self.b.len() {
            return None;
        }
        let s = &self.b[self.p..self.p + n];
        self.p += n;
        Some(s)
    }
    fn u64(&mut self) -> Option<u64> {
        let mut a = [0u8; 8];
        a.copy_from_slice(self.take(8)?);
        Some(u64::from_le_bytes(a))
    }
    fn i64(&mut self) -> Option<i64> {
        self.u64().map(|x| x as i64)
    }
    fn bool(&mut self) -> Option<bool> {
        Some(self.take(1)?[0] != 0)
    }
    fn pubkey(&mut self) -> Option<String> {
        Some(b58(self.take(32)?))
    }
    fn string(&mut self) -> Option<String> {
        let mut a = [0u8; 4];
        a.copy_from_slice(self.take(4)?);
        let n = u32::from_le_bytes(a) as usize;
        if n > 2048 {
            return None;
        }
        Some(String::from_utf8_lossy(self.take(n)?).into_owned())
    }
}

pub fn decode(program: Program, payload: &[u8]) -> Decoded {
    if payload.len() < 8 {
        return Decoded::None;
    }
    let (disc, body) = payload.split_at(8);
    if program != Program::Pump {
        // PumpSwap: пока только сырые данные, поля разберём в Python по IDL.
        return Decoded::None;
    }
    let mut c = Cur { b: body, p: 0 };
    if disc == D_TRADE {
        let r = (|| {
            Some(TradeData {
                mint: c.pubkey()?,
                sol_amount: c.u64()?,
                token_amount: c.u64()?,
                is_buy: c.bool()?,
                user: c.pubkey()?,
                timestamp: c.i64()?,
                virtual_sol: c.u64()?,
                virtual_token: c.u64()?,
                real_sol: c.u64()?,
                real_token: c.u64()?,
            })
        })();
        return r.map(Decoded::Trade).unwrap_or(Decoded::None);
    }
    if disc == D_CREATE {
        let r = (|| {
            Some(CreateData {
                name: c.string()?,
                symbol: c.string()?,
                uri: c.string()?,
                mint: c.pubkey()?,
                bonding_curve: c.pubkey()?,
                user: c.pubkey()?,
                creator: c.pubkey()?,
                timestamp: c.i64()?,
            })
        })();
        return r.map(Decoded::Create).unwrap_or(Decoded::None);
    }
    if disc == D_MIGRATE {
        // user, mint, mint_amount, sol_amount, pool_migration_fee, bonding_curve, timestamp, pool
        let user = match c.pubkey() {
            Some(x) => x,
            None => return Decoded::None,
        };
        let mint = match c.pubkey() {
            Some(x) => x,
            None => return Decoded::None,
        };
        let rest = (|| {
            c.u64()?;
            c.u64()?;
            c.u64()?;
            c.pubkey()?;
            let ts = c.i64()?;
            let pool = c.pubkey()?;
            Some((ts, pool))
        })();
        let (timestamp, pool) = match rest {
            Some((t, p)) => (Some(t), Some(p)),
            None => (None, None),
        };
        return Decoded::Migrate(MigrateData { user, mint, pool, timestamp });
    }
    Decoded::None
}

// ---------- base64 / base58 (чтобы не тянуть лишние зависимости) ----------

pub fn base64_decode(s: &str) -> Option<Vec<u8>> {
    let mut out = Vec::with_capacity(s.len() * 3 / 4);
    let mut buf: u32 = 0;
    let mut bits = 0;
    for ch in s.bytes() {
        let v = match ch {
            b'A'..=b'Z' => ch - b'A',
            b'a'..=b'z' => ch - b'a' + 26,
            b'0'..=b'9' => ch - b'0' + 52,
            b'+' => 62,
            b'/' => 63,
            b'=' => break,
            b'\n' | b'\r' | b' ' => continue,
            _ => return None,
        } as u32;
        buf = (buf << 6) | v;
        bits += 6;
        if bits >= 8 {
            bits -= 8;
            out.push((buf >> bits) as u8);
            buf &= (1 << bits) - 1;
        }
    }
    Some(out)
}

pub fn b58(bytes: &[u8]) -> String {
    const A: &[u8; 58] = b"123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";
    let zeros = bytes.iter().take_while(|&&b| b == 0).count();
    let mut digits: Vec<u8> = Vec::new(); // little-endian
    for &b in bytes {
        let mut carry = b as u32;
        for d in digits.iter_mut() {
            carry += (*d as u32) << 8;
            *d = (carry % 58) as u8;
            carry /= 58;
        }
        while carry > 0 {
            digits.push((carry % 58) as u8);
            carry /= 58;
        }
    }
    let mut s = String::with_capacity(zeros + digits.len());
    for _ in 0..zeros {
        s.push('1');
    }
    for d in digits.iter().rev() {
        s.push(A[*d as usize] as char);
    }
    s
}

#[cfg(test)]
mod tests {
    use super::*;

    fn b64_encode(data: &[u8]) -> String {
        const T: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
        let mut s = String::new();
        for ch in data.chunks(3) {
            let n = (ch[0] as u32) << 16
                | (*ch.get(1).unwrap_or(&0) as u32) << 8
                | (*ch.get(2).unwrap_or(&0) as u32);
            s.push(T[(n >> 18) as usize & 63] as char);
            s.push(T[(n >> 12) as usize & 63] as char);
            s.push(if ch.len() > 1 { T[(n >> 6) as usize & 63] as char } else { '=' });
            s.push(if ch.len() > 2 { T[n as usize & 63] as char } else { '=' });
        }
        s
    }

    #[test]
    fn base58_vectors() {
        assert_eq!(b58(&[0u8; 32]), "1".repeat(32));
        assert_eq!(b58(b"Hello World!"), "2NEpo7TZRRrLZSi2U");
    }

    #[test]
    fn base64_roundtrip() {
        for n in 0..40usize {
            let d: Vec<u8> = (0..n).map(|i| (i * 7 + 3) as u8).collect();
            assert_eq!(base64_decode(&b64_encode(&d)).unwrap(), d);
        }
        assert_eq!(base64_decode("SGVsbG8=").unwrap(), b"Hello");
    }

    fn trade_payload(is_buy: bool) -> Vec<u8> {
        let mut p = D_TRADE.to_vec();
        p.extend_from_slice(&[1u8; 32]); // mint
        p.extend_from_slice(&5_000_000_000u64.to_le_bytes()); // sol
        p.extend_from_slice(&123_456_789u64.to_le_bytes()); // tokens
        p.push(is_buy as u8);
        p.extend_from_slice(&[2u8; 32]); // user
        p.extend_from_slice(&1_700_000_000i64.to_le_bytes());
        p.extend_from_slice(&30_000_000_000u64.to_le_bytes());
        p.extend_from_slice(&1_000_000_000u64.to_le_bytes());
        p.extend_from_slice(&1u64.to_le_bytes());
        p.extend_from_slice(&2u64.to_le_bytes());
        p.extend_from_slice(&[9u8; 80]); // хвост с новыми полями, должен игнорироваться
        p
    }

    #[test]
    fn extract_respects_program_stack() {
        let pay = trade_payload(true);
        let logs: Vec<String> = vec![
            format!("Program {} invoke [1]", PUMP_PROGRAM),
            "Program log: Instruction: Buy".into(),
            format!("Program data: {}", b64_encode(&pay)),
            "Program 11111111111111111111111111111111 invoke [2]".into(),
            "Program 11111111111111111111111111111111 success".into(),
            format!("Program {} success", PUMP_PROGRAM),
            "Program SomeOther1111111111111111111111111111111111 invoke [1]".into(),
            format!("Program data: {}", b64_encode(&pay)),
            "Program SomeOther1111111111111111111111111111111111 success".into(),
        ];
        let ev = extract_events(&logs);
        assert_eq!(ev.len(), 1);
        assert_eq!(ev[0].log_idx, 2);
        assert_eq!(ev[0].program, Program::Pump);
        assert_eq!(event_type(ev[0].program, &ev[0].payload[..8]), "trade");
    }

    #[test]
    fn nested_cpi_event_attributed_to_inner_program() {
        let pay = trade_payload(false);
        let logs: Vec<String> = vec![
            "Program Router1111111111111111111111111111111111111 invoke [1]".into(),
            format!("Program {} invoke [2]", AMM_PROGRAM),
            format!("Program data: {}", b64_encode(&pay)),
            format!("Program {} success", AMM_PROGRAM),
            "Program Router1111111111111111111111111111111111111 failed: custom".into(),
        ];
        let ev = extract_events(&logs);
        assert_eq!(ev.len(), 1);
        assert_eq!(ev[0].program, Program::Amm);
    }

    #[test]
    fn decode_trade() {
        match decode(Program::Pump, &trade_payload(true)) {
            Decoded::Trade(t) => {
                assert!(t.is_buy);
                assert_eq!(t.sol_amount, 5_000_000_000);
                assert_eq!(t.token_amount, 123_456_789);
                assert_eq!(t.timestamp, 1_700_000_000);
                assert_eq!(t.virtual_sol, 30_000_000_000);
                assert_eq!(t.mint, b58(&[1u8; 32]));
                assert_eq!(t.user, b58(&[2u8; 32]));
            }
            _ => panic!("trade не декодирован"),
        }
    }

    #[test]
    fn decode_create() {
        let mut p = D_CREATE.to_vec();
        for s in ["MyCoin", "MC", "https://x/y.json"] {
            p.extend_from_slice(&(s.len() as u32).to_le_bytes());
            p.extend_from_slice(s.as_bytes());
        }
        for k in 1..=4u8 {
            p.extend_from_slice(&[k; 32]);
        }
        p.extend_from_slice(&42i64.to_le_bytes());
        p.extend_from_slice(&[0u8; 50]);
        match decode(Program::Pump, &p) {
            Decoded::Create(c) => {
                assert_eq!(c.name, "MyCoin");
                assert_eq!(c.symbol, "MC");
                assert_eq!(c.mint, b58(&[1u8; 32]));
                assert_eq!(c.creator, b58(&[4u8; 32]));
                assert_eq!(c.timestamp, 42);
            }
            _ => panic!("create не декодирован"),
        }
    }

    #[test]
    fn truncated_payload_is_none_not_panic() {
        let p = trade_payload(true);
        for n in 0..p.len().min(120) {
            let _ = decode(Program::Pump, &p[..n]);
        }
    }
}
