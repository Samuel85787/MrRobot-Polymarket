"""REST adapter for the Golazo44 / 4casters exchange API.

The exchange exposes American odds and resting offers, not Polymarket binary
contract prices. This module keeps the provider-specific parsing in one place.
"""
import asyncio
import logging
import re
import time
from collections import defaultdict

import aiohttp

import config
from health_status import record_latency, set_service

logger = logging.getLogger(__name__)

_session = None
_profile = None
_profile_checked_at = 0.0
_last_leagues = []


class GolazoAPIError(RuntimeError):
    """Sanitized provider error; never contains request credentials."""


def american_odds_to_decimal(value):
    """Convert American odds to decimal odds."""
    odds = float(value)
    if not odds or not (-100000 <= odds <= 100000):
        raise ValueError("Odd americana inválida.")
    return 1.0 + (odds / 100.0 if odds > 0 else 100.0 / abs(odds))


def american_odds_to_probability(value):
    """Return the raw implied probability from American odds (no-vig not applied)."""
    return 1.0 / american_odds_to_decimal(value)


def format_american_odds(value):
    number = float(value)
    return f"+{number:.0f}" if number > 0 else f"{number:.0f}"


def _normalizar_texto(value):
    return re.sub(r"[^A-Z0-9]+", "", str(value or "").upper())


def classificar_esporte(league, sport=""):
    """Map an exchange league/game to the categories used by this bot."""
    league_key = _normalizar_texto(league)
    sport_key = _normalizar_texto(sport)
    if any(marker in league_key for marker in ("CHAMPIONSHIPWINNER", "SEASONWINNER", "OUTRIGHT", "FUTURE")):
        return None
    if "NBA" in league_key:
        return "NBA"
    if "NFL" in league_key:
        return "NFL"
    if "ATP" in league_key:
        return "Tênis ATP"
    if "WTA" in league_key:
        return "Tênis WTA"
    if any(term in league_key for term in ("COUNTERSTRIKE", "CSGO", "CS2")):
        return "CS2"
    if "VALORANT" in league_key or "VCT" in league_key:
        return "VALORANT"
    return None


async def _get_session():
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=25, connect=10)
        )
    return _session


async def fechar_sessao():
    global _session
    if _session is not None and not _session.closed:
        await _session.close()
    _session = None


def _extract_data(payload):
    if not isinstance(payload, dict):
        raise GolazoAPIError("Resposta JSON inválida da Golazo.")
    if payload.get("error"):
        error = payload.get("error")
        if isinstance(error, dict):
            error = error.get("message") or error.get("code") or "erro da API"
        raise GolazoAPIError(str(error)[:180])
    data = payload.get("data", payload)
    if not isinstance(data, dict):
        raise GolazoAPIError("Envelope de dados inválido da Golazo.")
    return data


async def _get_json(path, params=None):
    if not config.GOLAZO_API_KEY:
        raise GolazoAPIError("Configure GOLAZO_API_KEY no ambiente do bot.")

    session = await _get_session()
    url = config.GOLAZO_API_BASE_URL.rstrip("/") + path
    headers = {"Authorization": f"Bearer {config.GOLAZO_API_KEY}"}
    for attempt in range(5):
        started = time.monotonic()
        try:
            async with session.get(url, params=params, headers=headers) as response:
                if response.status == 200:
                    payload = await response.json(content_type=None)
                    record_latency("golazo_rest", (time.monotonic() - started) * 1000)
                    return _extract_data(payload)

                retryable = response.status == 429 or 500 <= response.status < 600
                if not retryable or attempt == 4:
                    record_latency("golazo_rest", (time.monotonic() - started) * 1000)
                    if response.status in (401, 403):
                        raise GolazoAPIError(
                            f"HTTP {response.status}: credencial recusada ou IP não autorizado."
                        )
                    raise GolazoAPIError(f"HTTP {response.status} na API Golazo.")

                retry_after = response.headers.get("Retry-After")
                try:
                    delay = min(30.0, max(0.0, float(retry_after))) if retry_after else 2 ** attempt
                except (TypeError, ValueError):
                    delay = 2 ** attempt
        except asyncio.CancelledError:
            raise
        except GolazoAPIError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            record_latency("golazo_rest", (time.monotonic() - started) * 1000)
            if attempt == 4:
                raise GolazoAPIError(f"Falha de conexão: {type(exc).__name__}") from None
            delay = 2 ** attempt

        await asyncio.sleep(delay)

    raise GolazoAPIError("Falha após novas tentativas na API Golazo.")


