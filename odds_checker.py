import asyncio
import logging
import json
import math
import re
import statistics
import time
import unicodedata
from datetime import datetime, timezone, timedelta

import aiohttp
import config
from market_context import formatar_contexto_mercado
from telegram_notifier import send_alert
from alert_history import record_alert, claim_cooldown, release_cooldown
from health_status import set_service, record_latency
from signal_quality import classificar_qualidade_odds
from telegram_ui import multiplicador_bruto_contrato
from sports_score_checker import obter_placar_mercado
from tennis_api import AcesAPIError, analisar_matchup, formatar_analise_matchup
from espn_sports import SportsDataError, analisar_confronto, formatar_analise as formatar_analise_sports

logger = logging.getLogger(__name__)

ODDS_API_BASE = "https://api.the-odds-api.com/v4"
SUPPORTED_SPORTS = ("NBA", "NFL", "Tênis ATP", "Tênis WTA", "CS2", "VALORANT")
SPORT_CACHE_SECONDS = 21600
_sports_cache = []
_sports_cache_at = 0.0
_sport_rotation = {}
_sport_category_rotation = 0
_last_odds_alert = {}
_quota_used = None
_quota_remaining = None
_quota_last = None
_quota_checked_at = None



def converter_odd_para_decimal(valor, formato_origem="decimal"):
    """Converte decimal, americano ou fracionário para odd decimal."""
    formato = str(formato_origem or "decimal").strip().lower()
    if formato == "fractional":
        partes = str(valor).strip().split("/", 1)
        if len(partes) != 2:
            raise ValueError("Odd fracionária inválida.")
        numerador, denominador = float(partes[0]), float(partes[1])
        if denominador <= 0 or numerador < 0:
            raise ValueError("Odd fracionária inválida.")
        decimal = 1.0 + numerador / denominador
    else:
        numero = float(valor)
        if not math.isfinite(numero):
            raise ValueError("Odd inválida.")
        if formato == "american":
            if numero == 0:
                raise ValueError("Odd americana não pode ser zero.")
            decimal = 1.0 + (numero / 100.0 if numero > 0 else 100.0 / abs(numero))
        elif formato == "decimal":
            decimal = numero
        else:
            raise ValueError("Formato de odd não suportado.")

    if not math.isfinite(decimal) or decimal <= 1.0:
        raise ValueError("Odd decimal precisa ser maior que 1.00.")
    return decimal


def formatar_odd_decimal(valor, formato_origem="decimal"):
    """Exibe odds decimais sempre com duas casas, ex.: 1.50."""
    return f"{converter_odd_para_decimal(valor, formato_origem):.2f}"


def atualizar_quota(headers):
    """Lê os cabeçalhos oficiais de consumo da The Odds API."""
    global _quota_used, _quota_remaining, _quota_last, _quota_checked_at
    try:
        used = headers.get("x-requests-used")
        remaining = headers.get("x-requests-remaining")
        last = headers.get("x-requests-last")
        if used is not None:
            _quota_used = max(0, int(used))
        if remaining is not None:
            _quota_remaining = max(0, int(remaining))
        if last is not None:
            _quota_last = max(0, int(last))
        if used is not None or remaining is not None or last is not None:
            _quota_checked_at = time.time()
            reserve = config.ODDS_API_CREDITS_RESERVE
            estado = "warning" if _quota_remaining is not None and _quota_remaining <= reserve else "ok"
            resumo = (
                f"{_quota_used if _quota_used is not None else '—'} usados | "
                f"{_quota_remaining if _quota_remaining is not None else '—'} restantes"
            )
            set_service("odds_api_quota", estado, resumo)
    except (TypeError, ValueError, AttributeError):
        logger.debug("Cabeçalhos de quota da Odds API ausentes ou inválidos")


def get_quota_status():
    total = (
        _quota_used + _quota_remaining
        if _quota_used is not None and _quota_remaining is not None
        else None
    )
    reserve = max(
        config.ODDS_API_CREDITS_RESERVE,
        int(total * 0.15) if total is not None else config.ODDS_API_CREDITS_RESERVE,
    )
    target = (
        int(total * min(0.90, max(0.10, config.ODDS_API_TARGET_USAGE_RATIO)))
        if total is not None else None
    )
    paused = (
        (_quota_remaining is not None and _quota_remaining <= reserve)
        or (_quota_used is not None and target is not None and _quota_used >= target)
    )
    return {
        "used": _quota_used, "remaining": _quota_remaining,
        "last_cost": _quota_last, "total": total, "target": target,
        "target_ratio": config.ODDS_API_TARGET_USAGE_RATIO,
        "checked_at": _quota_checked_at, "reserve": reserve, "paused": paused,
    }


def formatar_placar_evento(market):
    """Usa apenas placar recente já recebido pelo feed esportivo da Polymarket."""
    placar = obter_placar_mercado(market or {})
    if not isinstance(placar, dict):
        return None
    status = "AO VIVO" if placar.get("live") is True else (
        "ENCERRADO" if placar.get("ended") is True else None
    )
    partes = [
        status,
        str(placar.get("score") or "").strip(),
        str(placar.get("period") or "").strip(),
        str(placar.get("elapsed") or "").strip(),
    ]
    partes = [parte for parte in partes if parte]
    return " | ".join(partes) if partes else None

