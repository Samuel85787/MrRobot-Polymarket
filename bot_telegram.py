import asyncio
import json
import logging
import os
import re

import aiohttp

import config
from golazo_monitor import GolazoMonitor
from golazo_api import fetch_market_snapshot, fechar_sessao as fechar_sessao_golazo
from odds_checker import get_quota_status, atualizar_saldo_api, calcular_intervalo_odds
from golazo_odds_checker import check_arbitrage_golazo
from telegram_notifier import fechar_notificador, iniciar_notificador, send_alert
from alert_history import (initialize as inicializar_historico, get_metrics, update_resolutions, get_sport_metrics, get_extreme_alerts, replay_backtest, get_period_metrics, get_sport_ranking, get_state, set_state, get_api_usage)
from health_status import set_service, format_status, get_services, get_latency_metrics
from tennis_api import (AcesAPIError, buscar_perfil, buscar_confronto, analisar_matchup, formatar_perfil, formatar_confronto, formatar_analise_matchup, formatar_ambiguidades_h2h, fechar_sessao as fechar_sessao_acesapi)
from espn_sports import (SportsDataError, analisar_confronto, formatar_analise as formatar_analise_sports, listar_jogos, formatar_jogos, formatar_status_fontes, fechar_sessao as fechar_sessao_espn)

logger = logging.getLogger(__name__)

monitor_ativo = False
task_monitor = None
monitor_instance = None
SETTINGS_FILE = config.SETTINGS_FILE


def _advance_telegram_offset(current_offset, update_id):
    """Return the next Telegram offset without moving backwards."""
    return max(int(current_offset), int(update_id) + 1)


def _telegram_get_updates_retry_policy(status_code, conflict_backoff):
    """Return delay, next conflict delay and conflict flag for getUpdates retries."""
    if status_code == 409:
        delay = max(15, min(int(conflict_backoff), 60))
        return delay, min(delay * 2, 60), True
    return 5, 15, False


def carregar_configuracoes():
    if os.path.exists(SETTINGS_FILE):
        try:
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                dados = json.load(f)
                config.MIN_BET_AMOUNT = float(dados.get("min_bet", config.MIN_BET_AMOUNT))
                config.PRICE_SPIKE_THRESHOLD = float(dados.get("spike", config.PRICE_SPIKE_THRESHOLD))
                whales_value = dados.get("whales", config.ENABLE_WHALE_ALERTS)
                if isinstance(whales_value, bool):
                    config.ENABLE_WHALE_ALERTS = whales_value
                else:
                    config.ENABLE_WHALE_ALERTS = str(whales_value).strip().lower() in {
                        "true", "1", "yes", "on"
                    }
                logger.info("Configuracoes salvas carregadas")
        except Exception as e:
            logger.error("Erro ao carregar config: %s", e)


def salvar_configuracoes():
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "min_bet": config.MIN_BET_AMOUNT,
                    "spike": config.PRICE_SPIKE_THRESHOLD,
                    "whales": config.ENABLE_WHALE_ALERTS,
                },
                f,
            )
            logger.info("Configuracoes salvas")
    except Exception as e:
        logger.error("Erro ao salvar config: %s", e)


async def enviar_mensagem(texto):
    await send_alert(texto)


async def escutar_telegram():
    global monitor_ativo, task_monitor, monitor_instance
    try:
        offset = max(0, int(get_state("telegram_update_offset", "0") or 0))
    except (TypeError, ValueError):
        offset = 0
    conflict_backoff = 15
    logger.info("Listener Telegram ativo")

    set_service('telegram_listener', 'ok', 'iniciado')
    timeout = aiohttp.ClientTimeout(total=35)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        while True:
            url = (
                f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/getUpdates"
                f"?offset={offset}&timeout=30"
            )
            try:
                async with session.get(url) as resp:
                    if resp.status != 200:
                        retry_delay, next_conflict_backoff, is_conflict = (
                            _telegram_get_updates_retry_policy(resp.status, conflict_backoff)
                        )
                        if is_conflict:
                            set_service(
                                "telegram_listener",
                                "warning",
                                "conflito 409; confira se há outra instância do bot ativa",
                            )
                            logger.warning(
                                "Telegram getUpdates 409: outra instância pode estar usando "
                                "o mesmo token; nova tentativa em %ss",
                                retry_delay,
                            )
                            conflict_backoff = next_conflict_backoff
                        else:
                            set_service("telegram_listener", "error", f"HTTP {resp.status}")
                            logger.error("Erro getUpdates: %s", resp.status)
                            conflict_backoff = 15
                        await asyncio.sleep(retry_delay)
                        continue

                    data = await resp.json()
                    conflict_backoff = 15
                    set_service('telegram_listener', 'ok', 'polling ativo' if data.get('ok') else 'resposta inesperada')

                    if data.get("result"):
                        for update in data["result"]:
                            try:
                                update_id = int(update.get("update_id"))
                            except (AttributeError, TypeError, ValueError):
                                continue
                            if update_id < offset:
                                continue

                            message = update.get("message") or {}
                            texto_raw = message.get("text")
                            if texto_raw is not None:
                                chat_id = str((message.get("chat") or {}).get("id", ""))
                                user_id = str((message.get("from") or {}).get("id", ""))
                                autorizado = (
                                    chat_id == config.TELEGRAM_CHAT_ID
                                    and (
                                        not config.TELEGRAM_USER_ID
                                        or user_id == config.TELEGRAM_USER_ID
                                    )
                                )
                                if autorizado:
                                    # Only acknowledge after processing, so a transient
                                    # command failure can be retried on the next poll.
                                    await processar_comando(str(texto_raw).strip().lower())

                            offset = _advance_telegram_offset(offset, update_id)
                            if not set_state("telegram_update_offset", offset):
                                logger.warning(
                                    "Offset do Telegram mantido apenas em memória; "
                                    "verifique ALERT_HISTORY_DB e o armazenamento"
                                )

            except asyncio.TimeoutError:
                await asyncio.sleep(1)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                set_service("telegram_listener", "error", type(e).__name__)
                logger.error("Erro listener: %s", type(e).__name__)
                await asyncio.sleep(5)