def _league_overrides():
    """Optional syntax: NBA,NFL,ATP:Tênis ATP,WTA:Tênis WTA,CS2:CS2."""
    raw = str(getattr(config, "GOLAZO_LEAGUES", "") or "").strip()
    if not raw:
        return []
    result = []
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        if ":" in item:
            league, category = (part.strip() for part in item.split(":", 1))
        else:
            league, category = item, classificar_esporte(item)
        if league:
            result.append((league, category or "Outros"))
    return result


async def get_available_leagues():
    """Return only leagues that match configured bot sports, unless explicitly overridden."""
    overrides = _league_overrides()
    if overrides:
        return overrides

    payload = await _get_json("/exchange/getLeagues")
    leagues = payload.get("availableLeagues") or []
    if not isinstance(leagues, list):
        raise GolazoAPIError("Campo availableLeagues ausente na resposta.")
    selected = []
    for league in leagues:
        code = str(league or "").strip()
        category = classificar_esporte(code)
        if code and category:
            selected.append((code, category))
    return selected


def _participant_maps(game):
    by_id = {}
    by_role = {}
    for participant in game.get("participants") or []:
        if not isinstance(participant, dict):
            continue
        pid = str(participant.get("id") or participant.get("participantID") or "")
        if pid:
            by_id[pid] = participant
        role = str(participant.get("homeAway") or "").lower()
        if role in {"home", "away"}:
            by_role[role] = participant
    return by_id, by_role


def _canonical_market_type(market_type, spread=None, total=None):
    """Normalize REST and Price Feed type labels to the same market family."""
    normalized = str(market_type or "").strip().lower()
    if normalized == "moneyline" and spread is not None:
        return "spread"
    if normalized == "moneyline" and total is not None:
        return "total"
    return normalized


def _runner_key(game_id, order, field_hint=None):
    """Stable identity across REST snapshots and stream updates."""
    market_type = _canonical_market_type(
        order.get("type"), order.get("spread"), order.get("total")
    )
    participant_id = str(order.get("participantID") or "")
    market = str(order.get("market") or "")
    side = str(order.get("side") or "").lower()
    ou = str(order.get("OU") or "").lower()
    spread = str(order.get("spread") if order.get("spread") is not None else "")
    total = str(order.get("total") if order.get("total") is not None else "")

    if market_type == "moneyline1x2":
        # For 1X2, the outcome is market + side (yes/no), not participantID.
        return "|".join((str(game_id or ""), market_type, market or participant_id, side))
    if market_type == "total" or ou in {"over", "under"}:
        # Price Feed uses side=over/under; REST may put yes/no there and
        # carry the outcome in OU. OU is the canonical outcome identifier.
        outcome = ou if ou in {"over", "under"} else (
            side if side in {"over", "under"} else str(field_hint or "")
        )
        return "|".join((str(game_id or ""), "total", market, outcome, total))
    if participant_id:
        # YES and NO are distinct offers on the same participant outcome.
        outcome_side = side if side in {"yes", "no"} else side
        return "|".join((
            str(game_id or ""), market_type, participant_id,
            outcome_side, spread, total,
        ))

    if market_type == "moneyline":
        outcome = market or str(field_hint or "")
        return "|".join((str(game_id or ""), market_type, outcome, side))
    values = [
        str(game_id or ""), market_type, market, side, ou, spread, total,
    ]
    if not any(values[2:]):
        values.append(str(field_hint or "unknown"))
    return "|".join(values)


