import asyncio
import datetime
import json
import logging
import math
import re
import random
import statistics
import time
from collections import defaultdict, deque
from itertools import count

import websockets

import config
from gamma_api import fetch_active_markets
from price_tracker import PriceTracker
from sports_score_checker import obter_placar_mercado
from telegram_notifier import send_alert
from market_context import formatar_contexto_mercado
from alert_history import record_alert, claim_cooldown, release_cooldown
from signal_quality import classificar_fluxo, score_anomalia_preco
from health_status import set_service, record_latency
from telegram_ui import multiplicador_bruto_contrato

logger = logging.getLogger(__name__)

WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"


def _next_reconnect_delay(previous_delay, connected_seconds):
    """Fast first retry, exponential backoff for flapping connections."""
    if connected_seconds >= 30:
        return 1.0
    return min(30.0, max(1.0, float(previous_delay) * 2.0))


class PolymarketMonitor:
    def __init__(self, markets):
        self.markets = []
        self.token_to_market = {}
        self.token_to_outcome = {}
        self.connected = False
        self._ws = None
        self._subscribed_assets = set()
        self.order_books = {}
        self.trade_history = defaultdict(deque)
        self.anomaly_trades = defaultdict(lambda: deque(maxlen=5000))
        self.anomaly_started = {}

        self.tracker = PriceTracker(
            threshold=config.PRICE_SPIKE_THRESHOLD,
            window=config.PRICE_SPIKE_WINDOW,
            min_samples=config.MIN_SPIKE_SAMPLES,
        )

        self.last_alert_time = {}
        self.alert_queue = asyncio.PriorityQueue(maxsize=config.ALERT_QUEUE_MAXSIZE)
        self.urgent_overflow = deque()
        self.urgent_overflow_maxsize = config.ALERT_URGENT_OVERFLOW_MAXSIZE
        self._alert_wakeup = asyncio.Event()
        self.pending_alerts = set()
        self._alert_sequence = count()
        self.alert_latency_samples = deque(maxlen=100)
        self.alert_queue_skipped = 0
        self.whale_overflow_direct = 0
        self.whale_overflow_skipped = 0
        self.update_markets(markets)
        set_service(
            "alert_dispatch", "ok",
            f"fila pronta · 0/{config.ALERT_QUEUE_MAXSIZE} · aguardando alertas",
        )

    def update_markets(self, markets):
        self.markets = markets or []
        token_to_market = {}
        token_to_outcome = {}

        for market in self.markets:
            token_ids = market.get("clobTokenIds", [])
            outcomes = market.get("outcomes", [])

            for i, token_id in enumerate(token_ids):
                tid = str(token_id)
                token_to_market[tid] = market
                token_to_outcome[tid] = outcomes[i] if i < len(outcomes) else "Desconhecido"

        self.token_to_market = token_to_market
        self.token_to_outcome = token_to_outcome
        active_tokens = set(token_to_market)
        for token_id in list(self.order_books):
            if token_id not in active_tokens:
                self.order_books.pop(token_id, None)
        for token_id in list(self.trade_history):
            if token_id not in active_tokens:
                self.trade_history.pop(token_id, None)
        for token_id in list(self.anomaly_trades):
            if token_id not in active_tokens:
                self.anomaly_trades.pop(token_id, None)
        self.anomaly_started = {
            token_id: started for token_id, started in self.anomaly_started.items()
            if token_id in active_tokens
        }
        now = time.monotonic()
        for token_id in active_tokens:
            self.anomaly_started.setdefault(token_id, now)
        self.tracker.remove_tokens(active_tokens)

    def dentro_faixa_preco(self, price):
        if not config.FILTER_PRICE_RANGE:
            return True
        return config.MIN_PRICE <= price <= config.MAX_PRICE

    async def sync_subscriptions(self):
        if not self._ws or not self.connected:
            return
        current_assets = set(self.token_to_market.keys())
        novos = sorted(current_assets - self._subscribed_assets)
        removidos = sorted(self._subscribed_assets - current_assets)
        if novos:
            await self._ws.send(json.dumps({"assets_ids": novos, "operation": "subscribe"}))
            self._subscribed_assets.update(novos)
            logger.info("Novos tokens assinados no CLOB: %s", len(novos))
        if removidos:
            await self._ws.send(json.dumps({"assets_ids": removidos, "operation": "unsubscribe"}))
            self._subscribed_assets.difference_update(removidos)
            for token_id in removidos:
                self.order_books.pop(token_id, None)
                self.trade_history.pop(token_id, None)
                self.anomaly_trades.pop(token_id, None)
                self.anomaly_started.pop(token_id, None)

    def update_order_book(self, data):
        token_id = str(data.get("asset_id") or "")
        if not token_id:
            return
        def parse_levels(levels, reverse):
            parsed = []
            for level in levels or []:
                try:
                    price = self.parse_float(level.get("price"))
                    size = self.parse_float(level.get("size"))
                    if 0 < price < 1 and size > 0:
                        parsed.append((price, size))
                except (AttributeError, TypeError):
                    continue
            return sorted(parsed, key=lambda item: item[0], reverse=reverse)
        bids = parse_levels(data.get("bids"), True)
        asks = parse_levels(data.get("asks"), False)
        best_bid = bids[0][0] if bids else None
        best_ask = asks[0][0] if asks else None
        spread = best_ask - best_bid if best_bid is not None and best_ask is not None else None
        self.order_books[token_id] = {
            "best_bid": best_bid, "best_ask": best_ask, "spread": spread,
            "bid_depth_5": sum(size for _, size in bids[:5]),
            "ask_depth_5": sum(size for _, size in asks[:5]),
            "updated_at": time.monotonic(),
            "depth_updated_at": time.monotonic(),
        }

    def update_best_quotes(self, data):
        changes = data.get("price_changes") or [data]
        for change in changes:
            token_id = str(change.get("asset_id") or "")
            book = self.order_books.get(token_id)
            if not book:
                continue
            if "best_bid" in change:
                value = self.parse_float(change.get("best_bid"), None)
                book["best_bid"] = value if value is not None and 0 < value < 1 else None
            if "best_ask" in change:
                value = self.parse_float(change.get("best_ask"), None)
                book["best_ask"] = value if value is not None and 0 < value < 1 else None
            bid, ask = book["best_bid"], book["best_ask"]
            book["spread"] = ask - bid if bid is not None and ask is not None else None
            book["updated_at"] = time.monotonic()

    def formatar_book(self, token_id):
        book = self.order_books.get(str(token_id))
        if not book or time.monotonic() - book["updated_at"] > 120:
            return None

        bid = f"{book['best_bid']:.3f}" if book["best_bid"] is not None else "—"
        ask = f"{book['best_ask']:.3f}" if book["best_ask"] is not None else "—"
        spread = f"{book['spread']:.3f}" if book["spread"] is not None else "—"
        depth_age = time.monotonic() - book.get("depth_updated_at", 0)
        texto = f"Bid {bid}  ·  Ask {ask}  ·  Spread {spread}"
        if depth_age <= 120:
            texto += (
                f"\nProfundidade: {book['bid_depth_5']:.0f} compra / "
                f"{book['ask_depth_5']:.0f} venda tokens"
            )
        else:
            texto += "\nProfundidade: snapshot indisponível"
        return texto

    async def refresh_markets_loop(self):
        while True:
            try:
                await asyncio.sleep(config.MARKET_REFRESH_SECONDS)
                novos_mercados = await fetch_active_markets()
                if novos_mercados is None:
                    logger.warning("Atualizacao Gamma inconclusiva; mantendo mercados atuais")
                    continue
                self.update_markets(novos_mercados)
                set_service("gamma_api", "ok", f"{len(novos_mercados)} mercados carregados")
                await self.sync_subscriptions()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("Erro ao atualizar mercados: %s", e)

    def should_alert(self, key, cooldown_seconds):
        agora = time.time()
        ultimo = self.last_alert_time.get(key)
        if ultimo is not None and agora - ultimo < cooldown_seconds:
            return False

        permitido = claim_cooldown(f"clob:{key}", cooldown_seconds, now=agora)
        if permitido is None:
            # Fallback in-memory if SQLite is temporarily unavailable.
            self.last_alert_time[key] = agora
            return True

        # Cache the local decision so each trade does not open SQLite.
        self.last_alert_time[key] = agora
        return permitido

    def enfileirar_alerta(self, key, priority, callback, args, received_at=None):
        """Queue alerts without blocking the CLOB reader or spawning unbounded tasks."""
        if key in self.pending_alerts:
            return True
        received_at = float(received_at if received_at is not None else time.monotonic())
        enqueued_at = time.monotonic()
        job = (
            int(priority),
            next(self._alert_sequence),
            received_at,
            enqueued_at,
            key,
            callback,
            tuple(args),
        )
        self.pending_alerts.add(key)
        try:
            self.alert_queue.put_nowait(job)
        except asyncio.QueueFull:
            if priority == 0 and len(self.urgent_overflow) < self.urgent_overflow_maxsize:
                # A bounded emergency deque keeps whale alerts ahead of ordinary queued alerts.
                self.urgent_overflow.append(job)
                self.whale_overflow_direct += 1
                self._alert_wakeup.set()
                set_service(
                    "alert_dispatch", "warning",
                    f"fila principal cheia; {len(self.urgent_overflow)} baleia(s) na fila urgente",
                )
                return True

            self.alert_queue_skipped += 1
            if priority == 0:
                self.whale_overflow_skipped += 1
            self.pending_alerts.discard(key)
            self.last_alert_time.pop(key, None)
            release_cooldown(f"clob:{key}")
            set_service(
                "alert_dispatch", "warning",
                "fila urgente cheia; sinal liberado para nova tentativa"
                if priority == 0 else
                "fila cheia; oscilação liberada para nova tentativa",
            )
            logger.warning(
                "Fila de alertas cheia; sinal %s liberado para nova tentativa",
                "urgente" if priority == 0 else "normal",
            )
            return False

        self._alert_wakeup.set()
        set_service(
            "alert_dispatch", "ok",
            f"{self.alert_queue.qsize() + len(self.urgent_overflow)} alerta(s) aguardando envio",
        )
        return True

    async def _entregar_alerta(self, job):
        priority, sequence, received_at, enqueued_at, key, callback, args = job
        pre_queue_ms = max(0, int((enqueued_at - received_at) * 1000))
        queue_wait_ms = max(0, int((time.monotonic() - enqueued_at) * 1000))
        pipeline_started = time.monotonic()
        entregue = False
        try:
            entregue = bool(await callback(*args, latency_ms=queue_wait_ms))
            if not entregue:
                logger.warning("Alerta %s não confirmado pelo Telegram; cooldown liberado", key)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Falha no dispatcher de alertas (%s): %s", key, type(exc).__name__)
        finally:
            pipeline_ms = max(0, int((time.monotonic() - pipeline_started) * 1000))
            total_ms = max(0, int((time.monotonic() - received_at) * 1000))
            self._record_alert_latency(
                pre_queue_ms=pre_queue_ms,
                queue_wait_ms=queue_wait_ms,
                pipeline_ms=pipeline_ms,
                total_ms=total_ms,
                delivered=entregue,
                alert_type="baleia" if priority == 0 else "oscilação",
            )
            if not entregue:
                self.last_alert_time.pop(key, None)
                release_cooldown(f"clob:{key}")
            self.pending_alerts.discard(key)

    @staticmethod
    def _latency_percentile(samples, field, percentile):
        values = sorted(sample[field] for sample in samples)
        if not values:
            return 0
        index = max(0, math.ceil(len(values) * percentile) - 1)
        return values[min(index, len(values) - 1)]

    def _record_alert_latency(
        self, pre_queue_ms, queue_wait_ms, pipeline_ms, total_ms, delivered,
        alert_type="alerta",
    ):
        sample = {
            "pre_queue_ms": max(0, int(pre_queue_ms)),
            "queue_wait_ms": max(0, int(queue_wait_ms)),
            "pipeline_ms": max(0, int(pipeline_ms)),
            "total_ms": max(0, int(total_ms)),
            "delivered": bool(delivered),
        }
        self.alert_latency_samples.append(sample)
        record_latency("clob_alert_total", total_ms)
        record_latency("telegram_delivery", pipeline_ms)
        samples = list(self.alert_latency_samples)
        count_samples = len(samples)
        sent = sum(1 for item in samples if item["delivered"])
        p50_total = self._latency_percentile(samples, "total_ms", 0.50)
        p95_total = self._latency_percentile(samples, "total_ms", 0.95)
        p95_pre_queue = self._latency_percentile(samples, "pre_queue_ms", 0.95)
        p95_queue = self._latency_percentile(samples, "queue_wait_ms", 0.95)
        p95_pipeline = self._latency_percentile(samples, "pipeline_ms", 0.95)
        detail = (
            f"{count_samples} amostras recentes · total p50/p95 {p50_total}/{p95_total} ms"
            f" · pré-fila p95 {p95_pre_queue} ms · fila p95 {p95_queue} ms"
            f" · envio-pipeline p95 {p95_pipeline} ms · Telegram {sent}/{count_samples} OK"
            f" · puladas por fila cheia {self.alert_queue_skipped}"
            f" · baleias na fila urgente {self.whale_overflow_direct}"
            f" · baleias recusadas por limite {self.whale_overflow_skipped}"
            f" · pendentes {self.alert_queue.qsize() + len(self.urgent_overflow)}"
            f"/{config.ALERT_QUEUE_MAXSIZE + self.urgent_overflow_maxsize}"
        )
        state = "warning" if self.alert_queue.full() else "ok"
        set_service("alert_dispatch", state, detail)
        logger.info(
            "Latência CLOB [%s]: pré-fila=%sms fila=%sms pipeline=%sms total=%sms Telegram=%s",
            alert_type,
            sample["pre_queue_ms"],
            sample["queue_wait_ms"],
            sample["pipeline_ms"],
            sample["total_ms"],
            "OK" if sample["delivered"] else "FALHOU",
        )

    async def processar_fila_alertas(self):
        """One sender worker drains urgent overflow first, then the priority queue."""
        while True:
            veio_da_fila = False
            if self.urgent_overflow:
                job = self.urgent_overflow.popleft()
            else:
                try:
                    job = self.alert_queue.get_nowait()
                    veio_da_fila = True
                except asyncio.QueueEmpty:
                    self._alert_wakeup.clear()
                    # Recheck after clear to avoid losing a wake-up between check and wait.
                    if self.urgent_overflow or not self.alert_queue.empty():
                        self._alert_wakeup.set()
                        continue
                    await self._alert_wakeup.wait()
                    continue

            try:
                await self._entregar_alerta(job)
            finally:
                if veio_da_fila:
                    self.alert_queue.task_done()

    async def join_alerts(self):
        """Wait until both queues and in-flight deliveries have been drained."""
        await self.alert_queue.join()
        while self.urgent_overflow or self.pending_alerts:
            await asyncio.sleep(0)

    def is_market_finished(self, market):
        end_date_str = market.get("endDate")
        if not end_date_str:
            return False
        try:
            end_date_str = end_date_str.replace("Z", "+00:00")
            end_date = datetime.datetime.fromisoformat(end_date_str)
            now = datetime.datetime.now(datetime.timezone.utc)
            return now > (end_date + datetime.timedelta(hours=3))
        except Exception:
            return False

    def titulo_evento_curto(self, market):
        """Retorna um nome curto para o evento, sem copiar regras longas do mercado."""
        events = market.get("events") or []
        event = events[0] if events and isinstance(events[0], dict) else {}
        for value in (event.get("title"), event.get("name"), market.get("groupItemTitle")):
            if value and len(str(value).strip()) <= 90:
                return str(value).strip()
        question = str(market.get("question") or "")
        match = re.search(r"between\s+(.+?)\s+and\s+(.+?)(?:,|\.|$)", question, re.IGNORECASE)
        if match:
            return f"{match.group(1).strip()} x {match.group(2).strip()}"
        return question[:87].rstrip() + ("..." if len(question) > 87 else "") or "Evento não identificado"

    def gerar_link(self, market):
        events = market.get("events") or []
        if events and isinstance(events[0], dict):
            event_slug = events[0].get("slug")
            if event_slug:
                return config.POLYMARKET_BASE_URL + "/event/" + event_slug
        market_slug = market.get("slug")
        if market_slug:
            return config.POLYMARKET_BASE_URL + "/market/" + market_slug
        return config.POLYMARKET_BASE_URL

    def parse_float(self, value, default=0.0):
        try:
            numero = float(value)
            if not math.isfinite(numero):
                return default
            return numero
        except (TypeError, ValueError):
            return default

    def side_label(self, side_raw):
        if str(side_raw).upper() == "BUY":
            return "COMPRA"
        if str(side_raw).upper() == "SELL":
            return "VENDA"
        return "Desconhecido"

    def formatar_placar(self, placar):
        if not placar or not isinstance(placar, dict):
            return None
        score = str(placar.get("score") or "").strip()
        period = str(placar.get("period") or "").strip()
        elapsed = str(placar.get("elapsed") or "").strip()
        if not score and not period:
            return None
        status = "AO VIVO" if placar.get("live") is True else (
            "ENCERRADO" if placar.get("ended") is True else None
        )
        partes = [p for p in [status, score, period, elapsed] if p]
        return " | ".join(partes)

    async def run(self):
        refresh_task = asyncio.create_task(self.refresh_markets_loop())
        alert_worker_task = asyncio.create_task(self.processar_fila_alertas())
        reconnect_delay = 1.0
        try:
            while True:
                connected_at = None
                try:
                    async with websockets.connect(
                        WS_URL,
                        ping_interval=20,
                        close_timeout=10,
                        open_timeout=20,
                    ) as ws:
                        self._ws = ws
                        assets = sorted(self.token_to_market.keys())
                        sub_msg = {
                            "type": "market",
                            "assets_ids": assets,
                            "initial_dump": True,
                        }
                        if assets:
                            await ws.send(json.dumps(sub_msg))
                        self._subscribed_assets = set(assets)
                        logger.info("Conectado ao CLOB (%s tokens)", len(assets))
                        self.connected = True
                        connected_at = time.monotonic()
                        set_service("clob_ws", "ok", f"{len(assets)} tokens assinados")

                        async for raw in ws:
                            if raw == "PONG":
                                continue
                            try:
                                data = json.loads(raw)
                            except (json.JSONDecodeError, TypeError):
                                continue
                            events = data if isinstance(data, list) else [data]
                            for ev in events:
                                if not isinstance(ev, dict):
                                    continue
                                event_type = ev.get("event_type")
                                if event_type == "book":
                                    self.update_order_book(ev)
                                elif event_type == "price_change":
                                    self.update_best_quotes(ev)
                                elif event_type == "last_trade_price":
                                    # Signal processing is local and fast; network delivery
                                    # is delegated to the independent alert queue worker.
                                    await self.handle_trade(ev, received_at=time.monotonic())

                        logger.warning("Fluxo CLOB terminou; reconectando")
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    set_service("clob_ws", "error", type(e).__name__)
                    logger.warning("Falha WebSocket CLOB: %s", type(e).__name__)
                finally:
                    connected_seconds = (
                        time.monotonic() - connected_at if connected_at is not None else 0.0
                    )
                    if connected_seconds >= 30:
                        reconnect_delay = 1.0
                    self.connected = False
                    set_service("clob_ws", "error", "desconectado")
                    self._ws = None
                    self._subscribed_assets.clear()
                    # Os snapshots pertencem à conexão anterior; aguardamos novo dump.
                    self.order_books.clear()

                espera = reconnect_delay + random.uniform(0.0, 0.25)
                logger.info("Reconexão CLOB programada em %.2fs", espera)
                await asyncio.sleep(espera)
                reconnect_delay = _next_reconnect_delay(
                    reconnect_delay, connected_seconds
                )
        finally:
            self.connected = False
            self._ws = None
            try:
                await asyncio.wait_for(self.join_alerts(), timeout=2.0)
            except asyncio.TimeoutError:
                logger.warning(
                    "Encerrando monitor com %s alerta(s) pendentes (%s urgentes)",
                    self.alert_queue.qsize(), len(self.urgent_overflow),
                )
            alert_worker_task.cancel()
            refresh_task.cancel()
            await asyncio.gather(alert_worker_task, refresh_task, return_exceptions=True)

    def avaliar_anomalia_preco(self, token_id, old_price, new_price, change_pct, now=None):
        """Require an abnormal move plus volume, order-flow and persistence evidence."""
        current = time.monotonic() if now is None else float(now)
        started = self.anomaly_started.get(token_id)
        if started is None or current - started < config.ANOMALY_BASELINE_SECONDS:
            return None

        trades = list(self.anomaly_trades.get(token_id, ()))
        recent = [item for item in trades if current - item[0] <= 300]
        baseline = [item for item in trades if 300 < current - item[0] <= 1800]
        recent_volume = sum(item[2] for item in recent)
        baseline_volume = sum(item[2] for item in baseline)
        baseline_minutes = max(
            1.0, (min(current - started, 1800.0) - 300.0) / 60.0
        )
        baseline_5m = baseline_volume / baseline_minutes * 5.0
        if recent_volume < config.ANOMALY_MIN_VOLUME_USD:
            volume_ratio = None
        elif baseline_5m > 0:
            volume_ratio = recent_volume / baseline_5m
        else:
            volume_ratio = 6.0

        direction = 1 if new_price > old_price else -1
        directional_volume = sum(
            item[2] for item in recent
            if item[3] == ("BUY" if direction > 0 else "SELL")
        )
        total_volume = sum(item[2] for item in recent)
        aligned_flow = (
            directional_volume / total_volume if total_volume > 0 else None
        )

        book = self.order_books.get(str(token_id))
        aligned_imbalance = None
        if book:
            depth_age = current - book.get("depth_updated_at", 0)
            bid_depth = max(0.0, float(book.get("bid_depth_5") or 0))
            ask_depth = max(0.0, float(book.get("ask_depth_5") or 0))
            depth_total = bid_depth + ask_depth
            if depth_age <= config.ANOMALY_BOOK_MAX_AGE_SECONDS and depth_total > 0:
                signed_imbalance = (bid_depth - ask_depth) / depth_total
                aligned_imbalance = max(0.0, signed_imbalance * direction)

        recent_prices = [
            (timestamp, price)
            for timestamp, price in self.tracker.history.get(str(token_id), ())
            if current - timestamp <= 600
        ]
        historical_prices = [price for _, price in recent_prices[:-1]]
        robust_z = None
        if len(historical_prices) >= 3:
            median_price = statistics.median(historical_prices)
            median_absolute_deviation = statistics.median(
                abs(price - median_price) for price in historical_prices
            )
            robust_scale = max(1.4826 * median_absolute_deviation, 0.002)
            robust_z = abs(new_price - median_price) / robust_scale

        observations = [price for _, price in recent_prices if current - _ <= 60][-5:]
        persistent = sum(
            1 for price in observations
            if (price >= old_price if direction > 0 else price <= old_price)
        )

        result = score_anomalia_preco(
            change_pct=change_pct,
            minimum_change_pct=config.PRICE_SPIKE_THRESHOLD,
            volume_ratio=volume_ratio,
            aligned_flow_ratio=aligned_flow,
            aligned_book_imbalance=aligned_imbalance,
            robust_z=robust_z,
            persistent_trades=persistent,
            minimum_score=config.ANOMALY_MIN_SCORE,
        )
        result.update({
            "recent_volume_usd": round(recent_volume, 2),
            "baseline_volume_5m_usd": round(baseline_5m, 2),
            "direction": "COMPRA" if direction > 0 else "VENDA",
        })
        return result

    async def handle_trade(self, data, received_at=None):
        try:
            received_at = time.monotonic() if received_at is None else received_at
            token_id = str(data.get("asset_id", ""))
            price = self.parse_float(data.get("price", 0))

            if token_id not in self.token_to_market:
                return

            market = self.token_to_market[token_id]
            outcome_name = self.token_to_outcome.get(token_id, "Desconhecido")

            if self.is_market_finished(market):
                return

            if price <= 0 or price >= 1:
                return

            if not self.dentro_faixa_preco(price):
                return

            now = time.monotonic()
            size = self.parse_float(data.get("size", 0))
            notional = max(0.0, size * price)
            trade_side = str(data.get("side", "?")).upper()
            anomaly_history = self.anomaly_trades[token_id]
            anomaly_history.append((now, price, notional, trade_side))
            while anomaly_history and now - anomaly_history[0][0] > 1800:
                anomaly_history.popleft()

            result = self.tracker.add_price(token_id, price)
            if result:
                event_type, old_price, new_price, pct = result
                anomaly = self.avaliar_anomalia_preco(
                    token_id, old_price, new_price, pct, now
                )
                slug = market.get("slug", "unknown")
                alert_key = "anomaly_" + slug + "_" + outcome_name
                if anomaly and anomaly["confirmed"]:
                    if self.alert_queue.full():
                        self.alert_queue_skipped += 1
                        set_service(
                            "alert_dispatch", "warning",
                            f"fila cheia · {self.alert_queue_skipped} anomalias puladas; "
                            f"{self.whale_overflow_direct} baleias enviadas fora da fila",
                        )
                    elif self.should_alert(alert_key, config.SPIKE_COOLDOWN_SECONDS):
                        self.enfileirar_alerta(
                            alert_key, 1, self.enviar_alerta_oscilacao,
                            (
                                market, outcome_name, old_price, new_price, pct,
                                event_type, token_id, anomaly,
                            ),
                            received_at=received_at,
                        )

            if config.ENABLE_WHALE_ALERTS:
                await self.detectar_baleia(
                    data, market, outcome_name, price, received_at=received_at
                )

        except Exception as e:
            logger.error("Erro trade: %s", e)

    async def enviar_alerta_oscilacao(
        self, market, outcome_name, old_price, new_price, pct,
        event_type="SPIKE_UP", token_id=None, anomaly=None, latency_ms=None,
    ):
        try:
            link = self.gerar_link(market)
            liquidez = self.parse_float(market.get("liquidity", 0))
            esporte = market.get("_sport") or market.get("sport") or "Esporte"
            placar_raw = obter_placar_mercado(market)
            placar = self.formatar_placar(placar_raw)
            direcao = "▲ SUBIU" if event_type == "SPIKE_UP" else "▼ CAIU"
            retorno_anterior = multiplicador_bruto_contrato(old_price)
            retorno_atual = multiplicador_bruto_contrato(new_price)

            linhas = [
                f"🚨 ANOMALIA DE PREÇO  ·  PREÇO EM MOVIMENTO  ·  {direcao}",
                *([f"⚡ Fila: {latency_ms} ms"] if latency_ms is not None else []),
                *([f"🧭 Radar: {anomaly['score']}/100 · {anomaly['label']}"] if anomaly else []),
                "━━━━━━━━━━━━━━━━━━━━",
                f"{self.titulo_evento_curto(market)}  ·  {esporte}",
                f"🎯 {outcome_name}",
                f"{old_price:.3f}  →  {new_price:.3f}  ({pct * 100:+.1f}%)",
            ]
            if retorno_anterior and retorno_atual:
                linhas.append(
                    f"Retorno bruto se vencer: {retorno_anterior}  →  {retorno_atual}"
                )
            linhas.append(f"💧 Liquidez do mercado: ${liquidez:,.0f}")
            if placar:
                linhas.append(f"🏟️ {placar}")
            if anomaly:
                detalhes = [
                    f"Volume recente: {anomaly['recent_volume_usd']:,.0f} USD",
                    f"Volume vs. base: {anomaly['volume_ratio']:.1f}x" if anomaly.get("volume_ratio") is not None else "Volume vs. base: sem base suficiente",
                    f"Fluxo alinhado: {anomaly['aligned_flow_ratio'] * 100:.0f}%" if anomaly.get("aligned_flow_ratio") is not None else "Fluxo alinhado: indisponível",
                    f"Desequilíbrio do livro: {anomaly['aligned_book_imbalance'] * 100:.0f}%" if anomaly.get("aligned_book_imbalance") is not None else "Desequilíbrio do livro: indisponível",
                    f"Desvio robusto (MAD): {anomaly['robust_z']:.1f}σ" if anomaly.get("robust_z") is not None else "Desvio robusto (MAD): sem histórico suficiente",
                    f"Trades persistentes: {anomaly['persistent_trades']}",
                ]
                linhas.extend(["", "🔎 EVIDÊNCIAS", *detalhes])
            linhas.extend([
                "",
                "Preço do contrato Polymarket; retorno bruto antes de taxas. "
                "Anomalia é evidência estatística, não previsão do resultado.",
            ])
            enviado = await send_alert(
                "\n".join(linhas), button_url=link, button_label="Ver mercado ↗"
            )
            if enviado:
                record_alert(
                    "price_spike", event_type, market, token_id=token_id,
                    outcome=outcome_name, entry_price=new_price,
                    details={
                        "previous_price": old_price, "change_pct": pct * 100,
                        "anomaly": anomaly,
                    },
                )
            return bool(enviado)
        except Exception as e:
            logger.error("Erro alerta oscilacao: %s", e)
            return False

    async def detectar_baleia(self, data, market, outcome_name, price, received_at=None):
        try:
            size = self.parse_float(data.get("size", 0))
            usd_value = size * price
            liquidez = self.parse_float(market.get("liquidity", 0))

            ratio_liquidez = (usd_value / liquidez) if liquidez > 0 else 0

            side_raw = str(data.get("side", "?")).upper()
            history = self.trade_history[str(data.get("asset_id", ""))]
            now = time.monotonic()
            history.append((now, usd_value, side_raw))
            while history and now - history[0][0] > 1800:
                history.popleft()
            buy_trades = [value for _, value, side in history if side == "BUY"]
            sell_trades = [value for _, value, side in history if side == "SELL"]
            buy_flow = sum(buy_trades)
            sell_flow = sum(sell_trades)
            flow_quality = classificar_fluxo(
                buy_flow=buy_flow,
                sell_flow=sell_flow,
                buy_count=len(buy_trades),
                sell_count=len(sell_trades),
                min_flow_usd=config.MIN_BET_AMOUNT,
                single_trade_usd=usd_value,
                impact_pct=ratio_liquidez * 100,
                min_impact_pct=config.WHALE_LIQUIDITY_RATIO * 100,
            )
            total_flow = flow_quality["total_flow_usd"]
            clustered_flow = flow_quality["recurrent"]

            is_big_bet = usd_value >= config.MIN_BET_AMOUNT
            is_insider_bet = (
                usd_value >= config.MIN_IMPACT_BET_AMOUNT
                and ratio_liquidez >= config.WHALE_LIQUIDITY_RATIO
            )
            if not is_big_bet and not is_insider_bet and not clustered_flow:
                return

            motivos = []
            if clustered_flow:
                motivos.append(flow_quality["label"])
            if is_big_bet:
                motivos.append(f"ordem acima do limite de ${config.MIN_BET_AMOUNT:,.0f}")
            if is_insider_bet:
                motivos.append(f"impacto de {ratio_liquidez * 100:.1f}% da liquidez")
            if not motivos:
                motivos.append(flow_quality["label"])
            motivo = "  ·  ".join(dict.fromkeys(motivos))

            slug = market.get("slug", "unknown")
            alert_key = f"whale_{slug}_{outcome_name}_{side_raw}"
            if not self.should_alert(alert_key, config.WHALE_COOLDOWN_SECONDS):
                return

            # Score lookup is an in-memory cache read; no thread hop is needed.
            placar_raw = obter_placar_mercado(market)
            placar = self.formatar_placar(placar_raw)
            fluxo = (
                f"Compras ${buy_flow:,.0f} ({len(buy_trades)})  ·  "
                f"vendas ${sell_flow:,.0f} ({len(sell_trades)})  ·  "
                f"saldo ${flow_quality['net_flow_usd']:+,.0f}"
            )
            book = self.formatar_book(data.get("asset_id", ""))
            self.enfileirar_alerta(
                alert_key, 0, self.enviar_alerta_baleia,
                (
                    market, outcome_name, price, side_raw, usd_value, placar, motivo,
                    fluxo, book, str(data.get("asset_id", "")),
                ),
                received_at=received_at,
            )

        except Exception as e:
            logger.error("Erro baleia: %s", e)

    async def enviar_alerta_baleia(
        self, market, outcome_name, price, side_raw, usd_value, placar, motivo,
        fluxo=None, book=None, token_id=None, latency_ms=None,
    ):
        try:
            liquidez = self.parse_float(market.get("liquidity", 0))
            side_texto = self.side_label(side_raw)
            link = self.gerar_link(market)
            esporte = market.get("_sport") or market.get("sport") or "Esporte"
            titulo = "GRANDE MOVIMENTAÇÃO" if usd_value >= config.MEGA_BET_AMOUNT else "ORDEM DE GRANDE VOLUME"
            retorno = multiplicador_bruto_contrato(price)

            linhas = [
                f"🐋 {titulo}",
                *([f"⚡ Fila: {latency_ms} ms"] if latency_ms is not None else []),
                "━━━━━━━━━━━━━━━━━━━━",
                f"{self.titulo_evento_curto(market)}  ·  {esporte}",
                f"{'🟢' if side_raw == 'BUY' else '🔴'} {side_texto}  ·  {outcome_name}",
                f"💵 Ordem estimada: ${usd_value:,.0f}",
                f"Preço do contrato: {price:.3f}"
                + (f"  ·  retorno bruto {retorno}" if retorno else ""),
            ]
            if liquidez > 0:
                impacto = usd_value / liquidez * 100
                linhas.append(f"💧 Liquidez: ${liquidez:,.0f}  ·  impacto estimado {impacto:.1f}%")
            if fluxo:
                linhas.extend(["", "📊 FLUXO  ·  30 MIN", fluxo])
            if book:
                book_linhas = [item.strip() for item in str(book).splitlines() if item.strip()]
                if book_linhas:
                    linhas.extend(["", "📚 LIVRO DE OFERTAS", *book_linhas])
            if placar:
                linhas.append(f"🏟️ {placar}")
            if motivo:
                linhas.extend(["", f"ⓘ {motivo}"])
            linhas.extend([
                "",
                "Preço do contrato Polymarket; retorno bruto antes de taxas. "
                "Ordem grande não comprova informação privilegiada ou resultado futuro.",
            ])

            enviado = await send_alert(
                "\n".join(linhas), button_url=link, button_label="Ver mercado ↗"
            )
            if enviado:
                record_alert(
                    "whale", side_raw, market, token_id=token_id,
                    outcome=outcome_name, entry_price=price, stake_usd=usd_value,
                    details={"reason": motivo, "flow": fluxo},
                )
            return bool(enviado)
        except Exception as e:
            logger.error("Erro alerta baleia: %s", e)
            return False

