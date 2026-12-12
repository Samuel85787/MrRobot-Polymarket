import asyncio
import json
import logging
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager

import aiohttp
import requests

import config

logger = logging.getLogger(__name__)
DB_PATH = os.getenv("ALERT_HISTORY_DB", "alert_history.db")
_UPSTASH_USAGE_KEY_PREFIX = "mrrobot:api-usage:"
_UPSTASH_RESERVATION_KEY_PREFIX = "mrrobot:api-reservation:"
_UPSTASH_CACHE_PREFIX = "mrrobot:acesapi-cache:"
_UPSTASH_WINDOW_SECONDS = 30 * 24 * 60 * 60

_UPSTASH_RESERVE_SCRIPT = """
local cutoff = tonumber(ARGV[1]) - tonumber(ARGV[5])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', cutoff)
local entries = redis.call('ZRANGE', KEYS[1], 0, -1)
local used = 0
for _, member in ipairs(entries) do
    used = used + (tonumber(string.match(member, ':(%d+)$')) or 0)
end
local cost = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
if used + cost > limit then
    return {0, used, #entries}
end
local member = ARGV[4] .. ':' .. cost
redis.call('ZADD', KEYS[1], tonumber(ARGV[1]), member)
redis.call('SET', KEYS[2], member, 'EX', tonumber(ARGV[5]))
redis.call('EXPIRE', KEYS[1], tonumber(ARGV[5]))
return {1, used + cost, #entries + 1}
"""

_UPSTASH_USAGE_SCRIPT = """
local cutoff = tonumber(ARGV[1]) - tonumber(ARGV[2])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', cutoff)
local entries = redis.call('ZRANGE', KEYS[1], 0, -1)
local used = 0
for _, member in ipairs(entries) do
    used = used + (tonumber(string.match(member, ':(%d+)$')) or 0)
end
return {used, #entries}
"""

_UPSTASH_REFUND_SCRIPT = """
local member = redis.call('GET', KEYS[2])
if not member then return 0 end
local removed = redis.call('ZREM', KEYS[1], member)
redis.call('DEL', KEYS[2])
return removed
"""

def _upstash_enabled():
    if getattr(config, "UPSTASH_REDIS_PARTIAL_CONFIG", False):
        raise RuntimeError("Configure UPSTASH_REDIS_REST_URL e UPSTASH_REDIS_REST_TOKEN juntos.")
    return bool(getattr(config, "UPSTASH_REDIS_CONFIGURED", False))

