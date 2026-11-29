import asyncio
import json
import logging
import random
import time

import aiohttp
import config
from health_status import set_service, record_latency

logger = logging.getLogger(__name__)

LIMITES_POR_ESPORTE = {
    "NBA": 100,
    "NFL": 50,
    "Tênis ATP": 100,
    "Tênis WTA": 100,
    "CS2": 80,
    "VALORANT": 80,
}


def lista_json(valor):
    if isinstance(valor, list):
        return valor
    if isinstance(valor, str):
        try:
            resultado = json.loads(valor)
            if isinstance(resultado, list):
                return resultado
        except Exception:
            pass
    return []


def normalizar_mercado(original, esporte):
    mercado = dict(original)

    if mercado.get("closed") or not mercado.get("active", True):
        return None

    tipo = str(mercado.get("sportsMarketType") or "").lower()
    if tipo != "moneyline":
        return None

    tokens = lista_json(mercado.get("clobTokenIds"))
    outcomes = lista_json(mercado.get("outcomes"))
    prices = lista_json(mercado.get("outcomePrices"))

    if not tokens or len(tokens) != len(outcomes):
        return None

    mercado["clobTokenIds"] = [str(token) for token in tokens]
    mercado["outcomes"] = [str(outcome) for outcome in outcomes]
    mercado["outcomePrices"] = prices
    mercado["_sport"] = esporte

    return mercado


async def _get_json_with_retry(session, url, params, esporte):
    """Consulta Gamma com retry limitado para erros transitórios."""
    for tentativa in range(3):
        try:
            async with session.get(url, params=params) as resp:
                if resp.status == 200:
                    return await resp.json()
                retryable = resp.status == 429 or 500 <= resp.status < 600
                if not retryable or tentativa == 2:
                    logger.warning("Gamma HTTP %s para %s", resp.status, esporte)
                    return None
                retry_after = resp.headers.get("Retry-After")
                try:
                    espera = min(30.0, max(0.0, float(retry_after))) if retry_after else 2 ** tentativa
                except (TypeError, ValueError):
                    espera = 2 ** tentativa
                logger.warning("Gamma HTTP %s para %s; nova tentativa em %.1fs", resp.status, esporte, espera)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            if tentativa == 2:
                logger.warning("Falha Gamma para %s: %s", esporte, type(exc).__name__)
                return None
            espera = 2 ** tentativa
            logger.warning("Falha temporaria Gamma para %s (%s); nova tentativa em %.1fs", esporte, type(exc).__name__, espera)
        await asyncio.sleep(espera + random.uniform(0, 0.25))
    return None


async def _fetch_sport_markets(session, semaphore, esporte, tag):
    """Fetch one sport with sequential pagination and a shared concurrency limit."""
    encontrados = {}
    consultas_ok = 0
    limite = LIMITES_POR_ESPORTE.get(esporte, 50)

    async with semaphore:
        for pagina in range(5):
            params = {
                "active": "true",
                "closed": "false",
                "limit": 100,
                "offset": pagina * 100,
                "order": "volume24hr",
                "ascending": "false",
                "tag_id": tag,
                "sports_market_types": "moneyline",
                "liquidity_num_min": 500,
            }

            request_started = time.monotonic()
            lote = await _get_json_with_retry(
                session, config.GAMMA_BASE_URL + "/markets", params, esporte
            )
            record_latency("gamma_api", (time.monotonic() - request_started) * 1000)
            if lote is None or not isinstance(lote, list):
                logger.warning("Consulta Gamma incompleta para %s; mantendo snapshot anterior", esporte)
                return esporte, list(encontrados.values()), consultas_ok, False

            consultas_ok += 1
            for original in lote:
                if not isinstance(original, dict):
                    continue
                try:
                    mercado = normalizar_mercado(original, esporte)
                except (ValueError, TypeError):
                    logger.warning("Mercado invalido: %s", original.get("id"))
                    continue
                if mercado is None:
                    continue
                identificador = str(mercado.get("id") or mercado.get("conditionId") or "")
                if identificador and identificador not in encontrados:
                    encontrados[identificador] = mercado
                if len(encontrados) >= limite:
                    break

            if len(encontrados) >= limite or len(lote) < 100:
                break

    logger.info("%s: %s mercados", esporte, len(encontrados))
    return esporte, list(encontrados.values()), consultas_ok, True


async def fetch_active_markets():
    timeout = aiohttp.ClientTimeout(total=20, connect=10)
    limite_concorrencia = max(
        1,
        min(6, int(config.GAMMA_MAX_CONCURRENT_REQUESTS)),
    )
    semaphore = asyncio.Semaphore(limite_concorrencia)

    async with aiohttp.ClientSession(timeout=timeout) as session:
        resultados = await asyncio.gather(*(
            _fetch_sport_markets(session, semaphore, esporte, tag)
            for esporte, tag in config.SPORT_TAGS.items()
        ))

    if any(not completo for _, _, _, completo in resultados):
        set_service("gamma_api", "warning", "consulta parcial; snapshot anterior preservado")
        logger.warning("Gamma parcialmente indisponivel; preservando todos os mercados atuais")
        return None

    consultas_ok = sum(consultas for _, _, consultas, _ in resultados)
    if consultas_ok == 0:
        set_service("gamma_api", "error", "nenhuma consulta concluída")
        logger.error("Gamma indisponivel em todos os esportes; preservando mercados atuais")
        return None

    encontrados = {}
    for _, mercados, _, _ in resultados:
        for mercado in mercados:
            identificador = str(mercado.get("id") or mercado.get("conditionId") or "")
            if identificador and identificador not in encontrados:
                encontrados[identificador] = mercado

    mercados = list(encontrados.values())[:config.MAX_MARKETS_TO_MONITOR]
    set_service(
        "gamma_api", "ok",
        f"{len(mercados)} mercados; {consultas_ok} consultas; até {limite_concorrencia} em paralelo",
    )
    logger.info(
        "Total: %s mercados Gamma (%s consultas, concorrência %s)",
        len(mercados), consultas_ok, limite_concorrencia,
    )
    return mercados
