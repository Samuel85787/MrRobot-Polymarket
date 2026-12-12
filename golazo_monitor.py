"""Live Golazo44 / 4casters market monitor.

The streaming API publishes changes to resting offers, not individual matched
trades. Alerts therefore describe quote movements and visible open orders.
"""
import asyncio
import json
import logging
import random
import time
from itertools import count

import websockets

import config
from alert_history import claim_cooldown, record_alert
from golazo_api import (
    american_odds_to_decimal,
    american_odds_to_probability,
    best_order,
    fetch_market_snapshot,
    format_american_odds,
    normalize_stream_runner,
    runner_key_for_update,
)
from health_status import set_service
from price_tracker import PriceTracker
from telegram_notifier import send_alert

logger = logging.getLogger(__name__)


def _number(value, default=0.0):
    try:
        number = float(value)
        return number if number == number and abs(number) != float("inf") else default
    except (TypeError, ValueError):
        return default


class GolazoMonitor:
    def __init__(self, snapshot=None):
        snapshot = snapshot if isinstance(snapshot, dict) else {
            "markets": snapshot or [], "games": [], "leagues": []
        }
        self.markets = []
        self.games = {}
        self.market_by_key = {}
        self.leagues = list(snapshot.get("leagues") or [])
        self.connected = False
        self._ws = None

        self.tracker = PriceTracker(
            threshold=config.PRICE_SPIKE_THRESHOLD,
            window=config.PRICE_SPIKE_WINDOW,
            min_samples=config.MIN_SPIKE_SAMPLES,
        )
        self.last_best = {}
        self.order_signatures = {}
        self.last_alert_time = {}
        self.alert_queue = asyncio.PriorityQueue(maxsize=config.ALERT_QUEUE_MAXSIZE)
        self._alert_sequence = count()
        self.alert_queue_skipped = 0
        self.update_snapshot(snapshot)

    def update_snapshot(self, snapshot):
        if not isinstance(snapshot, dict):
            return
        for game in snapshot.get("games") or []:
            if isinstance(game, dict) and game.get("id"):
                self.games[str(game["id"])] = game

        next_markets = {}
        for market in snapshot.get("markets") or []:
            if not isinstance(market, dict):
                continue
            key = str(market.get("_runner_key") or "")
            if not key:
                continue
            next_markets[key] = market
            game_id = str(market.get("game_id") or "")
            if game_id and isinstance(market.get("_game"), dict):
                self.games[game_id] = market["_game"]

            quote = best_order(market.get("_orders"))
            if quote:
                try:
                    probability = american_odds_to_probability(quote.get("odds"))
                    self.tracker.add_price(key, probability)
                    self.last_best[key] = quote
                except (TypeError, ValueError):
                    self.last_best.pop(key, None)
            else:
                self.last_best.pop(key, None)

            # Do not emit a storm of whale alerts just because the initial
            # REST snapshot contains orders already resting on the exchange.
            signatures = {}
            for order in market.get("_orders") or []:
                order_id = str(order.get("id") or "")
                if order_id:
                    signatures[order_id] = self._order_signature(order)
            self.order_signatures[key] = signatures

        self.market_by_key = next_markets
        self.markets = list(next_markets.values())
        active = set(next_markets)
        self.last_best = {key: value for key, value in self.last_best.items() if key in active}
        self.order_signatures = {
            key: value for key, value in self.order_signatures.items() if key in active
        }
        self.tracker.remove_tokens(active)
        if snapshot.get("leagues"):
            self.leagues = list(dict.fromkeys(snapshot["leagues"]))

    @staticmethod
    def _order_signature(order):
        return (
            str(order.get("odds") or ""),
            str(order.get("bet") or ""),
            str(order.get("sumUntaken") or ""),
            str(order.get("takenRatio") or ""),
        )

    def _should_alert(self, key, cooldown_seconds):
        now = time.time()
        last = self.last_alert_time.get(key)
        if last is not None and now - last < cooldown_seconds:
            return False
        allowed = claim_cooldown(f"golazo:{key}", cooldown_seconds, now=now)
        if allowed is None:
            self.last_alert_time[key] = now
            return True
        self.last_alert_time[key] = now
        return bool(allowed)

    def _queue_alert(self, priority, callback, args):
        try:
            self.alert_queue.put_nowait((priority, next(self._alert_sequence), callback, args))
            return True
        except asyncio.QueueFull:
            self.alert_queue_skipped += 1
            set_service(
                "alert_dispatch", "warning",
                f"fila cheia · {self.alert_queue_skipped} alertas Golazo ignorados",
            )
            return False

    async def processar_fila_alertas(self):
        while True:
            try:
                priority, sequence, callback, args = await self.alert_queue.get()
                try:
                    await callback(*args)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("Falha ao entregar alerta Golazo: %s", type(exc).__name__)
                finally:
                    self.alert_queue.task_done()
                    set_service(
                        "alert_dispatch", "ok",
                        f"fila {self.alert_queue.qsize()}/{config.ALERT_QUEUE_MAXSIZE}",
                    )
            except asyncio.CancelledError:
                raise

    def _game_for_market(self, market):
        game_id = str(market.get("game_id") or "")
        return self.games.get(game_id) or market.get("_game") or {}

    def _event_title(self, market):
        game = self._game_for_market(market)
        return str(game.get("eventName") or market.get("eventName")
                   or market.get("question") or "Evento não identificado")

    def _score_text(self, market):
        game = self._game_for_market(market)
        participants = game.get("participants") or []
        score = []
        for participant in participants:
            if not isinstance(participant, dict):
                continue
            name = participant.get("shortName") or participant.get("longName")
            points = participant.get("score")
            if name is not None and points is not None:
                score.append(f"{name} {points}")
        parts = []
        if game.get("live"):
            parts.append("AO VIVO")
        elif game.get("ended") or game.get("messageType") == "marketClosed":
            parts.append("ENCERRADO")
        if score:
            parts.append(" x ".join(score))
        if game.get("periodName"):
            parts.append(str(game["periodName"]))
        return " | ".join(parts) if parts else None

    def _market_caption(self, market):
        sport = market.get("_sport") or market.get("sport") or "Esporte"
        selection = market.get("_selection") or "Seleção"
        market_type = str(market.get("_market_type") or "").replace("_", " ").title()
        line = market.get("_line")
        suffix = f" · linha {line}" if line is not None else ""
        return f"{selection} · {sport} · {market_type}{suffix}"

    def _process_runner(self, market, from_stream=False):
        if not isinstance(market, dict) or market.get("closed") or market.get("_market_closed"):
            return
        key = str(market.get("_runner_key") or "")
        if not key:
            return
        orders = market.get("_orders") or []
        quote = best_order(orders)
        if not quote:
            self.last_best.pop(key, None)
            self.order_signatures[key] = {}
            return

        previous_quote = self.last_best.get(key)
        try:
            probability = american_odds_to_probability(quote.get("odds"))
        except (TypeError, ValueError):
            return

        result = self.tracker.add_price(key, probability)
        if result and previous_quote:
            event_type, previous_ema, new_probability, change_pct = result
            direction = "SHORTENED" if change_pct > 0 else "DRIFTED"
            if self._should_alert(f"price:{key}", config.SPIKE_COOLDOWN_SECONDS):
                self._queue_alert(
                    1, self.enviar_alerta_movimento,
                    (market, previous_quote, quote, change_pct, direction),
                )

        self.last_best[key] = quote
        if from_stream and config.ENABLE_WHALE_ALERTS:
            self._detect_large_orders(market, orders)

    def _detect_large_orders(self, market, orders):
        key = str(market.get("_runner_key") or "")
        signatures = self.order_signatures.setdefault(key, {})
        current_signatures = {}
        open_interest = _number(market.get("openInterest"))
        for order in orders:
            if not isinstance(order, dict):
                continue
            if order.get("mockOrder") is True or str(order.get("mockOrder", "")).lower() == "true":
                continue
            order_id = str(order.get("id") or "")
            if not order_id:
                continue
            signature = self._order_signature(order)
            current_signatures[order_id] = signature
            if signatures.get(order_id) == signature:
                continue

            bet = _number(order.get("bet"))
            remaining_raw = order.get("sumUntaken")
            remaining = _number(remaining_raw, bet) if remaining_raw is not None else bet
            visible_size = max(0.0, remaining)
            impact = bet / open_interest if open_interest > 0 else 0.0
            if visible_size <= 0:
                continue
            is_large = visible_size >= config.MIN_BET_AMOUNT
            is_material = (
                visible_size >= config.MIN_IMPACT_BET_AMOUNT
                and impact >= config.WHALE_LIQUIDITY_RATIO
            )
            if not is_large and not is_material:
                continue

            if not self._should_alert(f"order:{order_id}", config.WHALE_COOLDOWN_SECONDS):
                continue
            reason = (
                f"oferta ainda disponível de USD {visible_size:,.2f}"
                if is_large else f"impacto de {impact * 100:.1f}% do open interest"
            )
            self._queue_alert(
                0, self.enviar_alerta_ordem,
                (market, order, bet, remaining, impact, reason),
            )

        self.order_signatures[key] = current_signatures

    async def enviar_alerta_movimento(
        self, market, old_order, new_order, change_pct, direction,
    ):
        old_american = _number(old_order.get("odds"), 0)
        new_american = _number(new_order.get("odds"), 0)
        try:
            old_decimal = american_odds_to_decimal(old_american)
            new_decimal = american_odds_to_decimal(new_american)
            old_probability = 1 / old_decimal
            new_probability = 1 / new_decimal
        except (TypeError, ValueError):
            return False

        arrow = "📉" if direction == "SHORTENED" else "📈"
        title = "ODDS ENCURTARAM" if direction == "SHORTENED" else "ODDS ALONGARAM"
        lines = [
            f"{arrow} {title} · GOLAZO44",
            "━━━━━━━━━━━━━━━━━━━━",
            self._event_title(market),
            self._market_caption(market),
            f"Odds americanas: {format_american_odds(old_american)} → {format_american_odds(new_american)}",
            f"Odds decimais: {old_decimal:.2f} → {new_decimal:.2f}",
            (
                f"Prob. implícita: {old_probability * 100:.1f}% → "
                f"{new_probability * 100:.1f}% ({change_pct * 100:+.1f}%)"
            ),
        ]
        score = self._score_text(market)
        if score:
            lines.append(f"🏟️ {score}")
        lines.extend([
            "",
            "Movimento calculado a partir da melhor oferta visível no Price Feed.",
            "Oferta disponível não significa aposta correspondida.",
        ])
        sent = await send_alert(
            "\n".join(lines),
            button_url=config.GOLAZO_SITE_URL,
            button_label="Abrir Golazo44 ↗",
        )
        if sent:
            history_market = dict(market)
            history_market["id"] = market.get("game_id") or market.get("id")
            record_alert(
                "golazo_price_move", direction, history_market,
                outcome=market.get("_selection"),
                entry_price=new_probability,
                details={
                    "old_american_odds": old_american,
                    "new_american_odds": new_american,
                    "old_decimal_odds": old_decimal,
                    "new_decimal_odds": new_decimal,
                    "implied_probability_change_pct": change_pct * 100,
                    "runner_key": market.get("_runner_key"),
                },
            )
        return bool(sent)

    async def enviar_alerta_ordem(
        self, market, order, bet, remaining, impact, reason,
    ):
        try:
            american = float(order.get("odds"))
            decimal = american_odds_to_decimal(american)
        except (TypeError, ValueError):
            american, decimal = 0, 0
        lines = [
            "🐋 ORDEM DE GRANDE VOLUME · GOLAZO44",
            "━━━━━━━━━━━━━━━━━━━━",
            self._event_title(market),
            self._market_caption(market),
            f"Odds oferecidas: {format_american_odds(american)}"
            + (f" · decimal {decimal:.2f}" if decimal else ""),
            f"Valor original (campo bet): USD {bet:,.2f}",
            f"Stake ainda disponível (sumUntaken): USD {remaining:,.2f}",
        ]
        if impact > 0:
            lines.append(
                f"Open interest do jogo: USD {_number(market.get('openInterest')):,.2f}"
                f" · impacto {impact * 100:.1f}%"
            )
        lines.extend([
            f"ⓘ {reason}",
            "",
            "Isto é uma oferta em aberto visível para esta conta, não uma aposta já correspondida.",
        ])
        sent = await send_alert(
            "\n".join(lines),
            button_url=config.GOLAZO_SITE_URL,
            button_label="Abrir Golazo44 ↗",
        )
        if sent:
            history_market = dict(market)
            history_market["id"] = market.get("game_id") or market.get("id")
            record_alert(
                "golazo_large_order", "resting_order", history_market,
                outcome=market.get("_selection"),
                entry_price=(1 / decimal) if decimal else None,
                stake_usd=bet,
                details={
                    "order_id": order.get("id"),
                    "american_odds": american,
                    "decimal_odds": decimal,
                    "sum_untaken": remaining,
                    "open_interest_impact_pct": impact * 100,
                    "runner_key": market.get("_runner_key"),
                },
            )
        return bool(sent)

    async def _handle_order_update(self, payload):
        game_id = str(payload.get("gameID") or "")
        if not game_id:
            return
        game = self.games.get(game_id) or {
            "id": game_id,
            "league": payload.get("league"),
            "sport": payload.get("sport"),
            "eventName": payload.get("eventName"),
            "live": payload.get("live", False),
        }
        market = normalize_stream_runner(payload, game)
        key = str(market.get("_runner_key") or runner_key_for_update(payload))
        existing = self.market_by_key.get(key)
        if existing:
            existing.update(market)
            existing["_orders"] = payload.get("sideOrders") or []
            market = existing
        else:
            if len(self.market_by_key) >= config.MAX_MARKETS_TO_MONITOR:
                set_service(
                    "golazo_rest", "warning",
                    f"limite de {config.MAX_MARKETS_TO_MONITOR} seleções atingido",
                )
                return
            self.market_by_key[key] = market
            self.markets.append(market)
        if not market.get("openInterest") and game.get("openInterest") is not None:
            market["openInterest"] = game.get("openInterest")
        self._process_runner(market, from_stream=True)

    def _handle_game_update(self, payload):
        game_id = str(payload.get("id") or payload.get("gameID") or "")
        if not game_id:
            return
        previous = self.games.get(game_id, {})
        merged = dict(previous)
        merged.update(payload)
        closed = bool(merged.get("ended")) or merged.get("messageType") == "marketClosed"
        if merged.get("messageType") == "marketOpen" and not merged.get("ended"):
            closed = False
        merged["_market_closed"] = closed
        self.games[game_id] = merged
        for market in self.markets:
            if str(market.get("game_id") or "") == game_id:
                market["_game"] = merged
                market["closed"] = bool(merged.get("ended"))
                market["_market_closed"] = closed
                market["active"] = not closed

    def _handle_volume_update(self, payload):
        game_id = str(payload.get("gameID") or "")
        if not game_id:
            return
        game = dict(self.games.get(game_id) or {})
        game["matchedVolume"] = payload.get("matchedVolume")
        game["live"] = payload.get("live", game.get("live", False))
        self.games[game_id] = game
        for market in self.markets:
            if str(market.get("game_id") or "") == game_id:
                market["matchedVolume"] = payload.get("matchedVolume")
                market["_game"] = game

    async def handle_message(self, raw):
        try:
            message = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return
        if not isinstance(message, list) or len(message) != 2:
            return
        message_type, payload = message
        if not isinstance(payload, dict):
            return
        if message_type == "orderUpdate":
            await self._handle_order_update(payload)
        elif message_type == "gameUpdate":
            self._handle_game_update(payload)
        elif message_type == "matchedVolumeUpdate":
            self._handle_volume_update(payload)

    async def refresh_markets_loop(self):
        while True:
            try:
                await asyncio.sleep(config.MARKET_REFRESH_SECONDS)
                snapshot = await fetch_market_snapshot()
                if snapshot is None:
                    logger.warning("Snapshot Golazo incompleto; preservando estado atual")
                    continue
                self.update_snapshot(snapshot)
                set_service("golazo_rest", "ok", f"{len(self.markets)} seleções carregadas")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                set_service("golazo_rest", "error", type(exc).__name__)
                logger.warning("Erro no refresh Golazo: %s", type(exc).__name__)

    async def run(self):
        refresh_task = asyncio.create_task(self.refresh_markets_loop())
        alert_worker_task = asyncio.create_task(self.processar_fila_alertas())
        reconnect_delay = 1.0
        try:
            while True:
                connected_at = None
                try:
                    async with websockets.connect(
                        config.GOLAZO_PRICE_WS_URL,
                        extra_headers={"Authorization": config.GOLAZO_API_KEY},
                        ping_interval=20,
                        ping_timeout=30,
                        close_timeout=10,
                        open_timeout=20,
                    ) as ws:
                        self._ws = ws
                        self.connected = True
                        connected_at = time.monotonic()
                        if not self.leagues:
                            raise RuntimeError(
                                "Price Feed sem ligas selecionadas; configure GOLAZO_LEAGUES."
                            )
                        subscription = {
                            "type": "subscribe",
                            "gameIDs": [],
                            "leagueIDs": self.leagues,
                            "sportIDs": [],
                            "replace": True,
                        }
                        await ws.send(json.dumps(subscription))
                        set_service(
                            "golazo_ws", "ok",
                            f"Price Feed conectado · {len(self.leagues)} ligas",
                        )
                        logger.info("Golazo Price Feed conectado (%s ligas)", len(self.leagues))
                        async for raw in ws:
                            await self.handle_message(raw)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    set_service("golazo_ws", "error", type(exc).__name__)
                    logger.warning("Falha WebSocket Golazo: %s", type(exc).__name__)
                finally:
                    connected_seconds = (
                        time.monotonic() - connected_at if connected_at is not None else 0.0
                    )
                    self.connected = False
                    self._ws = None
                    if connected_seconds >= 30:
                        reconnect_delay = 1.0
                    set_service("golazo_ws", "warning", "desconectado; tentando reconectar")

                wait = reconnect_delay + random.uniform(0.0, 0.25)
                await asyncio.sleep(wait)
                reconnect_delay = min(30.0, max(1.0, reconnect_delay * 2.0))
        finally:
            self.connected = False
            self._ws = None
            for task in (alert_worker_task, refresh_task):
                task.cancel()
            await asyncio.gather(alert_worker_task, refresh_task, return_exceptions=True)