async def processar_comando(texto):
    global monitor_ativo, task_monitor, monitor_instance

    if texto in ["/start", "/iniciar"]:
        logger.info("Comando /start recebido; solicitação para ativar o monitor.")
        if not monitor_ativo or task_monitor is None or task_monitor.done():
            monitor_ativo = True
            task_monitor = asyncio.create_task(iniciar_monitor())
            await enviar_mensagem("✅ MONITOR ATIVADO\nEstou acompanhando os mercados com os filtros atuais.\nUse /status para conferir a saúde do bot.")
        else:
            await enviar_mensagem("🟢 O monitor já está ativo.\nUse /status para ver o estado dos serviços.")

    elif texto in ["/stop", "/parar"]:
        logger.info("Comando /stop recebido; solicitação para pausar o monitor.")
        if monitor_ativo or (task_monitor is not None and not task_monitor.done()):
            monitor_ativo = False
            if task_monitor and not task_monitor.done():
                task_monitor.cancel()
                try:
                    await task_monitor
                except asyncio.CancelledError:
                    pass
            await enviar_mensagem("⏸️ MONITOR PAUSADO\nAs consultas de mercado foram interrompidas. Seu histórico e suas configurações foram preservados.")
        else:
            await enviar_mensagem("⏸️ O monitor já está pausado.\nUse /start para retomar o acompanhamento.")

    elif texto in ["/metrics", "/metricas", "/historico", "/performance"]:
        metricas = get_metrics()
        taxa = f"{metricas['win_rate']:.1f}%" if metricas["win_rate"] is not None else "Ainda sem amostra"
        ev_medio = f"{metricas['avg_ev']:+.2f}%" if metricas["avg_ev"] is not None else "—"
        pnl = metricas["simulated_pnl_usd"]
        pnl_texto = f"${pnl:+.2f}" if pnl is not None else "Ainda sem amostra"
        roi = metricas["avg_roi_pct"]
        roi_texto = f"{roi:+.2f}%" if roi is not None else "—"
        linhas = [
            f"Alertas registrados: {metricas['total']}",
            f"Resultados pendentes: {metricas['pending']}",
            f"Mercados resolvidos: {metricas['settled']}",
            f"Acertos: {metricas['wins']} | Erros: {metricas['losses']} | Empates: {metricas['draws']}",
            f"Taxa geral (tipos de alerta misturados): {taxa}",
            f"Taxa de acerto Odds Value: {metricas['odds_win_rate']:.1f}%" if metricas["odds_win_rate"] is not None else "Taxa de acerto Odds Value: sem amostra",
            f"Liquidações 50/50 (Odds Value): {metricas['odds_draws']}",
            f"EV médio no alerta: {ev_medio}",
            "",
            "RENTABILIDADE SIMULADA (somente Odds Value)",
            f"Amostras: {metricas['pnl_samples']}",
            f"P&L hipotético: {pnl_texto}",
            f"ROI médio por alerta: {roi_texto}",
            "Estimativa teórica; não comprova execução ou lucro real.",
        ]
        calibracao = metricas["calibration"]
        if calibracao["samples"]:
            linhas.extend([
                "",
                "CALIBRAÇÃO DAS PROBABILIDADES (Odds Value)",
                f"Amostras: {calibracao['samples']}",
                f"Brier score: {calibracao['brier_score']:.4f} (menor é melhor)",
                f"Erro absoluto médio: {calibracao['mean_abs_error'] * 100:.2f} p.p.",
            ])
            for faixa in metricas["calibration_bins"]:
                linhas.append(
                    f"{faixa['probability_band']}: previsto "
                    f"{faixa['predicted'] * 100:.1f}% | observado "
                    f"{faixa['observed'] * 100:.1f}% ({faixa['samples']} casos)"
                )
        if metricas["by_sport"]:
            linhas.extend(["", "DESEMPENHO POR ESPORTE"])
            for item in metricas["by_sport"]:
                taxa_esporte = ((item["wins"] or 0) / (item["wins"] + item["losses"]) * 100
                                if (item["wins"] or 0) + (item["losses"] or 0) else None)
                taxa_txt = f"{taxa_esporte:.1f}%" if taxa_esporte is not None else "sem resultado"
                linhas.append(f"{item['sport']}: {item['total']} alertas, acerto {taxa_txt}")
        for item in metricas["by_type"]:
            linha = f"{item['alert_type']}: {item['total']} alertas, {item['wins'] or 0} acertos, {item['losses'] or 0} erros, {item['draws'] or 0} empates"
            if item["pnl_samples"]:
                linha += f", P&L simulado ${item['pnl_usd']:+.2f}, ROI médio {item['avg_roi_pct']:+.2f}%"
            linhas.append(linha)
        await enviar_mensagem("HISTÓRICO E DESEMPENHO\n" + "\n".join(linhas))

    elif texto.startswith("/backtest"):
        try:
            partes = texto.split()
            stake_teste = float(partes[1]) if len(partes) > 1 else config.ODDS_ESTIMATED_STAKE_USD
            ev_minimo = float(partes[2]) if len(partes) > 2 else None
            esporte_teste = " ".join(partes[3:]) if len(partes) > 3 else None
            resultado = replay_backtest(stake_teste, ev_minimo, esporte_teste)
            linhas = [
                "BACKTEST — REPLAY DE ALERTAS",
                f"Stake hipotética por sinal: ${stake_teste:.2f}",
                f"Amostras: {resultado['samples']}",
                f"Vitórias/derrotas/empates: {resultado['wins']}/{resultado['losses']}/{resultado['draws']}",
                f"Taxa de acerto: {resultado['win_rate']:.1f}%" if resultado["win_rate"] is not None else "Taxa de acerto: sem amostra",
                f"P&L simulado: ${resultado['total_pnl_usd']:+.2f}" if resultado["total_pnl_usd"] is not None else "P&L simulado: sem amostra",
                f"ROI médio: {resultado['avg_roi_pct']:+.2f}%" if resultado["avg_roi_pct"] is not None else "ROI médio: —",
                f"Drawdown máximo estimado: ${resultado['max_drawdown_usd']:.2f}" if resultado["max_drawdown_usd"] is not None else "Drawdown: —",
            ]
            for nome, dados in resultado["by_sport"].items():
                linhas.append(f"{nome}: {dados['samples']} sinais, P&L ${dados['pnl_usd']:+.2f}")
            linhas.extend(["", resultado["assumptions"], "Uso: /backtest [stake] [EV mínimo %] [esporte]"])
            await enviar_mensagem("\n".join(linhas))
        except (ValueError, TypeError):
            await enviar_mensagem("Uso: /backtest [stake] [EV mínimo %] [esporte]. Ex.: /backtest 100 5 NBA")

    elif texto == "/sport" or texto.startswith("/sport ") or texto == "/esporte" or texto.startswith("/esporte "):
        partes = texto.split(maxsplit=1)
        if len(partes) < 2:
            await enviar_mensagem("Use: /sport NBA | NFL | Tênis ATP | Tênis WTA | CS2 | VALORANT")
        else:
            esporte = partes[1].strip()
            dados = get_sport_metrics(esporte)
            resolvidos = (dados["wins"] or 0) + (dados["losses"] or 0)
            taxa_esporte = ((dados["wins"] or 0) / resolvidos * 100) if resolvidos else None
            linhas = [
                f"Desempenho — {esporte}",
                f"Alertas: {dados['total']}",
                f"Resolvidos: {resolvidos + (dados['draws'] or 0)}",
                f"Empates/liquidações parciais: {dados['draws'] or 0}",
                f"Taxa de acerto: {taxa_esporte:.1f}%" if taxa_esporte is not None else "Taxa de acerto: sem amostra",
                f"EV médio: {dados['avg_ev']:+.2f}%" if dados["avg_ev"] is not None else "EV médio: —",
                f"P&L simulado: ${dados['pnl_usd']:+.2f}" if dados["pnl_usd"] is not None else "P&L simulado: sem amostra",
                f"ROI médio: {dados['avg_roi_pct']:+.2f}%" if dados["avg_roi_pct"] is not None else "ROI médio: —",
            ]
            await enviar_mensagem("\n".join(linhas))

    elif texto in ["/top", "/worst"]:
        melhores = texto == "/top"
        alertas = get_extreme_alerts(5, best=melhores)
        titulo = "MELHORES EV" if melhores else "PIORES EV"
        linhas = [titulo]
        for item in alertas:
            esporte = item["sport"] or "Esporte não identificado"
            pnl = f" | P&L ${item['pnl_usd']:+.2f}" if item["pnl_usd"] is not None else ""
            linhas.append(
                f"{esporte} — {item['outcome'] or 'Seleção'}: EV {item['ev_pct']:+.2f}%"
                f" | entrada {item['entry_price'] if item['entry_price'] is not None else '—'}{pnl}"
            )
        if not alertas:
            linhas.append("Ainda não há alertas Odds Value registrados.")
        await enviar_mensagem("\n".join(linhas))

    elif texto in ["/latencia", "/latency"]:
        metricas = get_latency_metrics()
        nomes = {
            "golazo_rest": "Golazo / orderbooks",
            "golazo_snapshot": "Golazo / snapshot",
            "odds_api": "The Odds API",
            "espn": "ESPN",
            "acesapi": "AcesAPI / tênis",
            "golazo_ws": "Golazo Price Feed",
            "telegram_delivery": "Envio Telegram",
        }
        linhas = ["⏱️ LATÊNCIA RECENTE", "━━━━━━━━━━━━━━━━━━━━"]
        if not metricas:
            linhas.append("Ainda não há amostras de latência. As métricas aparecem conforme as fontes são consultadas.")
        else:
            for fonte, dados in metricas.items():
                nome = nomes.get(fonte, fonte)
                linhas.append(
                    f"{nome}: p50 {dados['p50_ms']:.0f} ms · "
                    f"p95 {dados['p95_ms']:.0f} ms · média {dados['average_ms']:.0f} ms "
                    f"({dados['samples']} amostras)"
                )
            linhas.extend([
                "",
                "p50/p95 representam a latência observada nas últimas 100 amostras por fonte.",
                "Chamadas atendidas pelo cache não entram como novas requisições.",
            ])
        await enviar_mensagem("\n".join(linhas))

    elif texto == "/config":
        await enviar_mensagem(
            "CONFIGURAÇÃO GOLAZO44\n"
            f"EV líquido mínimo: {config.ODDS_EDGE_THRESHOLD * 100:.2f}%\n"
            f"Stake de referência: ${config.ODDS_ESTIMATED_STAKE_USD:.2f}\n"
            f"Comissão taker de fallback: {config.GOLAZO_COMMISSION_RATE * 100:.2f}%\n"
            f"Limite de ordem grande: ${config.MIN_BET_AMOUNT:,.0f}\n"
            f"Impacto mínimo no open interest: {config.WHALE_LIQUIDITY_RATIO * 100:.1f}%\n"
            f"Oscilação da probabilidade implícita: {config.PRICE_SPIKE_THRESHOLD * 100:.1f}%\n"
            f"Cooldown de movimento: {config.SPIKE_COOLDOWN_SECONDS}s\n"
            f"Cooldown de ordem grande: {config.WHALE_COOLDOWN_SECONDS}s\n"
            f"Refresh REST: {config.MARKET_REFRESH_SECONDS}s\n"
            f"Feeds por ciclo da Odds API: {config.ODDS_API_MAX_FEEDS_PER_CYCLE}\n"
            f"Reserva de créditos Odds API: {config.ODDS_API_CREDITS_RESERVE}\n"
            f"Análise automática AcesAPI: {'ativada' if config.ACESAPI_AUTO_ANALYSIS_ENABLED else 'desativada (economiza créditos)'}"
        )

    elif texto in ["/resumo", "/hoje"]:
        dados = get_period_metrics(24)
        pnl = dados["simulated_pnl_usd"]
        pnl_texto = "$" + f"{pnl:+.2f}" if pnl is not None else "sem resultados simulados"
        roi = dados["avg_roi_pct"]
        roi_texto = f"{roi:+.1f}%" if roi is not None else "—"
        mensagem = (
            "RESUMO — ÚLTIMAS 24 HORAS\n"
            f'Alertas registrados: {dados["total"]}\n'
            f'Odds Value: {dados["odds_alerts"]}\n'
            f'Grandes ofertas Golazo: {dados["whale_alerts"]}\n'
            f'Movimentos de odds: {dados["spike_alerts"]}\n'
            f'Pendentes da Polymarket antiga: {dados["odds_pending"]}\n'
            f'Golazo EV sem liquidação automática: {dados["golazo_odds_pending"]}\n'
            f'Resultados legados: {dados["odds_wins"]} acertos / {dados["odds_losses"]} erros / {dados["odds_draws"]} empates\n'
            f'P&L simulado legado: {pnl_texto} | ROI médio: {roi_texto}\n'
            "Os sinais Golazo ainda não entram no P&L: não há liquidação automática configurada."
        )
        await enviar_mensagem(mensagem)

    elif texto.startswith("/ranking"):
        try:
            partes = texto.split()
            dias = int(partes[1]) if len(partes) > 1 else 30
            ranking = get_sport_ranking(dias, min_samples=3)
            linhas = [f"RANKING POR ESPORTE — ÚLTIMOS {dias} DIAS",
                      "Base: alertas Odds Value resolvidos, mínimo de 3 resultados por esporte.", ""]
            if not ranking:
                linhas.append("Ainda não há amostra suficiente para montar um ranking confiável.")
            else:
                for indice, item in enumerate(ranking, 1):
                    roi = item["avg_roi_pct"]
                    pnl = item["simulated_pnl_usd"]
                    taxa = item["win_rate"]
                    linhas.append(
                        f'{indice}. {item["sport"]} — ROI médio {roi:+.1f}% | '
                        f'P&L hipotético ${pnl:+.2f} | acerto {taxa:.1f}% | {item["samples"]} resultados | {item["draws"]} empates'
                    )
            linhas.extend(["", "O ranking é retrospectivo e simulado; não representa lucro real nem garante resultados futuros."])
            await enviar_mensagem("\n".join(linhas))
        except (ValueError, TypeError):
            await enviar_mensagem("Use: /ranking ou /ranking 30")

    elif texto in ["/creditos", "/credits", "/quota"]:
        quota = await atualizar_saldo_api()
        if quota["remaining"] is None:
            mensagem = "CRÉDITOS DA API\nAinda não recebi o saldo da The Odds API. Ele será atualizado na próxima consulta gratuita de esportes."
        else:
            usados = quota["used"] if quota["used"] is not None else "—"
            restantes = quota["remaining"]
            total = quota["total"] if quota["total"] is not None else "—"
            estado = "PAUSADO para preservar a reserva" if quota["paused"] else "Ativo"
            mensagem = (
                "CRÉDITOS DA API\n"
                f"Usados: {usados} de {total}\n"
                f"Restantes: {restantes}\n"
                f"Reserva protegida: {quota['reserve']}\n"
                f"Estado das consultas: {estado}\n"
                "A consulta de esportes usada para atualizar o saldo não consome créditos."
            )
        await enviar_mensagem(mensagem)

    elif texto in ["/apis", "/usoapis"]:
        odds = get_quota_status()
        aces = get_api_usage(
            "acesapi", config.ACESAPI_MONTHLY_BUDGET, config.ACESAPI_MONTHLY_RESERVE
        )

        def barra(used, total, width=10):
            if used is None or not total:
                return "indisponível"
            preenchido = int(min(1.0, max(0.0, used / total)) * width)
            return "█" * preenchido + "░" * (width - preenchido)

        linhas = [
            "📡 PAINEL DE APIS  ·  CONSUMO E RESERVA",
            "━━━━━━━━━━━━━━━━━━━━",
            "🎯 THE ODDS API",
        ]
        if odds["total"] is None:
            linhas.append("Quota: aguardando primeira resposta da API")
        else:
            linhas.extend([
                f"Uso: {barra(odds['used'], odds['total'])}  {odds['used']}/{odds['total']}",
                f"Restantes: {odds['remaining']}  ·  Reserva: {odds['reserve']}",
                f"Meta de uso: até {odds['target'] if odds['target'] is not None else '—'} créditos",
                f"Última consulta: {odds['last_cost'] if odds['last_cost'] is not None else '—'} crédito(s)",
                "Estado: pausado para proteger a quota" if odds["paused"] else "Estado: ativo",
            ])
        if config.UPSTASH_REDIS_CONFIGURED:
            armazenamento_aces = "Upstash Redis (persistente)"
        elif config.UPSTASH_REDIS_PARTIAL_CONFIG:
            armazenamento_aces = "Upstash incompleto; consultas bloqueadas"
        else:
            armazenamento_aces = "SQLite local (pode ser apagado no Render Free)"

        linhas.extend([
            "",
            "🎾 ACESAPI",
            f"Uso estimado em 30 dias: {aces['used'] if aces['used'] is not None else '—'}/{aces['budget']} créditos",
            f"Restantes estimados: {aces['remaining'] if aces['remaining'] is not None else '—'}",
            f"Reserva protegida: {aces['reserve']} créditos",
            "Estado: pausado por proteção local" if aces["paused"] else "Estado: ativo",
            "",
            "🏀 ESPN: cache local e limite interno; sem quota pública documentada.",
            "🟢 Golazo44: REST para mercados e Price Feed para atualizações em tempo real.",
            "",
            f"Armazenamento AcesAPI: {armazenamento_aces}.",
            "Análise automática de tênis: ativada" if config.ACESAPI_AUTO_ANALYSIS_ENABLED else "Análise automática de tênis: desativada para preservar créditos.",
        ])
        await enviar_mensagem("\n".join(linhas))

    elif texto.startswith("/tenis"):
        partes = texto.split(maxsplit=2)
        if len(partes) < 2:
            await enviar_mensagem("Use: /tenis [atp|wta] nome do jogador. Ex.: /tenis atp sinner ou /tenis wta iga swiatek")
        else:
            liga = "tennis"
            if partes[1] in ("wta", "atp"):
                liga = "wta" if partes[1] == "wta" else "tennis"
                nome = partes[2].strip() if len(partes) > 2 else ""
            else:
                nome = " ".join(partes[1:]).strip()
            if not nome:
                await enviar_mensagem("Informe o nome do jogador. Ex.: /tenis wta iga swiatek")
            else:
                try:
                    perfil = await buscar_perfil(nome, liga)
                    if perfil.get("status") == "ambiguous":
                        candidatos = perfil.get("candidates") or []
                        linhas = ["Encontrei mais de um jogador. Informe o nome completo:"]
                        linhas.extend(
                            f"• {item.get('name')} ({item.get('country') or 'país —'})"
                            for item in candidatos
                        )
                        await enviar_mensagem("\n".join(linhas))
                    elif perfil.get("status") != "ok":
                        await enviar_mensagem(
                            f"Não encontrei {nome} no circuito selecionado. "
                            "Confira a grafia ou tente especificar ATP/WTA."
                        )
                    else:
                        await enviar_mensagem(formatar_perfil(perfil))
                except AcesAPIError as exc:
                    await enviar_mensagem(f"Consulta AcesAPI: {exc}")

    elif texto in ["/sportsquota", "/sportsquotas", "/quotasports"]:
        await enviar_mensagem(formatar_status_fontes())

    elif texto.startswith("/jogosnba") or texto.startswith("/jogosnfl"):
        sport = "NBA" if texto.startswith("/jogosnba") else "NFL"
        partes = texto.split()
        data = partes[1] if len(partes) > 1 else None
        try:
            agenda = await listar_jogos(sport, data)
            await enviar_mensagem(formatar_jogos(agenda))
        except SportsDataError as exc:
            await enviar_mensagem(f"📡 ESPN: {exc}")

    elif texto.startswith("/nba") or texto.startswith("/nfl"):
        sport = "NBA" if texto.startswith("/nba") else "NFL"
        comando = "/nba" if sport == "NBA" else "/nfl"
        argumentos = texto[len(comando):].strip()
        confronto = re.split(r"\s+(?:vs|x)\s+", argumentos, maxsplit=1)
        if len(confronto) != 2 or not all(confronto):
            await enviar_mensagem(
                f"Use: {comando} equipe da casa vs equipe visitante. "
                f"Ex.: {comando} boston celtics vs los angeles lakers"
            )
        else:
            try:
                resultado = await analisar_confronto(sport, confronto[0], confronto[1])
                if resultado.get("status") == "ok":
                    await enviar_mensagem(formatar_analise_sports(resultado))
                elif resultado.get("status") == "same_team":
                    await enviar_mensagem("As duas equipes foram identificadas como a mesma.")
                else:
                    candidatas = resultado.get("home_candidates") or []
                    extra = "\nEquipes conhecidas: " + ", ".join(candidatas[:8]) if candidatas else ""
                    await enviar_mensagem(
                        "Não consegui identificar as duas equipes. Confira os nomes." + extra
                    )
            except SportsDataError as exc:
                await enviar_mensagem(f"📡 Dados ESPN indisponíveis: {exc}")

    elif texto.startswith("/prejogo") or texto.startswith("/analise"):
        argumentos = texto.split(maxsplit=1)[1].strip() if len(texto.split(maxsplit=1)) > 1 else ""
        liga = "tennis"
        if argumentos.startswith("wta "):
            liga = "wta"
            argumentos = argumentos[4:].strip()
        elif argumentos.startswith("atp "):
            argumentos = argumentos[4:].strip()

        superficie = None
        piso_match = re.search(r"\s+(hard|hardcourt|clay|saibro|grass|grama|carpet)\s*$", argumentos)
        if piso_match:
            piso = piso_match.group(1)
            superficie = {
                "hard": "hard", "hardcourt": "hard", "clay": "clay",
                "saibro": "clay", "grass": "grass", "grama": "grass",
                "carpet": "carpet",
            }[piso]
            argumentos = argumentos[:piso_match.start()].strip()

        confronto = re.split(r"\s+(?:vs|x)\s+", argumentos, maxsplit=1)
        if len(confronto) != 2 or not all(confronto):
            await enviar_mensagem(
                "Use: /prejogo [atp|wta] jogador 1 vs jogador 2 [hard|clay|grass]. "
                "Ex.: /prejogo atp sinner vs zverev hard"
            )
        else:
            try:
                resultado = await analisar_matchup(
                    confronto[0], confronto[1], league=liga, surface=superficie
                )
                if resultado.get("status") == "ambiguous":
                    await enviar_mensagem(
                        formatar_ambiguidades_h2h(resultado, confronto[0], confronto[1])
                    )
                elif resultado.get("status") == "same_player":
                    await enviar_mensagem("Os nomes foram identificados como o mesmo jogador.")
                elif resultado.get("status") != "ok":
                    await enviar_mensagem(
                        "Não consegui identificar os dois jogadores. Use nomes completos e indique ATP ou WTA."
                    )
                else:
                    await enviar_mensagem(formatar_analise_matchup(resultado))
            except AcesAPIError as exc:
                await enviar_mensagem(f"Consulta AcesAPI: {exc}")

    elif texto.startswith("/h2h"):
        argumentos = texto[len("/h2h"):].strip()
        liga = "tennis"
        if argumentos.startswith("wta "):
            liga = "wta"
            argumentos = argumentos[4:].strip()
        elif argumentos.startswith("atp "):
            argumentos = argumentos[4:].strip()
        confronto = re.split(r"\s+(?:vs|x)\s+", argumentos, maxsplit=1)
        if len(confronto) != 2 or not all(confronto):
            await enviar_mensagem("Use: /h2h [wta] jogador 1 vs jogador 2. Ex.: /h2h sinner vs alcaraz")
        else:
            try:
                resultado = await buscar_confronto(confronto[0], confronto[1], liga)
                if resultado.get("status") == "same_player":
                    await enviar_mensagem("Os dois nomes foram identificados como o mesmo jogador.")
                elif resultado.get("status") == "not_found":
                    await enviar_mensagem("Não consegui identificar os dois jogadores. Confira os nomes e o circuito (ATP/WTA).")
                elif resultado.get("status") == "ambiguous":
                    await enviar_mensagem(formatar_ambiguidades_h2h(resultado, confronto[0], confronto[1]))
                else:
                    await enviar_mensagem(formatar_confronto(resultado))
            except AcesAPIError as exc:
                await enviar_mensagem(f"Consulta AcesAPI: {exc}")

    elif texto in ["/help", "/ajuda"]:
        msg = (
            "🤖 CENTRAL DE COMANDOS\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "🎛️ CONTROLE DO BOT\n"
            "/start  •  ligar o monitor\n"
            "/stop  •  pausar o monitor\n"
            "/status  •  saúde e configurações\n"
            "/latencia  •  p50/p95 das fontes e envios\n\n"
            "🏀 NBA  &  🏈 NFL\n"
            "/nba equipe 1 vs equipe 2\n"
            "/nfl equipe 1 vs equipe 2\n"
            "/jogosnba [AAAA-MM-DD]  •  agenda\n"
            "/jogosnfl [AAAA-MM-DD]  •  agenda\n"
            "/sportsquota  •  status da fonte de dados\n"
            "/apis  •  consumo e reserva mensal das APIs\n\n"
            "🎾 TÊNIS\n"
            "/tenis atp sinner  •  perfil\n"
            "/tenis wta iga swiatek  •  perfil\n"
            "/h2h sinner vs zverev  •  confronto direto\n"
            "/prejogo atp sinner vs zverev hard  •  análise\n\n"
            "📊 DESEMPENHO E HISTÓRICO\n"
            "/resumo  •  últimas 24 horas\n"
            "/metrics  •  métricas e P&L simulado\n"
            "/ranking [dias]  •  ranking por esporte\n"
            "/sport NBA  •  desempenho de um esporte\n"
            "/backtest [stake] [EV%] [esporte]\n"
            "/top  ou  /worst  •  melhores/piores EV\n\n"
            "⚙️ CONFIGURAÇÕES\n"
            "/config  •  filtros atuais\n"
            "/setbet 100  •  valor mínimo\n"
            "/setspike 15  •  oscilação mínima em %\n"
            "/setwhale  •  ligar/desligar alertas de baleias\n\n"
            "/previa  •  ver exemplos visuais dos alertas\n\n"
            "💡 DICA: use o botão Menu do Telegram para encontrar os comandos."
        )
        await enviar_mensagem(msg)

    elif texto in ["/previa", "/preview"]:
        mensagem = (
            "👁️ PRÉVIA VISUAL  ·  DEMONSTRAÇÃO"
            "\n━━━━━━━━━━━━━━━━━━━━\n"
            "📉 ODDS ENCURTARAM  ·  GOLAZO44\n"
            "Celtics x Bucks  ·  NBA\n"
            "🎯 Boston Celtics\n"
            "Americanas: -110 → -125\n"
            "Decimais: 1.91 → 1.80\n"
            "Prob. implícita: 52.4% → 55.6%\n\n"
            "🐋 ORDEM DE GRANDE VOLUME  ·  GOLAZO44\n"
            "Thunder x Bucks  ·  NBA\n"
            "Odds oferecidas: +150 (decimal 2.50)\n"
            "Valor original (campo bet): USD 1,680\n"
            "Stake ainda disponível (sumUntaken): USD 840\n"
            "Open interest do jogo: USD 8,400\n\n"
            "🎯 OPORTUNIDADE DE VALOR  ·  EXEMPLO\n"
            "Pinnacle: 1.50  ·  consenso sem vig: 66.7%\n"
            "Golazo: +150 (2.50 decimal)\n"
            "EV líquido estimado: +8.5%  ·  stake: USD 50.00\n\n"
            "ⓘ Valores fictícios. Ordem em aberto não é aposta correspondida. Nenhum sinal foi salvo."
        )
        await enviar_mensagem(mensagem)
    elif texto == "/status":
        estado = "🟢 ATIVO" if monitor_ativo else "⏸️ PAUSADO"
        diagnostico = format_status(monitor_active=monitor_ativo)
        baleias = "ON" if config.ENABLE_WHALE_ALERTS else "OFF"
        mercados = monitor_instance.markets if monitor_instance else []
        contagem = {esporte: 0 for esporte in config.SPORT_TAGS}
        for mercado in mercados:
            esporte = mercado.get("_sport")
            if esporte in contagem:
                contagem[esporte] += 1

        grupos = [
            ("NBA", "NBA"),
            ("NFL", "NFL"),
            ("Tênis ATP", "ATP"),
            ("Tênis WTA", "WTA"),
            ("CS2", "CS2"),
            ("VALORANT", "VAL"),
        ]
        resumo_esportes = "  ·  ".join(
            f"{curto} {contagem.get(chave, 0)}" for chave, curto in grupos
        )

        linhas = [
            "🩺 PAINEL DO BOT",
            "━━━━━━━━━━━━━━━━━━━━",
            f"Monitor: {estado}",
            f"Mercados no radar: {len(mercados)}",
            "",
            "⚙️ FILTROS",
            f"Mínimo: ${config.MIN_BET_AMOUNT:.0f}  ·  Oscilação: {config.PRICE_SPIKE_THRESHOLD * 100:.1f}%",
            f"Grandes ordens: {baleias}",
            "",
            "📡 CONEXÕES",
            diagnostico,
            "",
            "🏟️ RADAR POR ESPORTE",
        ]
        if not monitor_ativo:
            linhas.append("Monitor pausado. Nenhum mercado está sendo acompanhado.")
            linhas.append(f"Última configuração: {resumo_esportes}")
            linhas.extend(["", "▶️ Para começar a monitorar: /start"])
        elif mercados:
            linhas.append(resumo_esportes)
        else:
            linhas.append("Carregando a lista de mercados...")
        linhas.extend(["", "📚 Comandos e exemplos: /ajuda"])
        await enviar_mensagem("\n".join(linhas))

    elif texto.startswith("/setbet"):
        try:
            valor = float(texto.split()[1])
            if valor <= 0:
                raise ValueError()
            config.MIN_BET_AMOUNT = valor
            salvar_configuracoes()
            await enviar_mensagem(f"✅ FILTRO ATUALIZADO\nValor mínimo por alerta: ${valor:.2f}\nUse /config para revisar os demais filtros.")
        except Exception:
            await enviar_mensagem("Como usar: /setbet 100\nInforme o valor mínimo em USD. Exemplo: /setbet 100")

    elif texto.startswith("/setspike"):
        try:
            bruto = float(texto.split()[1])
            valor = bruto / 100.0 if bruto > 1.0 else bruto
            if valor <= 0 or valor >= 1.0:
                raise ValueError()
            config.PRICE_SPIKE_THRESHOLD = valor
            salvar_configuracoes()
            if monitor_instance and hasattr(monitor_instance, "tracker"):
                monitor_instance.tracker.threshold = valor
            await enviar_mensagem(f"✅ FILTRO DE OSCILAÇÃO ATUALIZADO\nVariação mínima: {valor * 100:.2f}%\nExemplos: /setspike 0.15 ou /setspike 15")
        except Exception:
            await enviar_mensagem("Como usar: /setspike 0.15 ou /setspike 15\nVocê pode informar a fração (0.15) ou a porcentagem (15).")

    elif texto == "/setwhale":
        config.ENABLE_WHALE_ALERTS = not config.ENABLE_WHALE_ALERTS
        salvar_configuracoes()
        estado = "ATIVADOS" if config.ENABLE_WHALE_ALERTS else "PAUSADOS"
        await enviar_mensagem(f"🐋 ALERTAS DE GRANDES ORDENS {estado}\nUse /setwhale novamente para alternar.")

    else:
        await enviar_mensagem("Comando não reconhecido.\nDigite /ajuda para ver os comandos disponíveis.")