def _upstash_command(command):
    if not _upstash_enabled():
        raise RuntimeError("Upstash Redis não está configurado.")
    response = requests.post(
        config.UPSTASH_REDIS_REST_URL,
        headers={"Authorization": f"Bearer {config.UPSTASH_REDIS_REST_TOKEN}"},
        json=list(command), timeout=5,
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or "error" in payload:
        raise RuntimeError("Resposta inválida do Upstash.")
    return payload.get("result")

def get_api_cache(cache_key):
    if not _upstash_enabled(): return None
    value = _upstash_command(("GET", f"{_UPSTASH_CACHE_PREFIX}{cache_key}"))
    return None if value is None else json.loads(value)

def set_api_cache(cache_key, value, ttl_seconds=86400):
    if not _upstash_enabled(): return False
    encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    _upstash_command(("SET", f"{_UPSTASH_CACHE_PREFIX}{cache_key}", encoded, "EX", max(60, int(ttl_seconds))))
    return True



@contextmanager
def _connection():
    connection = sqlite3.connect(DB_PATH, timeout=10)
    connection.execute("PRAGMA busy_timeout = 10000")
    connection.row_factory = sqlite3.Row
    try:
        yield connection
        connection.commit()
    finally:
        connection.close()


def initialize():
    with _connection() as db:
        db.execute("PRAGMA journal_mode = WAL")
        db.execute("PRAGMA synchronous = NORMAL")
        db.execute("""
            CREATE TABLE IF NOT EXISTS alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at REAL NOT NULL,
                source TEXT NOT NULL,
                alert_type TEXT NOT NULL,
                market_id TEXT,
                condition_id TEXT,
                token_id TEXT,
                outcome TEXT,
                entry_price REAL,
                reference_prob REAL,
                ev_pct REAL,
                stake_usd REAL,
                details TEXT,
                resolved_at REAL,
                won INTEGER,
                next_check_at REAL,
                resolution_attempts INTEGER NOT NULL DEFAULT 0,
                settlement_value REAL,
                pnl_usd REAL,
                roi_pct REAL,
                sport TEXT
            )
        """)
        db.execute("CREATE INDEX IF NOT EXISTS idx_alerts_unresolved ON alerts(resolved_at, market_id)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_alerts_created ON alerts(created_at)")
        db.execute("""
            CREATE TABLE IF NOT EXISTS bot_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at REAL NOT NULL
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS alert_cooldowns (
                key TEXT PRIMARY KEY,
                last_triggered REAL NOT NULL
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS api_usage_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                provider TEXT NOT NULL,
                credits INTEGER NOT NULL,
                created_at REAL NOT NULL
            )
        """)
        db.execute(
            "CREATE INDEX IF NOT EXISTS idx_api_usage_provider_time "
            "ON api_usage_events(provider, created_at)"
        )
        # Migração aditiva: mantém bancos SQLite já existentes compatíveis.
        columns = {row["name"] for row in db.execute("PRAGMA table_info(alerts)")}
        if "next_check_at" not in columns:
            db.execute("ALTER TABLE alerts ADD COLUMN next_check_at REAL")
        if "resolution_attempts" not in columns:
            db.execute(
                "ALTER TABLE alerts ADD COLUMN resolution_attempts INTEGER NOT NULL DEFAULT 0"
            )
        if "settlement_value" not in columns:
            db.execute("ALTER TABLE alerts ADD COLUMN settlement_value REAL")
        if "pnl_usd" not in columns:
            db.execute("ALTER TABLE alerts ADD COLUMN pnl_usd REAL")
        if "roi_pct" not in columns:
            db.execute("ALTER TABLE alerts ADD COLUMN roi_pct REAL")
        if "sport" not in columns:
            db.execute("ALTER TABLE alerts ADD COLUMN sport TEXT")
        # Criar o índice depois das migrações permite abrir bancos SQLite antigos.
        db.execute(
            "CREATE INDEX IF NOT EXISTS idx_alerts_resolution_due "
            "ON alerts(resolved_at, next_check_at, market_id)"
        )


def get_state(key, default=None):
    """Read a small durable bot setting/state value from the history database."""
    try:
        with _connection() as db:
            row = db.execute(
                "SELECT value FROM bot_state WHERE key = ?", (str(key),)
            ).fetchone()
        return row["value"] if row else default
    except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
        logger.warning("Não foi possível ler o estado %s: %s", key, type(exc).__name__)
        return default


def set_state(key, value):
    """Persist a small bot state value; returns False when storage is unavailable."""
    try:
        with _connection() as db:
            db.execute(
                """INSERT INTO bot_state(key, value, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET
                     value = excluded.value, updated_at = excluded.updated_at""",
                (str(key), str(value), time.time()),
            )
        return True
    except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
        logger.warning("Não foi possível salvar o estado %s: %s", key, type(exc).__name__)
        return False


def reserve_api_credits(provider, cost, monthly_budget, reserve=0, now=None):
    """Reserve a rolling 30-day API budget locally or in Upstash Redis."""
    timestamp = float(time.time() if now is None else now)
    credits = max(0, int(cost))
    budget = max(1, int(monthly_budget))
    protected = max(0, int(reserve))
    limit = max(0, budget - protected)
    try:
        if _upstash_enabled():
            reservation_id = uuid.uuid4().hex
            result = _upstash_command((
                "EVAL", _UPSTASH_RESERVE_SCRIPT, 2,
                f"{_UPSTASH_USAGE_KEY_PREFIX}{provider}",
                f"{_UPSTASH_RESERVATION_KEY_PREFIX}{reservation_id}",
                timestamp, credits, limit, reservation_id, _UPSTASH_WINDOW_SECONDS,
            ))
            if not isinstance(result, list) or len(result) < 2:
                raise RuntimeError("Resposta inválida ao reservar créditos no Upstash.")
            allowed, used = bool(int(result[0])), int(result[1])
            return {"allowed": allowed, "used": used, "budget": budget,
                    "reserve": protected, "remaining": max(0, budget - used),
                    "available": max(0, limit - used),
                    "reservation_id": f"redis:{reservation_id}" if allowed else None}
    except Exception as exc:
        logger.warning("Contador Upstash indisponível; consulta bloqueada: %s", type(exc).__name__)
        return {"allowed": False, "used": None, "budget": budget,
                "reserve": protected, "remaining": None, "available": None,
                "reservation_id": None}
    cutoff = timestamp - _UPSTASH_WINDOW_SECONDS
    try:
        with _connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT COALESCE(SUM(credits), 0) AS used FROM api_usage_events "
                "WHERE provider = ? AND created_at >= ?", (str(provider), cutoff)
            ).fetchone()
            used = int(row["used"] or 0)
            if used + credits > limit:
                return {"allowed": False, "used": used, "budget": budget,
                        "reserve": protected, "remaining": max(0, budget - used),
                        "available": max(0, limit - used), "reservation_id": None}
            cursor = db.execute(
                "INSERT INTO api_usage_events(provider, credits, created_at) VALUES (?, ?, ?)",
                (str(provider), credits, timestamp)
            )
            used += credits
            return {"allowed": True, "used": used, "budget": budget,
                    "reserve": protected, "remaining": max(0, budget - used),
                    "available": max(0, limit - used), "reservation_id": cursor.lastrowid}
    except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
        logger.warning("Orçamento local da API %s indisponível: %s", provider, type(exc).__name__)
        return {"allowed": False, "used": None, "budget": budget,
                "reserve": protected, "remaining": None, "available": None,
                "reservation_id": None}

