import math
import time
from collections import defaultdict, deque

_services = {}
_latencies = defaultdict(lambda: deque(maxlen=100))


def record_latency(source, duration_ms):
    """Keep a bounded rolling sample of external-service latency in milliseconds."""
    try:
        value = float(duration_ms)
    except (TypeError, ValueError):
        return
    if not math.isfinite(value) or value < 0:
        return
    _latencies[str(source)].append(value)


def _percentile(values, percentile):
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, math.ceil(len(ordered) * percentile) - 1)
    return ordered[min(index, len(ordered) - 1)]


def get_latency_metrics():
    """Summarize recent p50/p95 and average latency for each source."""
    result = {}
    for source, samples in _latencies.items():
        values = list(samples)
        if not values:
            continue
        result[source] = {
            "samples": len(values),
            "last_ms": values[-1],
            "average_ms": sum(values) / len(values),
            "p50_ms": _percentile(values, 0.50),
            "p95_ms": _percentile(values, 0.95),
        }
    return result


def set_service(name, state, detail=None):
    _services[str(name)] = {
        "state": str(state),
        "detail": str(detail) if detail else "",
        "updated_at": time.monotonic(),
    }


def get_services():
    now = time.monotonic()
    result = {}
    for name, item in _services.items():
        age = max(0, int(now - item["updated_at"]))
        result[name] = {
            "state": item["state"],
            "detail": item["detail"],
            "age_seconds": age,
        }
    return result


def format_age(seconds):
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    return f"{seconds // 3600}h {(seconds % 3600) // 60}m"


def _service_line(services, key, label, missing_text=None):
    item = services.get(key)
    if not item:
        return f"🟡 {label}: {missing_text or 'aguardando primeira resposta'}"

    state = item["state"]
    detail = (item.get("detail") or "").strip()
    age = format_age(item.get("age_seconds", 0))

    if state == "ok":
        suffix = f" · {detail}" if detail else ""
        return f"🟢 {label}: OK{suffix} · {age}"
    if state == "error":
        suffix = f" · {detail}" if detail else ""
        return f"🔴 {label}: falha{suffix}"
    if state == "warning":
        suffix = f" · {detail}" if detail else ""
        return f"🟡 {label}: atenção{suffix}"
    if state == "checking":
        suffix = f" · {detail}" if detail else ""
        return f"🔄 {label}: verificando{suffix}"
    return f"⚪ {label}: {state}"


def format_status(monitor_active=True):
    """Compact, user-oriented health panel for the Telegram chat."""
    services = get_services()
    lines = []

    # Telegram is independent from the market monitor.
    listener = services.get("telegram_listener")
    sender = services.get("telegram_sender")
    if listener and listener.get("state") == "ok" and sender and sender.get("state") == "ok":
        lines.append("🟢 Telegram: comandos e envios OK")
    elif listener and listener.get("state") == "error":
        lines.append(f"🔴 Telegram: falha nos comandos · {listener.get('detail') or 'ver logs'}")
    elif sender and sender.get("state") == "error":
        lines.append(f"🔴 Telegram: falha no envio · {sender.get('detail') or 'ver logs'}")
    else:
        lines.append(_service_line(services, "telegram_listener", "Telegram", "inicializando"))

    if services.get("alert_dispatch"):
        lines.append(_service_line(services, "alert_dispatch", "Fila de alertas"))


    if monitor_active:
        lines.append(_service_line(services, "golazo_ws", "Golazo Price Feed", "conectando"))
        lines.append(_service_line(services, "golazo_rest", "Golazo orderbooks", "aguardando consulta"))
    else:
        lines.append("⏸️ Golazo REST e Price Feed: pausados com o monitor")

    odds = services.get("odds_api")
    if odds:
        lines.append(_service_line(services, "odds_api", "Odds API"))
    else:
        lines.append("🟡 Odds API: aguardando primeira consulta")

    schedule = services.get("odds_api_schedule")
    if schedule:
        lines.append(_service_line(services, "odds_api_schedule", "Próxima consulta de odds"))

    aces = services.get("acesapi_quota")
    if aces:
        lines.append(_service_line(services, "acesapi_quota", "AcesAPI / orçamento local"))

    lines.append(_service_line(services, "alert_history", "Histórico", "aguardando ciclo"))
    if services.get("golazo_account"):
        lines.append(_service_line(services, "golazo_account", "Conta Golazo"))
    return "\n".join(lines)
