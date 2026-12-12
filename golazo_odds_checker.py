"""Odds Value integration using The Odds API as reference and Golazo resting offers."""
import asyncio
import logging
import math
import time

import aiohttp

import config
import odds_checker as reference
from alert_history import claim_cooldown, record_alert, release_cooldown
from golazo_api import (
    american_odds_to_decimal,
    fetch_current_user,
    get_commission_rate,
    best_order,
)
from health_status import record_latency, set_service
from telegram_notifier import send_alert

logger = logging.getLogger(__name__)
_last_alert = {}


def calcular_ev_liquido_golazo(fair_probability, american_odds, stake, commission_rate):
    """Expected net P&L after the exchange's taker commission, in percent."""
    probability = float(fair_probability)
    stake = float(stake)
    rate = float(commission_rate)
    decimal = american_odds_to_decimal(american_odds)
    if not math.isfinite(probability) or not 0 < probability < 1:
        raise ValueError("A probabilidade justa deve estar entre 0 e 1.")
    if not math.isfinite(stake) or stake <= 0:
        raise ValueError("A stake precisa ser finita e positiva.")
    if not 0 <= rate <= 1:
        raise ValueError("A comissão precisa estar entre 0 e 1.")

    to_win = stake * (decimal - 1.0)
    fee_win = rate * to_win
    fee_loss = rate * min(stake, to_win)
    profit_if_win = to_win - fee_win
    loss_if_lose = stake + fee_loss
    expected_profit = probability * profit_if_win - (1.0 - probability) * loss_if_lose
    return {
        "decimal_odds": decimal,
        "stake_usd": stake,
        "to_win_usd": to_win,
        "fee_if_win_usd": fee_win,
        "fee_if_lose_usd": fee_loss,
        "expected_profit_usd": expected_profit,
        "net_ev_pct": expected_profit / stake * 100.0,
    }


def _game_teams(market):
    game = market.get("_game") or {}
    home = away = ""
    for participant in game.get("participants") or []:
        if not isinstance(participant, dict):
            continue
        role = str(participant.get("homeAway") or "").lower()
        name = str(participant.get("longName") or participant.get("shortName") or "").strip()
        if role == "home":
            home = name
        elif role == "away":
            away = name
    return home, away


def _available_size(order):
    remaining = reference._safe_metric(order.get("sumUntaken"))
    if remaining is not None:
        return remaining
    bet = reference._safe_metric(order.get("bet"))
    return bet or 0.0


async def _send_golazo_value_alert(
    game, market, info, fair_probability, reference_data, order,
    ev_data, commission_rate, tennis_analysis=None, sports_analysis=None,
):
    try:
        home, away = _game_teams(market)
        quote = float(order.get("odds"))
        decimal = ev_data["decimal_odds"]
        sources = reference_data.get("source_count", 0)
        dispersion = reference_data.get("dispersion_pct", 0.0)
        event_title = str(game.get("home_team") or home) + " x " + str(game.get("away_team") or away)

        lines = [
            "🎯 OPORTUNIDADE DE VALOR · GOLAZO44",
            "━━━━━━━━━━━━━━━━━━━━",
            event_title,
            str(market.get("_sport") or "Esporte"),
            f"📌 {info['name']}",
            (
                f"Consenso sem vig: {fair_probability * 100:.1f}%"
                f" · {sources} casas · dispersão {dispersion:.1f} p.p."
            ),
            f"Golazo: {quote:+.0f} (decimal {decimal:.2f})",
            (
                f"💰 EV líquido: {ev_data['net_ev_pct']:+.2f}%"
                f" · stake: USD {ev_data['stake_usd']:.2f}"
            ),
            f"Lucro esperado: USD {ev_data['expected_profit_usd']:+.2f}",
            (
                f"Comissão taker: {commission_rate * 100:.2f}%"
                f" · oferta disponível estimada: USD {_available_size(order):,.2f}"
            ),
        ]

        if tennis_analysis and tennis_analysis.get("status") == "ok":
            from tennis_api import formatar_analise_matchup
            lines.extend(["", formatar_analise_matchup(
                tennis_analysis,
                reference_prob=tennis_analysis.get("reference_prob"),
                selected_player=tennis_analysis.get("selected_player"),
            )])
        if sports_analysis and sports_analysis.get("status") == "ok":
            from espn_sports import formatar_analise as formatar_analise_sports
            lines.extend(["", formatar_analise_sports(sports_analysis)])

        lines.extend([
            "",
            "ℹ️ Odd de referência é decimal; Golazo fornece odd americana.",
            "A comissão é estimada pela taxa da conta. Oferta em aberto pode mudar ou ser retirada.",
        ])
        sent = await send_alert(
            "\n".join(lines),
            button_url=config.GOLAZO_SITE_URL,
            button_label="Ver oferta na Golazo ↗",
        )
        if sent:
            record_alert(
                "golazo_odds_value", "Golazo EV líquido", market,
                outcome=info["name"],
                entry_price=1.0 / decimal,
                reference_prob=fair_probability,
                ev_pct=ev_data["net_ev_pct"],
                stake_usd=ev_data["stake_usd"],
                details={
                    "provider": "golazo44",
                    "american_odds": quote,
                    "decimal_odds": decimal,
                    "commission_rate": commission_rate,
                    "expected_profit_usd": ev_data["expected_profit_usd"],
                    "available_size": _available_size(order),
                    "reference_data": reference_data,
                    "order_id": order.get("id"),
                },
            )
        return bool(sent)
    except Exception as exc:
        logger.warning("Falha ao enviar Odds Value Golazo: %s", type(exc).__name__)
        return False