def _side_from_field(field_hint):
    field = str(field_hint or "").lower()
    if field.startswith("home"):
        return "home"
    if field.startswith("away"):
        return "away"
    if field == "over":
        return "over"
    if field == "under":
        return "under"
    if field == "draw1x2":
        return "draw"
    return None


def _selection_label(game, order, field_hint=None):
    by_id, by_role = _participant_maps(game)
    participant_id = str(order.get("participantID") or "")
    market_id = str(order.get("market") or "")
    participant = by_id.get(participant_id) or by_id.get(market_id)
    if participant:
        label = str(participant.get("longName") or participant.get("shortName") or "Seleção")
        if str(order.get("side") or "").lower() == "no":
            return f"Contra {label}"
        return label

    side = _side_from_field(field_hint)
    if side in {"home", "away"} and side in by_role:
        participant = by_role[side]
        label = str(participant.get("longName") or participant.get("shortName") or side.title())
        return f"Contra {label}" if str(order.get("side") or "").lower() == "no" else label
    if side == "draw" or market_id.lower() == "draw":
        return "Contra empate" if str(order.get("side") or "").lower() == "no" else "Empate"
    if side in {"over", "under"}:
        line = order.get("total")
        suffix = f" {line}" if line is not None else ""
        label = ("Over" if side == "over" else "Under") + suffix
        return f"Contra {label}" if str(order.get("side") or "").lower() == "no" else label

    ou = str(order.get("OU") or "").strip().lower()
    if ou in {"over", "under"}:
        line = order.get("total")
        return ou.title() + (f" {line}" if line is not None else "")
    if market_id:
        return market_id
    if participant_id:
        return participant_id
    label = re.sub(r"([a-z])([A-Z])", r"\1 \2", str(field_hint or "Seleção"))
    return label.replace("_", " ").strip().title()


def _selection_side(game, order, field_hint=None):
    side = _side_from_field(field_hint)
    if side in {"home", "away"}:
        return side
    _, by_role = _participant_maps(game)
    participant_id = str(order.get("participantID") or order.get("market") or "")
    for role, participant in by_role.items():
        pid = str(participant.get("id") or participant.get("participantID") or "")
        if pid and pid == participant_id:
            return role
    return None


def _event_title(game):
    title = str(game.get("eventName") or "").strip()
    if title:
        return title
    participants = game.get("participants") or []
    names = [str(p.get("longName") or p.get("shortName") or "")
             for p in participants if isinstance(p, dict)]
    names = [name for name in names if name]
    return " x ".join(names) if names else "Evento não identificado"


def _market_type_for_field(field, fallback=None):
    """REST array names are authoritative for market type (some schemas reuse 'moneyline')."""
    field_types = {
        "homeMoneylines": "moneyline",
        "awayMoneylines": "moneyline",
        "homeSpreads": "spread",
        "awaySpreads": "spread",
        "over": "total",
        "under": "total",
        "homeMoneylines1x2": "moneyline1x2",
        "awayMoneylines1x2": "moneyline1x2",
        "draw1x2": "moneyline1x2",
    }
    return _canonical_market_type(field_types.get(str(field), str(fallback or field)))