async def iniciar_monitor():
    global monitor_ativo, monitor_instance
    try:
        logger.info("Buscando mercados")
        set_service("monitor", "checking", "carregando mercados")
        snapshot = await fetch_market_snapshot()
        if snapshot is None:
            raise RuntimeError("A API Golazo não conseguiu carregar um snapshot válido.")
        markets = snapshot.get("markets") or []
        logger.info(
            "Golazo carregou %s seleções em %s ligas",
            len(markets), len(snapshot.get("leagues") or []),
        )
        monitor_instance = GolazoMonitor(snapshot)
        set_service("monitor", "ok", f"{len(markets)} seleções carregadas")
        await monitor_instance.run()
    except asyncio.CancelledError:
        motivo = (
            "comando /stop"
            if not monitor_ativo
            else "encerramento do processo ou cancelamento externo"
        )
        set_service("monitor", "warning", f"pausado: {motivo}")
        logger.info("Monitor cancelado (%s)", motivo)
    except Exception as e:
        set_service("monitor", "error", type(e).__name__)
        logger.error("Erro monitor: %s", e)
        await enviar_mensagem("⚠️ O monitor encontrou uma falha e foi interrompido.\nUse /status para conferir os serviços. O detalhe técnico foi registrado no log.")
    finally:
        monitor_ativo = False