async def _process_odds_game(game, markets, sport_name, session, commission_rate):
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

    reference_map = reference.calcular_consenso_bookmakers(game, home_team, away_team)
    if reference_map is None:
        return

    for market in markets:
        if market.get("_sport") != sport_name:
            continue
        # "no" is the opposite side of this binary selection, not the team's backing odd.
        if market.get("_outcome_side") != "yes":
            continue
        if str(market.get("_market_type") or "").lower() != "moneyline":
            continue
        selected_name = str(market.get("_selection") or "")
        reference_side = reference._resolve_side(selected_name, home_team, away_team)
        if reference_side not in {"home", "away"}:
            continue

        exchange_game = {
            "question": market.get("question") or market.get("eventName"),
            "startDate": market.get("startDate"),
            "events": [{"title": market.get("eventName"), "startDate": market.get("startDate")}],
        }
        if not reference.teams_match(
            home_team, away_team, exchange_game["question"], exchange_game,
            game.get("commence_time"),
        ):
            continue

        reference_data = reference_map.get(reference_side)
        if not reference_data:
            continue
        fair_probability = reference_data["consensus_prob"]
        orders = market.get("_orders") or []
        order = best_order(orders)
        if not order:
            continue

        try:
            available = _available_size(order)
            stake = float(config.ODDS_ESTIMATED_STAKE_USD)
            if available + 1e-8 < stake:
                continue
            ev_data = calcular_ev_liquido_golazo(
                fair_probability, order.get("odds"), stake, commission_rate
            )
        except (TypeError, ValueError):
            continue
        if not ev_data or ev_data["net_ev_pct"] < config.ODDS_EDGE_THRESHOLD * 100:
            continue

        event_key = (
            f"{game.get('id', '')}:{side}:{market.get('_runner_key', '')}"
        )
        now = time.monotonic()
        last = _last_alert.get(event_key)
        if last is not None and now - last < config.ODDS_COOLDOWN_SECONDS:
            continue
        cooldown_key = f"odds:golazo:{event_key}"
        claimed = claim_cooldown(cooldown_key, config.ODDS_COOLDOWN_SECONDS)
        if claimed is False:
            _last_alert[event_key] = now
            continue

        tennis_analysis = None
        sport_api = str(market.get("_sport") or "").upper()
        if sport_api in ("TÊNIS ATP", "TÊNIS WTA") and reference._eh_pre_jogo(game):
            if config.ACESAPI_AUTO_ANALYSIS_ENABLED:
                from tennis_api import analisar_matchup
                try:
                    league = "wta" if sport_api == "TÊNIS WTA" else "tennis"
                    tennis_analysis = await analisar_matchup(
                        home_team, away_team, league=league,
                    )
                    if tennis_analysis.get("status") == "ok":
                        tennis_analysis["reference_prob"] = fair_probability
                        tennis_analysis["selected_player"] = (
                            home_team if side == "home" else away_team
                        )
                    else:
                        tennis_analysis = None
                except asyncio.CancelledError:
                    if claimed is True:
                        release_cooldown(cooldown_key)
                    raise
                except Exception as exc:
                    logger.warning("AcesAPI não concluiu a análise: %s", type(exc).__name__)

        sports_analysis = None
        if sport_api in ("NBA", "NFL") and reference._eh_pre_jogo(game):
            from espn_sports import SportsDataError, analisar_confronto
            try:
                sports_analysis = await analisar_confronto(sport_api, home_team, away_team)
                if sports_analysis.get("status") != "ok":
                    sports_analysis = None
            except asyncio.CancelledError:
                if claimed is True:
                    release_cooldown(cooldown_key)
                raise
            except Exception as exc:
                logger.warning("ESPN não concluiu a análise: %s", type(exc).__name__)

        sent = await _send_golazo_value_alert(
            game, market,
            {"name": selected_name},
            fair_probability, reference_data, order, ev_data, commission_rate,
            tennis_analysis=tennis_analysis, sports_analysis=sports_analysis,
        )
        if sent:
            _last_alert[event_key] = now
        elif claimed is True:
            release_cooldown(cooldown_key)