def _flatten_game(game, category):
    game_id = str(game.get("id") or "")
    if not game_id:
        return []
    by_key = {}
    for field, orders in game.items():
        if not isinstance(orders, list) or not orders:
            continue
        # v2 returns each market as an array of resting orders. This also
        # accepts future array fields (for example new player-prop markets).
        if not any(isinstance(order, dict) and "odds" in order for order in orders):
            continue
        for order in orders:
            if not isinstance(order, dict):
                continue
            normalized_order = dict(order)
            normalized_order["type"] = _market_type_for_field(field, order.get("type"))
            if field in {"over", "under"}:
                normalized_order["OU"] = field
            key = _runner_key(game_id, normalized_order, field)
            item = by_key.setdefault(key, {
                "id": f"{game_id}:{key}",
                "game_id": game_id,
                "slug": game_id,
                "question": _event_title(game),
                "eventName": _event_title(game),
                "startDate": game.get("start"),
                "closed": bool(game.get("ended")),
                "active": not bool(game.get("ended")),
                "_sport": category,
                "sport": game.get("sport"),
                "league": game.get("league"),
                "_market_type": normalized_order["type"],
                "_market_field": field,
                "_selection_side": _selection_side(game, normalized_order, field),
                "_outcome_side": (
                    str(normalized_order.get("side") or "").lower()
                    if str(normalized_order.get("side") or "").lower() in {"yes", "no"} else None
                ),
                "_selection": _selection_label(game, normalized_order, field),
                "_line": order.get("spread") if order.get("spread") is not None else order.get("total"),
                "_runner_key": key,
                "_orders": [],
                "openInterest": game.get("openInterest"),
                "matchedVolume": game.get("matchedVolume"),
                "_game": game,
            })
            item["_orders"].append(order)
    return list(by_key.values())


def best_order(orders):
    """Best visible back price; higher decimal odds are better for a backer."""
    valid = []
    for order in orders or []:
        try:
            if order.get("mockOrder") is True or str(order.get("mockOrder", "")).lower() == "true":
                continue
            decimal = american_odds_to_decimal(order.get("odds"))
            valid.append((decimal, order))
        except (TypeError, ValueError):
            continue
    if not valid:
        return None
    return max(valid, key=lambda item: item[0])[1]


async def fetch_current_user(force=False):
    global _profile, _profile_checked_at
    if _profile is not None and not force and time.monotonic() - _profile_checked_at < 3600:
        return dict(_profile)
    data = await _get_json("/user/getMe")
    user = data.get("user") if isinstance(data.get("user"), dict) else data
    if not isinstance(user, dict):
        raise GolazoAPIError("Resposta inválida em /user/getMe.")
    _profile = dict(user)
    _profile_checked_at = time.monotonic()
    return dict(_profile)


def get_commission_rate():
    if isinstance(_profile, dict):
        try:
            value = float(_profile.get("commissionCharged"))
            if 0 <= value <= 1:
                return value
        except (TypeError, ValueError):
            pass
    return float(getattr(config, "GOLAZO_COMMISSION_RATE", 0.01))


async def fetch_market_snapshot():
    """Fetch configured league orderbooks and normalize them for the monitor."""
    global _last_leagues
    if not config.GOLAZO_API_KEY:
        raise GolazoAPIError("Configure GOLAZO_API_KEY no ambiente do bot.")

    started = time.monotonic()
    try:
        leagues = await get_available_leagues()
        _last_leagues = list(leagues)
        if not leagues:
            set_service("golazo_rest", "error", "nenhuma liga reconhecida; configure GOLAZO_LEAGUES com os códigos de getLeagues")
            raise GolazoAPIError(
                "Nenhuma liga Golazo reconhecida. Configure GOLAZO_LEAGUES com os códigos exatos retornados por getLeagues."
            )

        semaphore = asyncio.Semaphore(
            max(1, min(5, int(config.GOLAZO_MAX_CONCURRENT_REQUESTS)))
        )

        async def fetch_one(league, category):
            async with semaphore:
                data = await _get_json(
                    "/exchange/v2/getOrderbook",
                    params={"league": league},
                )
                games = data.get("games") or []
                if not isinstance(games, list):
                    raise GolazoAPIError(f"Resposta de orderbook inválida para {league}.")
                return league, category, games

        results = await asyncio.gather(
            *(fetch_one(league, category) for league, category in leagues),
            return_exceptions=True,
        )

        failures = [result for result in results if isinstance(result, Exception)]
        if failures:
            set_service(
                "golazo_rest", "warning",
                f"{len(failures)}/{len(leagues)} ligas falharam; snapshot anterior preservado",
            )
            logger.warning(
                "Snapshot Golazo parcial (%s/%s ligas falharam); preservando mercados atuais",
                len(failures), len(leagues),
            )
            return None

        normalized_games = []
        markets = []
        successful = 0
        for result in results:
            league, category, games = result
            successful += 1
            for game in games:
                if (
                    not isinstance(game, dict)
                    or bool(game.get("ended"))
                    or bool(game.get("isSpecials"))
                    or game.get("messageType") == "marketClosed"
                ):
                    continue
                game_copy = dict(game)
                game_copy["_sport"] = category
                game_copy["league"] = game_copy.get("league") or league
                normalized_games.append(game_copy)
                markets.extend(_flatten_game(game_copy, category))

        if successful == 0:
            set_service("golazo_rest", "error", "nenhuma liga respondeu ao orderbook")
            return None

        markets = markets[:config.MAX_MARKETS_TO_MONITOR]
        set_service(
            "golazo_rest", "ok",
            f"{len(markets)} seleções monitoráveis em {successful}/{len(leagues)} ligas",
        )
        logger.info(
            "Golazo: %s jogos, %s seleções, %s ligas consultadas",
            len(normalized_games), len(markets), successful,
        )
        return {
            "markets": markets,
            "games": normalized_games,
            "leagues": [league for league, _ in leagues],
        }
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        set_service("golazo_rest", "error", type(exc).__name__)
        logger.warning("Falha REST Golazo: %s", type(exc).__name__)
        raise
    finally:
        record_latency("golazo_snapshot", (time.monotonic() - started) * 1000)