def normalize_team_name(name):
    value = unicodedata.normalize("NFKD", str(name or "").lower())
    value = "".join(c for c in value if not unicodedata.combining(c))
    return " ".join(re.findall(r"[a-z0-9]+", value))


def _sport_for_key(sport):
    key = normalize_team_name(sport.get("key", ""))
    title = normalize_team_name(sport.get("title", ""))
    text = f"{key} {title}"

    # The Odds API also exposes futures/outrights as sport keys. They are not
    # match feeds and do not support the h2h market requested by this bot.
    non_match_markers = (
        "outright", "futures", "winner", "champion", "championship",
        "super bowl", "season winner", "tournament winner",
    )
    if any(marker in key or marker in title for marker in non_match_markers):
        return None

    # Use the exact event-feed keys. Broad substring matching also captures
    # keys such as basketball_nba_championship_winner.
    if key == "basketball nba":
        return "NBA"
    if key == "americanfootball nfl":
        return "NFL"
    if "tennis" in text and "atp" in text:
        return "Tênis ATP"
    if "tennis" in text and "wta" in text:
        return "Tênis WTA"
    if any(term in text for term in ("counter strike", "counterstrike", "csgo", "cs2")):
        return "CS2"
    if "valorant" in text:
        return "VALORANT"
    return None


def _safe_api_error_message(payload):
    """Extract a short provider error without leaking API credentials."""
    if not isinstance(payload, dict):
        return ""
    detail = payload.get("message") or payload.get("error") or payload.get("code")
    if isinstance(detail, dict):
        detail = detail.get("message") or detail.get("code")
    if detail is None:
        return ""

    message = str(detail)
    api_key = str(config.ODDS_API_KEY or "")
    if api_key:
        message = message.replace(api_key, "[redacted]")
    message = re.sub(r"(?i)(apiKey=)[^&\s]*", r"\1[redacted]", message)
    message = re.sub(r"\s+", " ", message).strip()
    return message[:220]

async def atualizar_saldo_api():
    """Atualiza a quota pelo endpoint gratuito /sports, sem consumir créditos de odds."""
    if not config.ODDS_API_KEY:
        return get_quota_status()
    timeout = aiohttp.ClientTimeout(total=15, connect=8)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            await discover_supported_sports(session, force=True)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
        logger.warning("Não foi possível atualizar o saldo da Odds API: %s", type(exc).__name__)
    return get_quota_status()


async def discover_supported_sports(session, force=False):
    """Descobre os sport keys efetivamente disponibilizados pela conta da Odds API."""
    global _sports_cache, _sports_cache_at
    now = time.monotonic()
    if not force and _sports_cache and now - _sports_cache_at < SPORT_CACHE_SECONDS:
        return list(_sports_cache)

    # /sports é gratuito; o cache reduz espera e chamadas redundantes.
    url = f"{ODDS_API_BASE}/sports/"
    params = {"apiKey": config.ODDS_API_KEY, "all": "true"}
    request_started = time.monotonic()
    try:
        async with session.get(url, params=params) as resp:
            atualizar_quota(resp.headers)
            if resp.status != 200:
                try:
                    error_payload = await resp.json()
                except (aiohttp.ClientError, ValueError):
                    error_payload = None
                detail = _safe_api_error_message(error_payload)
                status_text = f"sports HTTP {resp.status}" + (f": {detail}" if detail else "")
                set_service("odds_api", "error", status_text)
                logger.warning("Odds API sports discovery: HTTP %s%s", resp.status, f" — {detail}" if detail else "")
                return list(_sports_cache)
            payload = await resp.json()
            if not isinstance(payload, list):
                return list(_sports_cache)

        discovered = {}
        for item in payload:
            if not isinstance(item, dict) or not item.get("active", True):
                continue
            category = _sport_for_key(item)
            key = str(item.get("key") or "").strip()
            if category in SUPPORTED_SPORTS and key:
                discovered.setdefault(category, []).append(key)

        _sports_cache = [
            (key, category)
            for category in SUPPORTED_SPORTS
            for key in discovered.get(category, [])
        ]
        _sports_cache_at = now
        set_service("odds_api", "ok", f"{len(_sports_cache)} feeds esportivos disponíveis")
        for category in SUPPORTED_SPORTS:
            if not discovered.get(category):
                logger.info("Odds API sem feed ativo identificado para %s", category)
        return list(_sports_cache)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
        set_service("odds_api", "error", type(exc).__name__)
        logger.warning("Falha ao descobrir esportes na Odds API: %s", type(exc).__name__)
        return list(_sports_cache)
    finally:
        record_latency("odds_api_discovery", (time.monotonic() - request_started) * 1000)