def refund_api_credits(reservation_id):
    if reservation_id is None: return False
    if isinstance(reservation_id, str) and reservation_id.startswith("redis:"):
        try:
            reservation = reservation_id.split(":", 1)[1]
            result = _upstash_command((
                "EVAL", _UPSTASH_REFUND_SCRIPT, 2,
                f"{_UPSTASH_USAGE_KEY_PREFIX}acesapi",
                f"{_UPSTASH_RESERVATION_KEY_PREFIX}{reservation}",
            ))
            return bool(int(result or 0))
        except Exception as exc:
            logger.warning("Não foi possível estornar reserva Upstash: %s", type(exc).__name__)
            return False
    try:
        with _connection() as db:
            cursor = db.execute("DELETE FROM api_usage_events WHERE id = ?", (int(reservation_id),))
        return cursor.rowcount > 0
    except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
        logger.warning("Não foi possível ajustar o orçamento local da API: %s", type(exc).__name__)
        return False

def get_api_usage(provider, monthly_budget, reserve=0, now=None):
    timestamp = float(time.time() if now is None else now)
    cutoff = timestamp - _UPSTASH_WINDOW_SECONDS
    budget = max(1, int(monthly_budget))
    protected = max(0, int(reserve))
    try:
        if _upstash_enabled():
            result = _upstash_command((
                "EVAL", _UPSTASH_USAGE_SCRIPT, 1,
                f"{_UPSTASH_USAGE_KEY_PREFIX}{provider}", timestamp, _UPSTASH_WINDOW_SECONDS,
            ))
            if not isinstance(result, list) or len(result) < 2:
                raise RuntimeError("Resposta inválida ao consultar consumo no Upstash.")
            used, requests_count = int(result[0]), int(result[1])
        else:
            with _connection() as db:
                row = db.execute(
                    "SELECT COALESCE(SUM(credits), 0) AS used, COUNT(*) AS requests "
                    "FROM api_usage_events WHERE provider = ? AND created_at >= ?",
                    (str(provider), cutoff)
                ).fetchone()
            used, requests_count = int(row["used"] or 0), int(row["requests"] or 0)
        return {"provider": str(provider), "used": used, "requests": requests_count,
                "budget": budget, "reserve": protected, "remaining": max(0, budget - used),
                "available": max(0, budget - protected - used),
                "paused": used >= max(0, budget - protected), "window_days": 30}
    except Exception as exc:
        logger.warning("Não foi possível ler o orçamento API %s: %s", provider, type(exc).__name__)
        return {"provider": str(provider), "used": None, "requests": None,
                "budget": budget, "reserve": protected, "remaining": None,
                "available": None, "paused": True, "window_days": 30}

def release_cooldown(key):
    """Release an alert cooldown after delivery fails so the signal can retry."""
    try:
        with _connection() as db:
            cursor = db.execute(
                "DELETE FROM alert_cooldowns WHERE key = ?", (str(key),)
            )
        return cursor.rowcount > 0
    except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
        logger.warning("Não foi possível liberar cooldown %s: %s", key, type(exc).__name__)
        return False


def claim_cooldown(key, cooldown_seconds, now=None):
    """Atomically reserve an alert cooldown across monitor instances.

    Returns True when the alert may proceed, False while its cooldown is active,
    and None when persistent storage is unavailable (caller may use a local fallback).
    """
    try:
        timestamp = float(time.time() if now is None else now)
        cooldown = max(0.0, float(cooldown_seconds))
        with _connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT last_triggered FROM alert_cooldowns WHERE key = ?",
                (str(key),),
            ).fetchone()
            if row is not None and timestamp - float(row["last_triggered"]) < cooldown:
                return False
            db.execute(
                """INSERT INTO alert_cooldowns(key, last_triggered) VALUES (?, ?)
                   ON CONFLICT(key) DO UPDATE SET last_triggered = excluded.last_triggered""",
                (str(key), timestamp),
            )
        return True
    except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
        logger.warning("Não foi possível reservar cooldown %s: %s", key, type(exc).__name__)
        return None