async def fetch_active_markets():
    """Compatibility helper used by consumers that only need normalized markets."""
    snapshot = await fetch_market_snapshot()
    return None if snapshot is None else snapshot["markets"]


def runner_key_for_update(payload):
    game_id = str(payload.get("gameID") or payload.get("id") or "")
    return _runner_key(game_id, payload)


def normalize_stream_runner(payload, game=None):
    game = dict(game or {})
    game.setdefault("id", payload.get("gameID"))
    game.setdefault("league", payload.get("league"))
    game.setdefault("sport", payload.get("sport"))
    game.setdefault("eventName", payload.get("eventName"))
    category = classificar_esporte(payload.get("league") or game.get("league"),
                                   payload.get("sport") or game.get("sport"))
    if not category:
        category = game.get("_sport") or "Outros"
    field_hint = None
    side = str(payload.get("side") or "").lower()
    ou = str(payload.get("OU") or "").lower()
    market_type = str(payload.get("type") or "").lower()
    market_id = str(payload.get("market") or "").lower()
    if ou in {"over", "under"}:
        field_hint = ou
    elif market_type == "total" and str(payload.get("side") or "").lower() in {"over", "under"}:
        field_hint = str(payload.get("side") or "").lower()
    elif market_id == "draw":
        field_hint = "draw1x2"
    elif payload.get("participantID"):
        field_hint = None
    market = {
        "id": f"{payload.get('gameID')}:{runner_key_for_update(payload)}",
        "game_id": str(payload.get("gameID") or ""),
        "slug": str(payload.get("gameID") or ""),
        "question": _event_title(game),
        "eventName": _event_title(game),
        "closed": bool(game.get("ended")),
        "active": not bool(game.get("ended")),
        "_sport": category,
        "sport": game.get("sport") or payload.get("sport"),
        "league": game.get("league") or payload.get("league"),
        "_market_type": _canonical_market_type(
            payload.get("type"), payload.get("spread"), payload.get("total")
        ),
        "_market_closed": bool(game.get("_market_closed")),
        "_market_field": field_hint or "",
        "_selection_side": _selection_side(game, payload, field_hint),
        "_outcome_side": (
            str(payload.get("side") or "").lower()
            if str(payload.get("side") or "").lower() in {"yes", "no"} else None
        ),
        "_selection": _selection_label(game, payload, field_hint),
        "_line": payload.get("spread") if payload.get("spread") is not None else payload.get("total"),
        "_runner_key": runner_key_for_update(payload),
        "_orders": payload.get("sideOrders") or [],
        "openInterest": game.get("openInterest"),
        "matchedVolume": game.get("matchedVolume"),
        "_game": game,
    }
    return market