async def _check_sport(session, sport_key, sport_name, markets, commission_rate):
    url = f"{reference.ODDS_API_BASE}/sports/{sport_key}/odds/"
    params = {
        "apiKey": config.ODDS_API_KEY,
        "regions": "eu",
        "markets": "h2h",
        "oddsFormat": "decimal",
    }
    started = time.monotonic()
    try:
        async with session.get(url, params=params) as response:
            reference.atualizar_quota(response.headers)
            if response.status != 200:
                try:
                    payload = await response.json()
                except (aiohttp.ClientError, ValueError):
                    payload = None
                detail = reference._safe_api_error_message(payload)
                set_service(
                    "odds_api", "error",
                    f"{sport_name}: HTTP {response.status}" + (f": {detail}" if detail else ""),
                )
                return
            data = await response.json()
            if not isinstance(data, list):
                set_service("odds_api", "error", f"{sport_name}: resposta inválida")
                return
            set_service("odds_api", "ok", f"{sport_name}: {len(data)} eventos consultados")
            for game in data:
                if isinstance(game, dict) and game.get("bookmakers"):
                    await _process_odds_game(game, markets, sport_name, session, commission_rate)
    except asyncio.CancelledError:
        raise
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
        set_service("odds_api", "error", f"{sport_name}: {type(exc).__name__}")
    finally:
        record_latency("odds_api", (time.monotonic() - started) * 1000)


async def check_arbitrage_golazo(markets=None):
    """Compare fresh no-vig odds consensus with Golazo's best visible moneyline offers."""
    if not config.ODDS_API_KEY:
        set_service("odds_api", "warning", "ODDS_API_KEY não configurada")
        return
    if markets is None:
        from golazo_api import fetch_active_markets
        markets = await fetch_active_markets()
    if markets is None:
        set_service("odds_api", "warning", "mercados Golazo indisponíveis")
        return

    try:
        await fetch_current_user()
        commission_rate = get_commission_rate()
        set_service(
            "golazo_account", "ok",
            f"taxa taker {commission_rate * 100:.2f}% · usuário autenticado",
        )
    except Exception as exc:
        commission_rate = float(getattr(config, "GOLAZO_COMMISSION_RATE", 0.01))
        set_service("golazo_account", "warning", "perfil indisponível; taxa configurada usada")
        logger.warning("Não foi possível ler a taxa da conta Golazo: %s", type(exc).__name__)

    timeout = aiohttp.ClientTimeout(total=25, connect=10)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        sports = await reference.discover_supported_sports(session)
        active_categories = reference.categorias_odds_ativas(markets)
        sports = [item for item in sports if item[1] in active_categories]
        sports = reference.selecionar_feeds_para_ciclo(
            sports, config.ODDS_API_MAX_FEEDS_PER_CYCLE
        )
        if not sports:
            set_service("odds_api", "warning", "sem jogos próximos com moneyline no radar")
            return
        for sport_key, sport_name in sports:
            quota = reference.get_quota_status()
            if quota["paused"]:
                set_service(
                    "odds_api", "warning",
                    f"consultas pausadas; {quota['remaining']} créditos restantes",
                )
                break
            await _check_sport(session, sport_key, sport_name, markets, commission_rate)
            await asyncio.sleep(1)
