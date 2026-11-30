# Polymarket Alert Bot

Bot em Python para acompanhar movimentações em mercados da Polymarket, emitir alertas no Telegram e consultar dados esportivos.

## Recursos

- Monitoramento de mercados via Gamma API e CLOB WebSocket.
- Alertas de oscilação de preço e grandes ordens.
- Fila de alertas com prioridade para grandes ordens.
- Comparação de odds e controle de consumo da The Odds API.
- Consultas de tênis pela AcesAPI e dados esportivos.
- Comandos de status, histórico e diagnósticos no Telegram.

## Requisitos

- Python 3.11 ou superior.
- Token de um bot do Telegram e um chat de destino.
- Chaves de API para os recursos pagos que você pretende utilizar.

## Configuração local

1. Clone o repositório.
2. Crie um ambiente virtual e instale as dependências:

   ```bash
   python -m venv .venv
   # Windows PowerShell:
   .venv\Scripts\Activate.ps1
   # Linux/macOS:
   source .venv/bin/activate
   pip install -r requirements.txt
   ```

3. Copie `.env.example` para `.env` e preencha as variáveis necessárias.
4. Inicie o bot:

   ```bash
   python bot_telegram.py
   ```

5. Envie `/start` ao bot no Telegram para iniciar o monitor de mercados.

## Variáveis de ambiente

| Variável | Obrigatória | Finalidade |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | Sim | Token do bot Telegram |
| `TELEGRAM_CHAT_ID` | Sim | Chat que recebe mensagens |
| `ODDS_API_KEY` | Para Odds API | Chave da The Odds API |
| `ACESAPI_API_KEY` | Para recursos AcesAPI | Chave da AcesAPI |
| `ACESAPI_AUTO_ANALYSIS_ENABLED` | Não | Ativa/desativa enriquecimento automático de tênis (padrão `False`) |
| `UPSTASH_REDIS_REST_URL` | Não | URL REST da base Upstash Redis Free |
| `UPSTASH_REDIS_REST_TOKEN` | Não | Token REST privado do Upstash |
| `TELEGRAM_USER_ID` | Não | Restringe comandos a um usuário |
| `AUTO_START` | Não | Inicialização automática do monitor |
| `ODDS_API_MAX_REFERENCE_AGE_SECONDS` | Não | Idade máxima da cotação de referência (padrão 600 s) |
| `ODDS_API_MIN_BOOKMAKERS` | Não | Casas frescas mínimas para consenso (padrão 2, incluindo Pinnacle) |
| `ODDS_API_MAX_BOOKMAKER_DISPERSION_PCT` | Não | Dispersão máxima entre probabilidades sem margem (padrão 8 p.p.) |
| `ANOMALY_MIN_VOLUME_USD` | Não | Volume mínimo recente para pontuar anomalias (padrão US$ 500) |
| `ANOMALY_MIN_SCORE` | Não | Pontuação mínima do radar (padrão 60/100) |
| `ANOMALY_BASELINE_SECONDS` | Não | Janela mínima para construir referência local (padrão 600 s) |
| `ANOMALY_BOOK_MAX_AGE_SECONDS` | Não | Idade máxima do snapshot de profundidade (padrão 30 s) |

No Render, configure essas variáveis na seção **Environment** do serviço. Não coloque segredos em arquivos versionados.

## Precisão dos sinais e radar de anomalias

### Odds Value com consenso

- A consulta usa a região europeia (`regions=eu`) e considera as casas disponíveis nessa região, mantendo uma única região no pedido da The Odds API.
- A referência exige Pinnacle e pelo menos uma casa independente, com atualização de mercado nos últimos 10 minutos por padrão.
- Cada casa tem sua margem removida individualmente; o bot usa a mediana das probabilidades justas. Se a diferença entre as casas ultrapassar 8 pontos percentuais, o sinal é descartado.
- O evento precisa identificar os dois participantes e passar pela validação temporal antes de comparar preços.
- O custo não aumenta por adicionar casas dentro da mesma região; a frequência de consulta e a meta mensal de 50% permanecem inalteradas. Consulte a [documentação de odds da The Odds API](https://the-odds-api.com/liveapi/guides/v4/).

### Radar de anomalias do CLOB

- Uma oscilação só vira alerta de anomalia quando supera o limiar de preço e há pelo menos 10 minutos de observação local.
- A pontuação (0–100) combina magnitude do movimento, desvio robusto do histórico recente (MAD), volume versus referência, fluxo alinhado, desequilíbrio da profundidade e persistência.
- São exigidas pelo menos três observações de preço persistentes e duas evidências independentes entre volume, fluxo e livro.
- O score mede evidência de comportamento anormal do mercado; não é probabilidade de vitória, previsão de resultado nem prova de informação privilegiada.
- O radar usa dados já recebidos pelo CLOB WebSocket e não chama AcesAPI nem adiciona chamadas pagas.


## Economia dos créditos AcesAPI

A análise automática de tênis em alertas Odds Value fica **desativada por padrão** (`ACESAPI_AUTO_ANALYSIS_ENABLED=False`). Para a The Odds API, a meta padrão de uso é 50% da franquia (250 de 500 créditos), alterável por `ODDS_API_TARGET_USAGE_RATIO`. Os comandos manuais `/tenis`, `/h2h` e `/prejogo` continuam disponíveis. Uma análise pré-jogo completa pode custar até 15 créditos sem cache.

O cache das respostas AcesAPI dura 24 horas e normaliza nomes e pares H2H para evitar consultas equivalentes. Para manter cache e orçamento mesmo após reinicializações do Render Free, o projeto suporta Upstash Redis REST opcional.

### Upstash Redis Free (opcional)

1. Crie uma base Redis no plano **Free** em https://console.upstash.com/.
2. Copie o **HTTPS REST URL** e o **REST Token** da base.
3. No Render, adicione `UPSTASH_REDIS_REST_URL` e `UPSTASH_REDIS_REST_TOKEN` como variáveis de ambiente.
4. Mantenha `ACESAPI_AUTO_ANALYSIS_ENABLED=False` para não gastar créditos automaticamente. Só habilite com `True` se realmente quiser a análise automática.

Com as duas variáveis configuradas, o contador de créditos usa uma reserva atômica de 30 dias e o cache de respostas fica no Redis. Se o Redis configurado estiver indisponível, novas consultas AcesAPI são bloqueadas por segurança. Sem Upstash, o bot usa o contador/cache local; no Render Free, esses dados locais podem ser perdidos em reinicializações.

O código não cria a conta nem ativa plano pago. Selecione somente o plano Free no Upstash e não habilite Pay as You Go/upgrade automático.

## Persistência no Render gratuito

O histórico usa SQLite local por padrão (alert_history.db). No Render Free, o sistema de arquivos é efêmero: o banco local pode ser apagado em suspensão, reinicialização ou novo deploy. Portanto, o histórico, cooldowns e contadores locais de consumo **não devem ser considerados armazenamento permanente** nesse plano.

Não foi habilitado disco persistente nem banco pago. Para tornar esses dados duráveis será necessário configurar um banco externo gratuito/pago e adaptar a conexão; isso não está ativado por padrão nesta versão.

## Testes

Execute a suíte com:

```bash
python -m unittest discover -s tests -v
```

## Segurança

- Nunca versione `.env`, tokens, chaves de API, IDs pessoais de chat ou arquivos de configuração locais.
- Use chaves distintas para desenvolvimento e produção.
- Se uma chave foi publicada em algum momento, considere-a comprometida e gere uma nova no provedor.