def selecionar_feeds_para_ciclo(sports, max_feeds=None):
    """Seleciona feeds com rotação entre categorias e torneios."""
    global _sport_category_rotation
    limite = max(1, int(max_feeds or config.ODDS_API_MAX_FEEDS_PER_CYCLE))
    agrupados = {}
    for key, categoria in sports or []:
        if key and categoria in SUPPORTED_SPORTS:
            agrupados.setdefault(categoria, [])
            if key not in agrupados[categoria]:
                agrupados[categoria].append(key)
    categorias = [categoria for categoria in SUPPORTED_SPORTS if agrupados.get(categoria)]
    if not categorias:
        return []
    inicio = _sport_category_rotation % len(categorias)
    ordem = categorias[inicio:] + categorias[:inicio]
    _sport_category_rotation = (inicio + 1) % len(categorias)
    selecionados = []
    for categoria in ordem:
        chaves = agrupados[categoria]
        indice = _sport_rotation.get(categoria, 0) % len(chaves)
        selecionados.append((chaves[indice], categoria))
        _sport_rotation[categoria] = (indice + 1) % len(chaves)
    return selecionados[:limite]


def categorias_odds_ativas(pm_markets, now=None):
    """Keep feeds for markets starting within the configured time horizon."""
    agora = now or datetime.now(timezone.utc)
    horizonte = agora + timedelta(hours=config.ODDS_API_ACTIVE_HORIZON_HOURS)
    categorias = set()
    for market in pm_markets or []:
        categoria = market.get("_sport") or market.get("sport")
        if categoria not in SUPPORTED_SPORTS:
            continue
        inicio = _market_start_time(market)
        if inicio is None or inicio <= horizonte:
            categorias.add(categoria)
    return categorias


def calcular_intervalo_odds(pm_markets, quota=None):
    """Adapt polling frequency to active sports while respecting a monthly credit target."""
    categorias = categorias_odds_ativas(pm_markets)
    if not categorias:
        return max(config.ODDS_API_MIN_CHECK_INTERVAL_SECONDS, config.ODDS_CHECK_INTERVAL)
    estado = quota or get_quota_status()
    total = estado.get("total") or config.ODDS_API_MONTHLY_BUDGET
    proporcao = min(0.90, max(0.10, config.ODDS_API_TARGET_USAGE_RATIO))
    creditos_dia = max(1.0, float(total) * proporcao / 30.0)
    intervalo = int(math.ceil(86400 * len(categorias) / creditos_dia))
    teto = max(config.ODDS_API_MIN_CHECK_INTERVAL_SECONDS, config.ODDS_CHECK_INTERVAL)
    return max(config.ODDS_API_MIN_CHECK_INTERVAL_SECONDS, min(intervalo, teto))


def detectar_superficie_tenis(game, pm_market):
    """Retorna somente piso explicitamente presente nos metadados/textos do evento."""
    campos = ("surface", "playing_surface", "court_surface", "surface_name", "court")
    objetos = [game or {}, pm_market or {}]
    for objeto in list(objetos):
        for evento in objeto.get("events") or []:
            if isinstance(evento, dict):
                objetos.append(evento)

    aliases = {
        "hard": "hard", "hardcourt": "hard", "hard court": "hard",
        "clay": "clay", "clay court": "clay", "saibro": "clay",
        "grass": "grass", "grass court": "grass", "grama": "grass",
        "carpet": "carpet",
    }
    for objeto in objetos:
        for campo in campos:
            valor = str(objeto.get(campo) or "").strip().lower()
            if valor in aliases:
                return aliases[valor]

    textos = []
    for objeto in objetos:
        for campo in ("question", "description", "slug", "title", "name", "groupItemTitle"):
            valor = objeto.get(campo)
            if valor:
                textos.append(str(valor).lower())
    texto = " ".join(textos)
    padroes = (
        (r"\b(?:clay court|clay|saibro)\b", "clay"),
        (r"\b(?:grass court|grass|grama)\b", "grass"),
        (r"\b(?:hard court|hardcourt)\b", "hard"),
        (r"\bcarpet court\b|\bcarpete\b", "carpet"),
    )
    for padrao, superficie in padroes:
        if re.search(padrao, texto):
            return superficie
    return None


def _eh_pre_jogo(game):
    inicio = _parse_datetime((game or {}).get("commence_time"))
    return inicio is not None and inicio > datetime.now(timezone.utc)


def _market_text(pm_market):
    events = pm_market.get("events") or []
    event_text = " ".join(
        str(event.get(field) or "")
        for event in events if isinstance(event, dict)
        for field in ("title", "name", "slug")
    )
    return " ".join(
        str(value or "")
        for value in (
            pm_market.get("question"), pm_market.get("slug"),
            pm_market.get("description"), event_text,
        )
    )


def _contains_team(text, team):
    normalized_text = f" {normalize_team_name(text)} "
    normalized_team = normalize_team_name(team)
    return bool(normalized_team and f" {normalized_team} " in normalized_text)