def record_alert(source, alert_type, market, token_id=None, outcome=None,
                 entry_price=None, reference_prob=None, ev_pct=None,
                 stake_usd=None, details=None):
    market = market or {}
    try:
        with _connection() as db:
            db.execute("""
                INSERT INTO alerts (
                    created_at, source, alert_type, market_id, condition_id,
                    token_id, outcome, entry_price, reference_prob, ev_pct,
                    stake_usd, details, sport
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                time.time(), str(source), str(alert_type),
                str(market.get("id") or "") or None,
                str(market.get("conditionId") or "") or None,
                str(token_id or "") or None, str(outcome or "") or None,
                _finite_or_none(entry_price), _finite_or_none(reference_prob),
                _finite_or_none(ev_pct), _finite_or_none(stake_usd),
                json.dumps(details or {}, ensure_ascii=False, default=str),
                str(market.get("_sport") or (market.get("sport") or "")) or None,
            ))
        return True
    except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
        logger.warning("Não foi possível registrar alerta: %s", type(exc).__name__)
        return False


def _finite_or_none(value):
    if value is None:
        return None
    try:
        number = float(value)
        return number if number == number and abs(number) != float("inf") else None
    except (TypeError, ValueError):
        return None


def simulated_result(alert_type, entry_price, stake_usd, details, outcome):
    """Retorno hipotético com liquidação binária ou parcial (ex.: empate 50/50)."""
    if str(alert_type).strip().lower() not in {"ev líquido", "odds value"}:
        return None, None
    price = _finite_or_none(entry_price)
    stake = _finite_or_none(stake_usd)
    if price is None or stake is None or not 0 < price < 1 or stake <= 0:
        return None, None
    if isinstance(outcome, bool):
        payout_value = 1.0 if outcome else 0.0
    else:
        payout_value = _finite_or_none(outcome)
    if payout_value is None or not 0 <= payout_value <= 1:
        return None, None
    if not isinstance(details, dict):
        try:
            details = json.loads(details or "{}")
        except (TypeError, ValueError):
            details = {}
    gross_shares = _finite_or_none(details.get("gross_shares"))
    net_shares = _finite_or_none(details.get("net_shares"))
    if gross_shares is None:
        gross_shares = stake / price
    if net_shares is None:
        fee_usd = _finite_or_none(details.get("fee_usd")) or 0.0
        net_shares = max(0.0, gross_shares - fee_usd / price)
    pnl = net_shares * payout_value - stake
    return pnl, pnl / stake * 100

def get_metrics():
    with _connection() as db:
        total = db.execute("SELECT COUNT(*) FROM alerts").fetchone()[0]
        pending = db.execute(
            "SELECT COUNT(*) FROM alerts WHERE token_id IS NOT NULL AND resolved_at IS NULL"
        ).fetchone()[0]
        settled = db.execute(
            "SELECT COUNT(*) FROM alerts WHERE resolved_at IS NOT NULL"
        ).fetchone()[0]
        draws = db.execute(
            "SELECT COUNT(*) FROM alerts WHERE resolved_at IS NOT NULL AND won IS NULL"
        ).fetchone()[0]
        wins = db.execute("SELECT COUNT(*) FROM alerts WHERE won = 1").fetchone()[0]
        losses = db.execute("SELECT COUNT(*) FROM alerts WHERE won = 0").fetchone()[0]
        odds_counts = db.execute("""
            SELECT SUM(CASE WHEN won IS NOT NULL THEN 1 ELSE 0 END) AS decisive,
                   SUM(CASE WHEN resolved_at IS NOT NULL AND won IS NULL THEN 1 ELSE 0 END) AS draws,
                   SUM(CASE WHEN won = 1 THEN 1 ELSE 0 END) AS wins,
                   SUM(CASE WHEN won = 0 THEN 1 ELSE 0 END) AS losses
            FROM alerts WHERE source IN ('odds_value', 'golazo_odds_value')
        """).fetchone()
        avg_ev = db.execute(
            "SELECT AVG(ev_pct) FROM alerts WHERE ev_pct IS NOT NULL"
        ).fetchone()[0]
        pnl = db.execute(
            "SELECT COUNT(*) AS samples, SUM(pnl_usd) AS pnl_usd, AVG(roi_pct) AS avg_roi_pct "
            "FROM alerts WHERE pnl_usd IS NOT NULL"
        ).fetchone()
        calibration = db.execute("""
            SELECT COUNT(*) AS samples,
                   AVG((reference_prob - won) * (reference_prob - won)) AS brier_score,
                   AVG(ABS(reference_prob - won)) AS mean_abs_error
            FROM alerts
            WHERE source = 'odds_value' AND won IS NOT NULL
              AND reference_prob > 0 AND reference_prob < 1
        """).fetchone()
        calibration_bins = db.execute("""
            SELECT CASE
                     WHEN reference_prob < 0.50 THEN '<50%'
                     WHEN reference_prob < 0.60 THEN '50–59%'
                     WHEN reference_prob < 0.70 THEN '60–69%'
                     WHEN reference_prob < 0.80 THEN '70–79%'
                     ELSE '80%+'
                   END AS probability_band,
                   COUNT(*) AS samples, AVG(reference_prob) AS predicted,
                   AVG(won) AS observed
            FROM alerts
            WHERE source = 'odds_value' AND won IS NOT NULL
              AND reference_prob > 0 AND reference_prob < 1
            GROUP BY probability_band ORDER BY MIN(reference_prob)
        """).fetchall()
        by_sport = db.execute("""
            SELECT COALESCE(sport, 'Não identificado') AS sport,
                   COUNT(*) AS total,
                   SUM(CASE WHEN won = 1 THEN 1 ELSE 0 END) AS wins,
                   SUM(CASE WHEN won = 0 THEN 1 ELSE 0 END) AS losses,
                   SUM(CASE WHEN resolved_at IS NOT NULL AND won IS NULL THEN 1 ELSE 0 END) AS draws,
                   COUNT(pnl_usd) AS pnl_samples, SUM(pnl_usd) AS pnl_usd,
                   AVG(roi_pct) AS avg_roi_pct
            FROM alerts WHERE source = 'odds_value'
            GROUP BY sport ORDER BY total DESC
        """).fetchall()
        by_type = db.execute("""
            SELECT alert_type, COUNT(*) AS total,
                   SUM(CASE WHEN won = 1 THEN 1 ELSE 0 END) AS wins,
                   SUM(CASE WHEN won = 0 THEN 1 ELSE 0 END) AS losses,
                   SUM(CASE WHEN resolved_at IS NOT NULL AND won IS NULL THEN 1 ELSE 0 END) AS draws,
                   COUNT(pnl_usd) AS pnl_samples, SUM(pnl_usd) AS pnl_usd,
                   AVG(roi_pct) AS avg_roi_pct
            FROM alerts GROUP BY alert_type ORDER BY total DESC
        """).fetchall()
    return {
        "total": total, "pending": pending, "settled": settled,
        "wins": wins, "losses": losses, "draws": draws,
        "win_rate": (wins / (wins + losses) * 100) if (wins + losses) else None,
        "odds_settled": odds_counts["decisive"] or 0,
        "odds_draws": odds_counts["draws"] or 0,
        "odds_wins": odds_counts["wins"] or 0,
        "odds_losses": odds_counts["losses"] or 0,
        "odds_win_rate": ((odds_counts["wins"] or 0) / odds_counts["decisive"] * 100)
                         if odds_counts["decisive"] else None,
        "avg_ev": avg_ev,
        "pnl_samples": pnl["samples"],
        "simulated_pnl_usd": pnl["pnl_usd"],
        "avg_roi_pct": pnl["avg_roi_pct"],
        "calibration": dict(calibration),
        "calibration_bins": [dict(row) for row in calibration_bins],
        "by_sport": [dict(row) for row in by_sport],
        "by_type": [dict(row) for row in by_type],
    }


def get_sport_metrics(sport):
    with _connection() as db:
        row = db.execute("""
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN won = 1 THEN 1 ELSE 0 END) AS wins,
                   SUM(CASE WHEN won = 0 THEN 1 ELSE 0 END) AS losses,
                   SUM(CASE WHEN resolved_at IS NOT NULL AND won IS NULL THEN 1 ELSE 0 END) AS draws,
                   COUNT(pnl_usd) AS pnl_samples, SUM(pnl_usd) AS pnl_usd,
                   AVG(roi_pct) AS avg_roi_pct, AVG(ev_pct) AS avg_ev
            FROM alerts
            WHERE source IN ('odds_value', 'golazo_odds_value') AND LOWER(COALESCE(sport, '')) = LOWER(?)
        """, (str(sport).strip(),)).fetchone()
    return dict(row)


def replay_backtest(stake_usd=100.0, min_ev_pct=None, sport=None):
    """Reproduz alertas Odds Value encerrados, inclusive liquidações parciais."""
    stake = _finite_or_none(stake_usd)
    if stake is None or stake <= 0:
        raise ValueError("stake_usd deve ser positivo")
    clauses = [
        "source = 'odds_value'",
        "resolved_at IS NOT NULL",
        "(settlement_value IS NOT NULL OR won IS NOT NULL)",
        "entry_price IS NOT NULL",
    ]
    params = []
    if min_ev_pct is not None:
        threshold = _finite_or_none(min_ev_pct)
        if threshold is None:
            raise ValueError("min_ev_pct inválido")
        clauses.append("ev_pct >= ?")
        params.append(threshold)
    if sport:
        clauses.append("LOWER(COALESCE(sport, '')) = LOWER(?)")
        params.append(str(sport).strip())
    with _connection() as db:
        rows = db.execute(
            "SELECT alert_type, entry_price, stake_usd, details, won, settlement_value, ev_pct, sport "
            "FROM alerts WHERE " + " AND ".join(clauses) + " ORDER BY created_at ASC",
            params,
        ).fetchall()
    results = []
    for row in rows:
        historical_stake = _finite_or_none(row["stake_usd"])
        if not historical_stake or historical_stake <= 0:
            continue
        outcome_value = row["settlement_value"]
        if outcome_value is None:
            outcome_value = bool(row["won"])
        pnl, roi = simulated_result(
            row["alert_type"], row["entry_price"], historical_stake,
            row["details"], outcome_value,
        )
        if roi is None:
            continue
        results.append({
            "sport": row["sport"] or "Não identificado",
            "won": True if outcome_value is True or outcome_value == 1 else (False if outcome_value is False or outcome_value == 0 else None),
            "ev_pct": row["ev_pct"],
            "roi_pct": roi,
            "pnl_usd": stake * roi / 100.0,
        })
    cumulative = peak = max_drawdown = 0.0
    for item in results:
        cumulative += item["pnl_usd"]
        peak = max(peak, cumulative)
        max_drawdown = max(max_drawdown, peak - cumulative)
    wins = sum(1 for item in results if item["won"] is True)
    losses = sum(1 for item in results if item["won"] is False)
    draws = sum(1 for item in results if item["won"] is None)
    return {
        "samples": len(results), "wins": wins, "losses": losses, "draws": draws,
        "win_rate": wins / (wins + losses) * 100 if (wins + losses) else None,
        "total_pnl_usd": sum(item["pnl_usd"] for item in results) if results else None,
        "avg_roi_pct": sum(item["roi_pct"] for item in results) / len(results) if results else None,
        "max_drawdown_usd": max_drawdown if results else None,
        "by_sport": {
            name: {
                "samples": sum(1 for item in results if item["sport"] == name),
                "draws": sum(1 for item in results if item["sport"] == name and item["won"] is None),
                "pnl_usd": sum(item["pnl_usd"] for item in results if item["sport"] == name),
            }
            for name in sorted({item["sport"] for item in results})
        },
        "assumptions": "Replay de alertas Odds Value armazenados; inclui liquidações parciais conhecidas, mas não sinais não registrados nem execução real.",
    }

def get_extreme_alerts(limit=5, best=True):
    direction = "DESC" if best else "ASC"
    with _connection() as db:
        rows = db.execute(f"""
            SELECT created_at, sport, outcome, entry_price, reference_prob,
                   ev_pct, won, pnl_usd, roi_pct
            FROM alerts
            WHERE source IN ('odds_value', 'golazo_odds_value') AND ev_pct IS NOT NULL
            ORDER BY ev_pct {direction}, created_at DESC LIMIT ?
        """, (max(1, min(int(limit), 20)),)).fetchall()
    return [dict(row) for row in rows]



def get_period_metrics(hours=24):
    """Resumo dos alertas recentes; P&L é apenas hipotético para Odds Value."""
    periodo = _finite_or_none(hours)
    if periodo is None or periodo <= 0:
        raise ValueError("hours deve ser positivo")
    periodo = min(periodo, 24 * 365)
    cutoff = time.time() - periodo * 3600

    with _connection() as db:
        total = db.execute(
            "SELECT COUNT(*) FROM alerts WHERE created_at >= ?", (cutoff,)
        ).fetchone()[0]
        by_source = db.execute(
            "SELECT source, COUNT(*) AS total FROM alerts "
            "WHERE created_at >= ? GROUP BY source", (cutoff,)
        ).fetchall()
        odds = db.execute("""
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN source = 'odds_value' AND token_id IS NOT NULL AND resolved_at IS NULL THEN 1 ELSE 0 END) AS pending,
                   SUM(CASE WHEN source = 'golazo_odds_value' THEN 1 ELSE 0 END) AS golazo_odds_pending,
                   SUM(CASE WHEN source = 'odds_value' AND won = 1 THEN 1 ELSE 0 END) AS wins,
                   SUM(CASE WHEN source = 'odds_value' AND won = 0 THEN 1 ELSE 0 END) AS losses,
                   SUM(CASE WHEN source = 'odds_value' AND resolved_at IS NOT NULL AND won IS NULL THEN 1 ELSE 0 END) AS draws,
                   SUM(CASE WHEN source = 'odds_value' AND pnl_usd IS NOT NULL THEN 1 ELSE 0 END) AS pnl_samples,
                   SUM(CASE WHEN source = 'odds_value' THEN pnl_usd ELSE NULL END) AS simulated_pnl_usd,
                   AVG(CASE WHEN source = 'odds_value' THEN roi_pct ELSE NULL END) AS avg_roi_pct,
                   AVG(ev_pct) AS avg_ev_pct
            FROM alerts
            WHERE source IN ('odds_value', 'golazo_odds_value') AND created_at >= ?
        """, (cutoff,)).fetchone()

    counts = {row["source"]: row["total"] for row in by_source}
    return {
        "hours": periodo,
        "total": total,
        "whale_alerts": counts.get("whale", 0) + counts.get("golazo_large_order", 0),
        "spike_alerts": counts.get("price_spike", 0) + counts.get("golazo_price_move", 0),
        "odds_alerts": odds["total"] or 0,
        "odds_pending": odds["pending"] or 0,
        "golazo_odds_pending": odds["golazo_odds_pending"] or 0,
        "odds_wins": odds["wins"] or 0,
        "odds_losses": odds["losses"] or 0,
        "odds_draws": odds["draws"] or 0,
        "pnl_samples": odds["pnl_samples"] or 0,
        "simulated_pnl_usd": odds["simulated_pnl_usd"],
        "avg_roi_pct": odds["avg_roi_pct"],
        "avg_ev_pct": odds["avg_ev_pct"],
    }


def get_sport_ranking(days=30, min_samples=3):
    """Ranking por ROI simulado dos Odds Value encerrados; não inclui lucro real."""
    periodo = _finite_or_none(days)
    if periodo is None or periodo <= 0:
        raise ValueError("days deve ser positivo")
    periodo = min(periodo, 3650)
    minimo = max(1, min(int(min_samples), 100))
    cutoff = time.time() - periodo * 86400

    with _connection() as db:
        rows = db.execute("""
            SELECT COALESCE(sport, 'Não identificado') AS sport,
                   COUNT(pnl_usd) AS samples,
                   SUM(CASE WHEN won = 1 THEN 1 ELSE 0 END) AS wins,
                   SUM(CASE WHEN won = 0 THEN 1 ELSE 0 END) AS losses,
                   SUM(CASE WHEN resolved_at IS NOT NULL AND won IS NULL THEN 1 ELSE 0 END) AS draws,
                   SUM(pnl_usd) AS simulated_pnl_usd,
                   AVG(roi_pct) AS avg_roi_pct,
                   AVG(ev_pct) AS avg_ev_pct
            FROM alerts
            WHERE source = 'odds_value'
              AND created_at >= ?
              AND pnl_usd IS NOT NULL
            GROUP BY sport
            HAVING COUNT(pnl_usd) >= ?
            ORDER BY avg_roi_pct DESC, samples DESC
        """, (cutoff, minimo)).fetchall()

    ranking = []
    for row in rows:
        item = dict(row)
        resolvidos = (item["wins"] or 0) + (item["losses"] or 0)
        item["draws"] = item["draws"] or 0
        item["win_rate"] = (
            (item["wins"] or 0) / resolvidos * 100 if resolvidos else None
        )
        ranking.append(item)
    return ranking



RESOLUTION_RETRY_DELAYS_SECONDS = (300, 900, 1800, 3600, 7200, 21600)
RESOLUTION_MAX_CONCURRENT_REQUESTS = 5


def _resolution_retry_delay(attempts):
    """Backoff progressivo para não consultar repetidamente mercados ainda abertos."""
    index = max(0, min(int(attempts) - 1, len(RESOLUTION_RETRY_DELAYS_SECONDS) - 1))
    return RESOLUTION_RETRY_DELAYS_SECONDS[index]


def _schedule_resolution_retry(rows, retry_after=None, now=None):
    timestamp = float(time.time() if now is None else now)
    updates = []
    for row in rows:
        attempts = int(row["resolution_attempts"] or 0) + 1
        delay = _resolution_retry_delay(attempts)
        if retry_after is not None:
            try:
                provider_delay = float(retry_after)
                if provider_delay > 0:
                    delay = min(max(delay, provider_delay), RESOLUTION_RETRY_DELAYS_SECONDS[-1])
            except (TypeError, ValueError):
                pass
        updates.append((timestamp + delay, row["id"]))
    if not updates:
        return
    with _connection() as db:
        db.executemany(
            """UPDATE alerts
               SET next_check_at = ?, resolution_attempts = resolution_attempts + 1
               WHERE id = ? AND resolved_at IS NULL""",
            updates,
        )


def _json_list(value):
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, list) else []
        except (TypeError, ValueError):
            return []
    return []


async def update_resolutions(limit=100):
    """Atualiza alertas encerrados com backoff e uma consulta por mercado único."""
    try:
        batch_limit = max(1, min(int(limit), 500))
    except (TypeError, ValueError):
        batch_limit = 100

    now = time.time()
    with _connection() as db:
        rows = db.execute("""
            SELECT id, market_id, token_id, alert_type, entry_price, stake_usd,
                   details, resolution_attempts
            FROM alerts
            WHERE token_id IS NOT NULL
              AND resolved_at IS NULL
              AND market_id IS NOT NULL
              AND COALESCE(next_check_at, 0) <= ?
            ORDER BY COALESCE(next_check_at, created_at) ASC, created_at ASC
            LIMIT ?
        """, (now, batch_limit)).fetchall()

    if not rows:
        return 0

    # Um mercado pode ter vários alertas/tokens. Baixamos o resultado uma só vez.
    grouped = {}
    for row in rows:
        grouped.setdefault(str(row["market_id"]), []).append(row)

    timeout = aiohttp.ClientTimeout(total=20, connect=8)
    semaphore = asyncio.Semaphore(RESOLUTION_MAX_CONCURRENT_REQUESTS)

    async def fetch_market(session, market_id, market_rows):
        async with semaphore:
            try:
                url = f"{config.GAMMA_BASE_URL}/markets/{market_id}"
                async with session.get(url) as response:
                    if response.status != 200:
                        retry_after = getattr(response, "headers", {}).get("Retry-After")
                        return market_id, market_rows, response.status, None, retry_after
                    payload = await response.json()
                    if not isinstance(payload, dict):
                        return market_id, market_rows, response.status, None, None
                    return market_id, market_rows, response.status, payload, None
            except asyncio.CancelledError:
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, TypeError, OSError) as exc:
                logger.warning(
                    "Falha ao consultar mercado %s para resolução: %s",
                    market_id, type(exc).__name__,
                )
                return market_id, market_rows, None, None, None

    resolved = 0
    async with aiohttp.ClientSession(timeout=timeout) as session:
        fetched = await asyncio.gather(*(
            fetch_market(session, market_id, market_rows)
            for market_id, market_rows in grouped.items()
        ))

    for market_id, market_rows, status, market, retry_after in fetched:
        if status != 200 or not isinstance(market, dict):
            _schedule_resolution_retry(market_rows, retry_after=retry_after)
            continue

        closed_value = market.get("closed")
        closed = (
            closed_value is True
            or str(closed_value).strip().lower() in {"true", "1", "yes"}
        )
        if not closed:
            _schedule_resolution_retry(market_rows)
            continue

        tokens = [str(token) for token in _json_list(market.get("clobTokenIds"))]
        prices = _json_list(market.get("outcomePrices"))
        unresolved = []

        for row in market_rows:
            try:
                index = tokens.index(str(row["token_id"]))
                final_price = _finite_or_none(prices[index])
            except (ValueError, TypeError, IndexError, KeyError):
                unresolved.append(row)
                continue

            if final_price is None or not 0 <= final_price <= 1:
                unresolved.append(row)
                continue

            # Só aceita liquidação final binária ou empate/void 50/50 conhecido.
            if final_price >= 0.99:
                settlement_value, won = 1.0, 1
            elif final_price <= 0.01:
                settlement_value, won = 0.0, 0
            elif 0.49 <= final_price <= 0.51:
                settlement_value, won = 0.5, None
            else:
                unresolved.append(row)
                continue

            pnl, roi = simulated_result(
                row["alert_type"], row["entry_price"], row["stake_usd"],
                row["details"], settlement_value,
            )
            with _connection() as db:
                cursor = db.execute(
                    """UPDATE alerts
                       SET resolved_at = ?, won = ?, settlement_value = ?,
                           pnl_usd = ?, roi_pct = ?, next_check_at = NULL
                       WHERE id = ? AND resolved_at IS NULL""",
                    (time.time(), won, settlement_value, pnl, roi, row["id"]),
                )
                resolved += cursor.rowcount

        if unresolved:
            _schedule_resolution_retry(unresolved)

    return resolved