async def loop_alert_history():
    while True:
        try:
            if config.LEGACY_POLYMARKET_RESOLUTION_ENABLED:
                atualizados = await update_resolutions()
                set_service("alert_history", "ok", f"{atualizados} resultados históricos atualizados")
                if atualizados:
                    logger.info("Resultados históricos da Polymarket atualizados: %s", atualizados)
            else:
                set_service(
                    "alert_history", "warning",
                    "resolução automática dos resultados Golazo ainda não configurada",
                )
            await asyncio.sleep(300)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            set_service("alert_history", "error", type(exc).__name__)
            logger.warning("Erro ao atualizar histórico: %s", type(exc).__name__)
            await asyncio.sleep(60)


async def loop_odds_value():
    while True:
        try:
            if not monitor_ativo:
                await asyncio.sleep(5)
                continue
            mercados_atuais = monitor_instance.markets if monitor_instance else None
            await check_arbitrage_golazo(mercados_atuais)
            # Interrompe a espera se o monitor for desligado; ao religar,
            # a verificação volta a ocorrer sem aguardar o intervalo inteiro.
            restante = max(
                config.ODDS_API_MIN_CHECK_INTERVAL_SECONDS,
                calcular_intervalo_odds(mercados_atuais),
            )
            set_service("odds_api_schedule", "ok", f"próxima consulta em {restante / 3600:.1f}h")
            while monitor_ativo and restante > 0:
                passo = min(5, restante)
                await asyncio.sleep(passo)
                restante -= passo
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error("Erro odds: %s", type(e).__name__)
            await asyncio.sleep(30)