def _parse_datetime(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def _market_start_time(pm_market):
    events = pm_market.get("events") or []
    candidates = [
        pm_market.get("startDate"), pm_market.get("startTime"),
        pm_market.get("gameStartTime"),
    ]
    for event in events:
        if isinstance(event, dict):
            candidates.extend((event.get("startDate"), event.get("startTime"), event.get("gameStartTime")))
    for candidate in candidates:
        parsed = _parse_datetime(candidate)
        if parsed:
            return parsed
    return None


def teams_match(home_team, away_team, question, pm_market=None, commence_time=None):
    """Só associa partidas com evidência textual e, quando disponível, temporal."""
    market = pm_market or {"question": question}
    text = _market_text(market)
    home_found = _contains_team(text, home_team)
    away_found = _contains_team(text, away_team)
    if not (home_found and away_found):
        return False

    market_time = _market_start_time(market)
    game_time = _parse_datetime(commence_time)
    if not market_time or not game_time:
        return False

    # Tolera diferenças entre provedores, mas nunca associa jogos do mesmo
    # dia com horários muito distantes.
    return abs((market_time - game_time).total_seconds()) <= 6 * 60 * 60


def _resolve_side(outcome_name, home_team, away_team):
    outcome = normalize_team_name(outcome_name)
    home = normalize_team_name(home_team)
    away = normalize_team_name(away_team)
    if outcome == home or (home and f" {home} " in f" {outcome} "):
        return "home"
    if outcome == away or (away and f" {away} " in f" {outcome} "):
        return "away"
    return None


def _infer_yes_side(pm_market, home_team, away_team):
    text = str(pm_market.get("question") or "")
    home_found = _contains_team(text, home_team)
    away_found = _contains_team(text, away_team)
    if home_found != away_found:
        return "home" if home_found else "away"

    normalized = normalize_team_name(text)
    # Em perguntas binárias com ambos os participantes, o primeiro nome após
    # "will" normalmente é a seleção afirmativa. Se não for inequívoco, não aposta.
    match = re.search(r"\bwill\s+(.+?)\s+(?:win|beat|defeat)\b", normalized)
    if match:
        subject = match.group(1)
        if normalize_team_name(home_team) in subject:
            return "home"
        if normalize_team_name(away_team) in subject:
            return "away"
    return None


def calcular_probabilidades_sem_vig(outcomes):
    """Normaliza probabilidades implícitas, removendo a margem da casa."""
    implicadas = {}
    soma_inversa = 0.0
    for item in outcomes or []:
        nome = str(item.get("name", "")).strip()
        try:
            odd = float(item.get("price", 0))
        except (TypeError, ValueError):
            continue
        if not nome or not math.isfinite(odd) or odd <= 1.0:
            continue
        probabilidade = 1.0 / odd
        implicadas[normalize_team_name(nome)] = (nome, odd, probabilidade)
        soma_inversa += probabilidade

    if soma_inversa <= 0:
        return {}
    return {
        chave: {
            "name": nome,
            "odds": odd,
            "raw_prob": probabilidade,
            "fair_prob": probabilidade / soma_inversa,
        }
        for chave, (nome, odd, probabilidade) in implicadas.items()
    }


async def check_arbitrage(pm_markets=None):
    if not config.ODDS_API_KEY:
        logger.warning("ODDS_API_KEY nao configurada")
        return

    try:
        if pm_markets is None:
            from gamma_api import fetch_active_markets
            pm_markets = await fetch_active_markets()
    except Exception as exc:
        logger.error("Erro ao buscar mercados Polymarket: %s", type(exc).__name__)
        return

    timeout = aiohttp.ClientTimeout(total=25, connect=10)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        sports = await discover_supported_sports(session)
        categorias_ativas = categorias_odds_ativas(pm_markets or [])
        sports = [feed for feed in sports if feed[1] in categorias_ativas]
        sports = selecionar_feeds_para_ciclo(
            sports, config.ODDS_API_MAX_FEEDS_PER_CYCLE
        )
        if not sports:
            set_service("odds_api", "warning", "sem mercados próximos no radar; créditos preservados")
            logger.info("Odds API: nenhum mercado dentro da janela ativa de consulta")
            return
        if not sports:
            logger.warning("Nenhum esporte suportado disponível na Odds API nesta conta")
            return
        for sport_key, sport_name in sports:
            quota = get_quota_status()
            if quota["paused"]:
                logger.warning(
                    "Consultas de odds pausadas: %s créditos restantes; reserva mínima %s",
                    quota["remaining"], quota["reserve"],
                )
                set_service("odds_api", "warning", f"consultas pausadas; {quota['remaining']} créditos restantes")
                break
            try:
                await check_sport_arbitrage(session, sport_key, sport_name, pm_markets or [])
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error("Erro em %s: %s", sport_name, type(exc).__name__)
            await asyncio.sleep(1)


async def check_sport_arbitrage(session, sport_key, sport_name, pm_markets):
    url = f"{ODDS_API_BASE}/sports/{sport_key}/odds/"
    params = {
        "apiKey": config.ODDS_API_KEY,
        "regions": "eu",
        # regions=eu retorna casas disponíveis sem solicitar uma segunda região.
        "markets": "h2h",
        "oddsFormat": "decimal",
    }
    request_started = time.monotonic()
    try:
        async with session.get(url, params=params) as resp:
            atualizar_quota(resp.headers)
            if resp.status != 200:
                try:
                    error_payload = await resp.json()
                except (aiohttp.ClientError, ValueError):
                    error_payload = None
                detail = _safe_api_error_message(error_payload)
                status_text = f"{sport_name}: HTTP {resp.status}" + (f": {detail}" if detail else "")
                set_service("odds_api", "error", status_text)
                logger.warning("Odds API %s: HTTP %s%s", sport_name, resp.status, f" — {detail}" if detail else "")
                return
            odds_data = await resp.json()
            if not isinstance(odds_data, list):
                set_service("odds_api", "error", f"{sport_name}: resposta inválida")
                logger.warning("Resposta inesperada da Odds API para %s", sport_name)
                return
            set_service("odds_api", "ok", f"{sport_name}: {len(odds_data)} eventos consultados")
            for game in odds_data:
                if isinstance(game, dict) and game.get("bookmakers"):
                    await process_game(game, pm_markets, sport_name, session)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
        set_service("odds_api", "error", f"{sport_name}: {type(exc).__name__}")
        logger.warning("Falha ao consultar %s: %s", sport_name, type(exc).__name__)
    finally:
        record_latency("odds_api", (time.monotonic() - request_started) * 1000)


async def process_game(game, pm_markets, sport_name, session=None):
    try:
        pinnacle = next(
            (book for book in game.get("bookmakers", [])
             if str(book.get("key", "")).lower() == "pinnacle"),
            None,
        )
        if not pinnacle:
            return
        pinnacle_market = next(
            (item for item in pinnacle.get("markets", []) if item.get("key") == "h2h"),
            None,
        )
        if not pinnacle_market:
            return

        home_team = str(game.get("home_team") or "")
        away_team = str(game.get("away_team") or "")
        if not home_team or not away_team:
            return

        reference_map = calcular_consenso_bookmakers(game, home_team, away_team)
        if reference_map is None:
            logger.debug("Odds Value descartado: consenso insuficiente/desatualizado para %s x %s", home_team, away_team)
            return

        for pm_market in pm_markets:
            if pm_market.get("_sport") != sport_name:
                continue
            if str(pm_market.get("sportsMarketType", "")).lower() != "moneyline":
                continue
            if not teams_match(
                home_team, away_team, pm_market.get("question", ""),
                pm_market, game.get("commence_time"),
            ):
                continue
            await check_outcomes(
                game, pinnacle_market, pm_market, home_team, away_team, session,
                reference_map=reference_map,
            )
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        logger.warning("Erro ao processar partida: %s", type(exc).__name__)


def find_pm_token_id(pm_market, target_side, yes_side, home_team, away_team):
    outcomes, tokens = pm_market.get("outcomes", []), pm_market.get("clobTokenIds", [])
    for index, outcome in enumerate(outcomes):
        if index < len(tokens) and _resolve_side(outcome, home_team, away_team) == target_side:
            return str(tokens[index])
    normalized = [normalize_team_name(value) for value in outcomes]
    if "yes" in normalized and "no" in normalized and yes_side:
        index = normalized.index("yes" if target_side == yes_side else "no")
        if index < len(tokens):
            return str(tokens[index])
    return None


def _fee_schedule(pm_market):
    schedule = pm_market.get("feeSchedule") or pm_market.get("fee_schedule")
    if isinstance(schedule, str):
        try:
            schedule = json.loads(schedule)
        except (TypeError, ValueError):
            return None
    if isinstance(schedule, dict):
        try:
            rate = float(schedule.get("rate"))
            exponent = float(schedule.get("exponent", 1))
        except (TypeError, ValueError):
            return None
        if math.isfinite(rate) and math.isfinite(exponent) and rate >= 0 and exponent >= 0:
            return {"rate": rate, "exponent": exponent}
        return None
    if pm_market.get("feesEnabled") is False or str(pm_market.get("feesEnabled", "")).lower() == "false":
        return {"rate": 0.0, "exponent": 1.0}
    return None


def calcular_ev_liquido(fair_prob, book, fee_schedule, stake_usd):
    if not 0 < fair_prob < 1 or stake_usd <= 0 or not fee_schedule:
        return None
    rate, exponent = fee_schedule["rate"], fee_schedule["exponent"]
    remaining = float(stake_usd)
    cost = gross_shares = fee_usd = fee_shares = 0.0
    best_ask = best_bid = None
    top_ask_depth_usd = 0.0
    for level in book.get("asks", []):
        try:
            price, size = float(level["price"]), float(level["size"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (0 < price < 1) or not math.isfinite(size) or size <= 0:
            continue
        if best_ask is None:
            best_ask = price
            top_ask_depth_usd = price * size
        fill_cost = min(remaining, price * size)
        shares = fill_cost / price
        cost += fill_cost
        gross_shares += shares
        level_fee_usd = shares * rate * (price * (1 - price)) ** exponent
        fee_usd += level_fee_usd
        fee_shares += level_fee_usd / price
        remaining -= fill_cost
        if remaining <= 1e-8:
            break
    for level in book.get("bids", []):
        try:
            price, size = float(level["price"]), float(level["size"])
        except (KeyError, TypeError, ValueError):
            continue
        if 0 < price < 1 and size > 0 and math.isfinite(size):
            best_bid = max(best_bid or 0, price)
    if remaining > 1e-6 or gross_shares <= 0 or cost <= 0:
        return None
    average_price = cost / gross_shares
    net_shares = gross_shares - fee_shares
    net_profit = fair_prob * net_shares - cost
    spread_pct = (((best_ask - best_bid) / ((best_ask + best_bid) / 2)) * 100
                  if best_ask is not None and best_bid is not None and best_ask > best_bid else None)
    slippage_pct = ((average_price / best_ask) - 1) * 100 if best_ask else 0.0
    return {
        "stake_usd": cost, "average_price": average_price, "best_ask": best_ask,
        "best_bid": best_bid, "spread_pct": spread_pct, "slippage_pct": slippage_pct,
        "fee_usd": fee_usd, "gross_shares": gross_shares, "net_shares": net_shares,
        "top_ask_depth_usd": top_ask_depth_usd,
        "net_profit_usd": net_profit, "net_ev_pct": net_profit / cost * 100,
    }


def _book_age_seconds(timestamp, now=None):
    if timestamp is None:
        return None
    try:
        current = time.time() if now is None else float(now)
        if isinstance(timestamp, (int, float)) or str(timestamp).strip().isdigit():
            value = float(timestamp)
            if value > 1e12:
                value /= 1000.0
            return max(0.0, current - value)
        parsed = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return max(0.0, current - parsed.timestamp())
    except (TypeError, ValueError, OverflowError):
        return None


def calcular_consenso_bookmakers(game, home_team, away_team, now=None):
    """Build fresh no-vig consensus from Pinnacle plus at least one independent EU book."""
    current = time.time() if now is None else float(now)
    sources = {}
    for bookmaker in game.get("bookmakers") or []:
        if not isinstance(bookmaker, dict):
            continue
        key = str(bookmaker.get("key") or "").strip().lower()
        market = next(
            (item for item in bookmaker.get("markets", [])
             if isinstance(item, dict) and item.get("key") == "h2h"),
            None,
        )
        if not key or not market:
            continue
        age = _book_age_seconds(market.get("last_update"), now=current)
        if age is None or age > config.ODDS_API_MAX_REFERENCE_AGE_SECONDS:
            continue
        fair = calcular_probabilidades_sem_vig(market.get("outcomes") or [])
        sides = {}
        for item in fair.values():
            side = _resolve_side(item.get("name"), home_team, away_team)
            if side:
                sides[side] = item["fair_prob"]
        if set(sides) == {"home", "away"}:
            sources[key] = {"home": sides["home"], "away": sides["away"], "age": age}

    if "pinnacle" not in sources or len(sources) < config.ODDS_API_MIN_BOOKMAKERS:
        return None

    result = {}
    for side in ("home", "away"):
        values = [source[side] for source in sources.values()]
        dispersion = (max(values) - min(values)) * 100
        if dispersion > config.ODDS_API_MAX_BOOKMAKER_DISPERSION_PCT:
            return None
        result[side] = {
            "consensus_prob": statistics.median(values),
            "pinnacle_prob": sources["pinnacle"][side],
            "source_count": len(values),
            "sources": sorted(sources),
            "dispersion_pct": dispersion,
            "reference_age_max_seconds": max(source["age"] for source in sources.values()),
        }
    return result


def avaliar_qualidade_livro(ev_data, stake_usd, max_spread_pct=None,
                         max_slippage_pct=None, min_top_ask_usd=None):
    """Aplica limites objetivos de spread, slippage e liquidez no melhor ask."""
    if not isinstance(ev_data, dict):
        return False, "book inválido"
    max_spread = config.ODDS_MAX_SPREAD_PCT if max_spread_pct is None else max_spread_pct
    max_slippage = config.ODDS_MAX_SLIPPAGE_PCT if max_slippage_pct is None else max_slippage_pct
    min_depth = config.ODDS_MIN_TOP_ASK_USD if min_top_ask_usd is None else min_top_ask_usd
    spread = _safe_metric(ev_data.get("spread_pct"))
    slippage = _safe_metric(ev_data.get("slippage_pct"))
    depth = _safe_metric(ev_data.get("top_ask_depth_usd"))
    if spread is None or slippage is None or depth is None:
        return False, "métricas do livro ausentes"
    if max_spread > 0 and spread > max_spread:
        return False, "spread acima do limite"
    if max_slippage > 0 and slippage > max_slippage:
        return False, "slippage acima do limite"
    required_depth = max(min_depth, float(stake_usd) * 0.25)
    if depth < required_depth:
        return False, "liquidez no melhor ask insuficiente"
    age = _safe_metric(ev_data.get("book_age_seconds"))
    if age is None:
        return False, "timestamp do livro ausente ou inválido"
    if age > config.ODDS_MAX_BOOK_AGE_SECONDS:
        return False, "livro de ofertas desatualizado"
    return True, "ok"


def _safe_metric(value):
    try:
        number = float(value)
        return number if math.isfinite(number) and number >= 0 else None
    except (TypeError, ValueError):
        return None


async def _estimate_market_ev(session, token_id, fair_prob, pm_market, stake_usd):
    schedule = _fee_schedule(pm_market)
    if schedule is None:
        logger.info("FeeSchedule indisponivel; EV ignorado para mercado %s", pm_market.get("id"))
        return None
    try:
        async with session.get(config.CLOB_BASE_URL + "/book", params={"token_id": token_id}) as resp:
            if resp.status != 200:
                return None
            book = await resp.json()
        if not isinstance(book, dict):
            return None
        result = calcular_ev_liquido(fair_prob, book, schedule, stake_usd)
        if result is not None:
            result["book_age_seconds"] = _book_age_seconds(book.get("timestamp"))
        return result
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, TypeError) as exc:
        logger.warning("Falha ao calcular EV no CLOB: %s", type(exc).__name__)
        return None


async def check_outcomes(game, pinnacle_market, pm_market, home_team, away_team, session=None, reference_map=None):
    fair_map = calcular_probabilidades_sem_vig(pinnacle_market.get("outcomes", []))
    if not fair_map:
        return

    yes_side = _infer_yes_side(pm_market, home_team, away_team)
    for info in fair_map.values():
        side = _resolve_side(info["name"], home_team, away_team)
        if side is None:
            continue
        token_id = find_pm_token_id(pm_market, side, yes_side, home_team, away_team)
        if not token_id or session is None:
            continue
        reference_data = None
        if reference_map is not None:
            reference_data = reference_map.get(side)
            if not reference_data:
                continue
            fair_prob = reference_data["consensus_prob"]
        else:
            fair_prob = info["fair_prob"]
        ev_data = await _estimate_market_ev(
            session, token_id, fair_prob, pm_market, config.ODDS_ESTIMATED_STAKE_USD
        )
        if ev_data is None or ev_data["net_ev_pct"] < config.ODDS_EDGE_THRESHOLD * 100:
            continue
        qualidade_ok, motivo = avaliar_qualidade_livro(ev_data, config.ODDS_ESTIMATED_STAKE_USD)
        if not qualidade_ok:
            logger.debug("Odds Value descartado (%s): %s", info["name"], motivo)
            continue
        key = f"{game.get('id', '')}:{normalize_team_name(info['name'])}:{pm_market.get('conditionId', pm_market.get('id', ''))}"
        now = time.monotonic()
        last_alert = _last_odds_alert.get(key)
        if last_alert is not None and now - last_alert < config.ODDS_COOLDOWN_SECONDS:
            continue

        # Reserva persistente evita duplicidade após reiniciar o processo.
        cooldown_key = f"odds:{key}"
        cooldown_claimed = claim_cooldown(cooldown_key, config.ODDS_COOLDOWN_SECONDS)
        if cooldown_claimed is False:
            _last_odds_alert[key] = now
            continue

        analise_tenis = None
        esporte = str(pm_market.get("_sport") or pm_market.get("sport") or "")
        if (esporte in ("Tênis ATP", "Tênis WTA") and _eh_pre_jogo(game)
                and config.ACESAPI_AUTO_ANALYSIS_ENABLED):
            liga = "wta" if esporte == "Tênis WTA" else "tennis"
            superficie = detectar_superficie_tenis(game, pm_market)
            try:
                analise_tenis = await analisar_matchup(
                    home_team, away_team, league=liga, surface=superficie
                )
                if analise_tenis.get("status") != "ok":
                    logger.info(
                        "Análise AcesAPI não concluiu para %s x %s: %s",
                        home_team, away_team, analise_tenis.get("status"),
                    )
                    analise_tenis = None
                else:
                    # A referência da Pinnacle é comparada ao Elo, mas não substituída.
                    analise_tenis["reference_prob"] = fair_prob
                    analise_tenis["selected_player"] = info["name"]
            except asyncio.CancelledError:
                if cooldown_claimed is True:
                    release_cooldown(cooldown_key)
                raise
            except AcesAPIError as exc:
                logger.warning("AcesAPI indisponível para análise pré-jogo: %s", exc)
            except Exception as exc:
                logger.warning("Falha na análise pré-jogo de tênis: %s", type(exc).__name__)

        analise_sports = None
        sport_api = esporte.upper()
        if sport_api in ("NBA", "NFL") and _eh_pre_jogo(game):
            try:
                analise_sports = await analisar_confronto(sport_api, home_team, away_team)
                if analise_sports.get("status") != "ok":
                    logger.info(
                        "Análise ESPN não concluiu para %s x %s: %s",
                        home_team, away_team, analise_sports.get("status"),
                    )
                    analise_sports = None
            except asyncio.CancelledError:
                if cooldown_claimed is True:
                    release_cooldown(cooldown_key)
                raise
            except SportsDataError as exc:
                logger.warning("Feed ESPN indisponível para análise %s: %s", sport_api, exc)
            except Exception as exc:
                logger.warning("Falha na análise ESPN (%s): %s", sport_api, type(exc).__name__)

        try:
            enviado = await send_arbitrage_alert(
                game, info, info["odds"], fair_prob, ev_data, pm_market, token_id,
                tennis_analysis=analise_tenis,
                sports_analysis=analise_sports,
                reference_data=reference_data,
            )
        except asyncio.CancelledError:
            if cooldown_claimed is True:
                release_cooldown(cooldown_key)
            raise

        if enviado:
            _last_odds_alert[key] = now
        elif cooldown_claimed is True:
            release_cooldown(cooldown_key)


def find_pm_price(pm_market, target_side, yes_side, home_team, away_team):
    outcomes = pm_market.get("outcomes", [])
    prices = pm_market.get("outcomePrices", [])
    for index, outcome in enumerate(outcomes):
        if index >= len(prices):
            continue
        side = _resolve_side(outcome, home_team, away_team)
        if side == target_side:
            try:
                price = float(prices[index])
                return price if math.isfinite(price) else None
            except (TypeError, ValueError):
                return None

    normalized_outcomes = [normalize_team_name(value) for value in outcomes]
    if "yes" in normalized_outcomes and "no" in normalized_outcomes and yes_side:
        yes_index = normalized_outcomes.index("yes")
        no_index = normalized_outcomes.index("no")
        selected_index = yes_index if target_side == yes_side else no_index
        try:
            price = float(prices[selected_index])
            return price if math.isfinite(price) else None
        except (IndexError, TypeError, ValueError):
            return None
    return None


async def send_arbitrage_alert(game, info, pinnacle_odds, fair_prob, ev_data, pm_market, token_id=None, tennis_analysis=None, sports_analysis=None, reference_data=None):
    try:
        slug = pm_market.get("slug")
        link = (
            config.POLYMARKET_BASE_URL + "/event/" + slug
            if slug else config.POLYMARKET_BASE_URL
        )
        # A classificação mede preço/liquidez/execução; não é probabilidade de acerto.
        qualidade = classificar_qualidade_odds(
            ev_data,
            minimum_edge_pct=config.ODDS_EDGE_THRESHOLD * 100,
            max_spread_pct=config.ODDS_MAX_SPREAD_PCT,
            max_slippage_pct=config.ODDS_MAX_SLIPPAGE_PCT,
            stake_usd=ev_data["stake_usd"],
            max_book_age_seconds=config.ODDS_MAX_BOOK_AGE_SECONDS,
        )
        placar = formatar_placar_evento(pm_market)
        tennis_analysis_text = ""
        if tennis_analysis and tennis_analysis.get("status") == "ok":
            tennis_analysis_text = (
                "\n\n" + formatar_analise_matchup(
                    tennis_analysis,
                    reference_prob=tennis_analysis.get("reference_prob"),
                    selected_player=tennis_analysis.get("selected_player"),
                ) + "\n"
            )
        sports_analysis_text = ""
        if sports_analysis and sports_analysis.get("status") == "ok":
            sports_analysis_text = "\n\n" + formatar_analise_sports(sports_analysis) + "\n"

        odd_decimal = formatar_odd_decimal(pinnacle_odds) if pinnacle_odds is not None else "—"
        contrato = float(ev_data["average_price"])
        retorno_contrato = multiplicador_bruto_contrato(contrato)
        linhas = [
            "🎯 OPORTUNIDADE DE VALOR  ·  ODDS VALUE",
            "━━━━━━━━━━━━━━━━━━━━",
            f"{game.get('home_team', '')}  x  {game.get('away_team', '')}",
            f"{pm_market.get('_sport') or pm_market.get('sport') or 'Esporte'}",
            f"📌 {info['name']}",
            (
                f"Pinnacle (odd decimal): {odd_decimal}  ·  Consenso sem vig: {fair_prob * 100:.1f}%"
                + (
                    f"  ·  {reference_data['source_count']} casas"
                    f"  ·  dispersão {reference_data['dispersion_pct']:.1f} p.p."
                    if reference_data else ""
                )
            ),
            f"Polymarket: preço {contrato:.3f}"
            + (f"  ·  retorno bruto {retorno_contrato}" if retorno_contrato else ""),
            f"💰 EV líquido: {ev_data['net_ev_pct']:+.1f}%  ·  Stake: ${ev_data['stake_usd']:.2f}",
            f"Lucro esperado: ${ev_data['net_profit_usd']:+.2f}",
            "",
            f"🧭 Execução: {qualidade['label']} ({qualidade['score']}/{qualidade['max_score']})",
            f"Spread {ev_data.get('spread_pct', 0):.2f}%  ·  Slippage {ev_data.get('slippage_pct', 0):.2f}%",
            f"Taxas ${ev_data.get('fee_usd', 0):.2f}  ·  Profundidade ${ev_data.get('top_ask_depth_usd', 0):,.0f}",
        ]
        if placar:
            linhas.insert(4, f"⏱️ {placar}")
        message = "\n".join(linhas)
        if tennis_analysis_text:
            message += tennis_analysis_text
        if sports_analysis_text:
            message += sports_analysis_text
        message += (
            "\n\nℹ️ Odd Pinnacle é decimal. O multiplicador Polymarket é retorno bruto "
            "do contrato se vencer, antes das taxas. EV não garante execução nem lucro."
        )
        enviado = await send_alert(message, button_url=link, button_label="Ver mercado ↗")
        if enviado:
            record_alert(
                "odds_value", "EV líquido", pm_market, token_id=token_id,
                outcome=info["name"], entry_price=ev_data["average_price"],
                reference_prob=fair_prob, ev_pct=ev_data["net_ev_pct"],
                stake_usd=ev_data["stake_usd"],
                details={"fee_usd": ev_data["fee_usd"], "spread_pct": ev_data["spread_pct"],
                         "slippage_pct": ev_data["slippage_pct"],
                         "gross_shares": ev_data["gross_shares"],
                         "net_shares": ev_data["net_shares"],
                         "quality_label": qualidade["label"],
                         "quality_score": qualidade["score"],
                         "tennis_analysis_included": bool(tennis_analysis),
                         "sports_analysis_included": bool(sports_analysis),
                         "reference_data": reference_data},
            )
            logger.info("Oportunidade Odds Value enviada: %s", info["name"])
        else:
            logger.warning("Telegram não confirmou o alerta Odds Value: %s", info["name"])
        return bool(enviado)
    except Exception as exc:
        logger.error("Erro ao enviar alerta Odds Value: %s", type(exc).__name__)
        return False