async def supervisionar_tarefa(nome, fabrica):
    """Reinicia serviços de fundo que terminarem inesperadamente."""
    while True:
        try:
            logger.info("Iniciando tarefa supervisionada: %s", nome)
            await fabrica()
            logger.warning("Tarefa %s terminou; reiniciando em 5 segundos", nome)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Tarefa %s falhou: %s", nome, type(exc).__name__)
        await asyncio.sleep(5)


def _health_response_for_path(path):
    """Return a minimal liveness/readiness response without exposing internals."""
    if path in {"/", "/livez", "/health/live"}:
        return 200, {"status": "alive"}

    if path in {"/healthz", "/readyz", "/health/ready"}:
        services = get_services()
        listener = services.get("telegram_listener")
        sender = services.get("telegram_sender")
        history = services.get("alert_history")
        checks = {
            "telegram_listener": listener.get("state") if listener else "starting",
            "telegram_sender": sender.get("state") if sender else "starting",
            "alert_history": history.get("state") if history else "starting",
        }
        ready = (
            checks["telegram_listener"] == "ok"
            and checks["telegram_sender"] == "ok"
            and checks["alert_history"] != "error"
        )
        return (200 if ready else 503), {
            "status": "ready" if ready else "not_ready",
            "checks": checks,
        }

    return 404, {"status": "not_found"}


async def health_check_handler(reader, writer):
    try:
        request_line = await asyncio.wait_for(reader.readline(), timeout=5)
        try:
            method, target, _version = request_line.decode("ascii", errors="replace").strip().split(maxsplit=2)
        except ValueError:
            status_code, payload = 400, {"status": "bad_request"}
        else:
            if method.upper() != "GET":
                status_code, payload = 405, {"status": "method_not_allowed"}
            else:
                path = target.split("?", 1)[0]
                status_code, payload = _health_response_for_path(path)

        reason = {
            200: "OK", 400: "Bad Request", 404: "Not Found",
            405: "Method Not Allowed", 503: "Service Unavailable",
        }.get(status_code, "Error")
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        headers = (
            f"HTTP/1.1 {status_code} {reason}\r\n"
            "Content-Type: application/json; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Cache-Control: no-store\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        writer.write(headers + body)
        await writer.drain()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.debug("Health check connection ended: %s", type(exc).__name__)
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except (AttributeError, OSError, RuntimeError):
            pass

async def iniciar_servidor_web():
    port = int(os.environ.get("PORT", 8080))
    server = await asyncio.start_server(health_check_handler, "0.0.0.0", port)
    logger.info("Servidor web na porta %s", port)
    async with server:
        await server.serve_forever()


async def main():
    global monitor_ativo, task_monitor
    logger.info("Iniciando bot")
    config.validar_config()
    logger.info(
        "Origem das credenciais: Golazo=%s | Telegram=%s | Odds API=%s",
        "variável de ambiente" if config.GOLAZO_API_KEY_FROM_ENV else "não configurada",
        "variável de ambiente" if config.TELEGRAM_BOT_TOKEN_FROM_ENV else "não configurada",
        "variável de ambiente" if config.ODDS_API_KEY_FROM_ENV else "não configurada",
    )
    carregar_configuracoes()
    inicializar_historico()

    await iniciar_notificador()

    background_tasks = [
        asyncio.create_task(supervisionar_tarefa("health-server", iniciar_servidor_web)),
        asyncio.create_task(supervisionar_tarefa("telegram-listener", escutar_telegram)),
        asyncio.create_task(supervisionar_tarefa("odds-value", loop_odds_value)),
        asyncio.create_task(supervisionar_tarefa("alert-history", loop_alert_history)),
    ]

    if config.AUTO_START:
        monitor_ativo = True
        task_monitor = asyncio.create_task(iniciar_monitor())
        await enviar_mensagem("🤖 BOT ONLINE\nO monitor iniciou automaticamente.\nUse /status para conferir os serviços ou /ajuda para ver os comandos.")
    else:
        await enviar_mensagem("🤖 BOT ONLINE\nO monitor está pausado. Envie /start para começar a acompanhar os mercados.\nUse /ajuda para conhecer os comandos.")

    try:
        await asyncio.gather(*background_tasks)
    except asyncio.CancelledError:
        raise
    finally:
        for task in background_tasks:
            task.cancel()
        if task_monitor and not task_monitor.done():
            task_monitor.cancel()
        await asyncio.gather(*background_tasks, return_exceptions=True)
        if task_monitor:
            await asyncio.gather(task_monitor, return_exceptions=True)
        await fechar_notificador()
        await fechar_sessao_acesapi()
        await fechar_sessao_espn()
        await fechar_sessao_golazo()
        await fechar_sessao_golazo()


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )

    try:
        asyncio.run(main())
    except Exception as e:
        logger.error("Erro fatal: %s", e)
