# Golazo44 Market Alert Bot

Bot em Python para monitorar mercados esportivos da Golazo44 (API 4casters), enviar alertas ao Telegram e comparar preços com odds de referência independentes.

## Recursos

- Carga inicial de ligas e livros de ofertas via REST (getLeagues e getOrderbook v2).
- Atualizações em tempo real pelo Price Feed WebSocket.
- Alertas de encurtamento/alongamento de odds com probabilidade implícita.
- Alertas de grandes ofertas em aberto, com valor ainda não correspondido quando disponível.
- Fila de alertas com prioridade para ofertas grandes.
- Odds Value comparando odds Golazo com consenso sem margem da The Odds API.
- Comissão taker lida do perfil da conta e incluída no EV estimado.
- Consultas de tênis pela AcesAPI, análises ESPN, histórico e comandos Telegram.
- Comandos de status, latência, consumo e diagnósticos.

## Integração Golazo / 4casters

A chave é criada na conta Golazo44 em **Minha conta → Segurança → Chaves de API**. Configure-a como GOLAZO_API_KEY no ambiente do bot. A mesma chave autentica REST e WebSocket pelo cabeçalho Authorization.

Endpoints utilizados:

- REST base: https://api.4casters.io
- Ligas: GET /exchange/getLeagues
- Orderbooks: GET /exchange/v2/getOrderbook?league={league}
- Perfil da conta: GET /user/getMe (leitura de commissionCharged)
- Price Feed: wss://streaming-api.4casters.io/price-stream

O bot usa o Price Feed com filtro por ligas. Os eventos orderUpdate, gameUpdate e matchedVolumeUpdate atualizam as ofertas, os dados do jogo e o volume correspondido.

### Interpretação dos dados e limites

A Golazo usa odds americanas. O bot converte essas odds para formato decimal e para probabilidade implícita antes de calcular oscilações.

O Price Feed não é um histórico público de todos os negócios executados: as atualizações de ofertas representam ordens abertas visíveis à conta autenticada e às contrapartes que podem ser correspondidas. Portanto:

- Um alerta de grande ordem significa **oferta em aberto**, não aposta já correspondida.
- O volume disponível é uma estimativa baseada nos campos da oferta; uma oferta pode mudar, ser reduzida ou retirada.
- O alerta de movimento mede mudança na melhor odd/probabilidade implícita observável, não uma mudança de preço de contrato binário.
- O monitor não envia ordens, não cancela apostas e não usa o Orders WebSocket para operar.

## Requisitos

- Python 3.11 ou superior.
- Chave de API Golazo44.
- Token de bot do Telegram e chat de destino.
- ODDS_API_KEY opcional para o módulo Odds Value.
- ACESAPI_API_KEY opcional para análises adicionais de tênis.

## Configuração local

1. Clone o repositório.
2. Crie e ative um ambiente virtual, depois instale as dependências:

   python -m venv .venv
   # Windows PowerShell:
   .venv\Scripts\Activate.ps1
   # Linux/macOS:
   source .venv/bin/activate
   pip install -r requirements.txt

3. Copie .env.example para .env e preencha as variáveis.
4. Inicie o bot:

   python bot_telegram.py

5. Envie /start no Telegram para iniciar o monitor.

## Variáveis de ambiente principais

| Variável | Obrigatória | Finalidade |
|---|---|---|
| GOLAZO_API_KEY | Sim | Chave criada na conta Golazo44 |
| GOLAZO_API_BASE_URL | Não | Base REST (padrão https://api.4casters.io) |
| GOLAZO_PRICE_WS_URL | Não | Price Feed WebSocket |
| GOLAZO_LEAGUES | Não | Sobrescreve a lista de ligas; use códigos exatos retornados pela API |
| GOLAZO_COMMISSION_RATE | Não | Comissão taker de fallback se o perfil não responder |
| TELEGRAM_BOT_TOKEN | Sim | Token do bot Telegram |
| TELEGRAM_CHAT_ID | Sim | Chat que recebe mensagens |
| ODDS_API_KEY | Opcional | Fonte externa de odds para Odds Value |
| ACESAPI_API_KEY | Opcional | Análises de tênis |
| AUTO_START | Não | Inicia o monitor sem comando /start |
| LEGACY_POLYMARKET_RESOLUTION_ENABLED | Não | Mantém a consulta Gamma apenas para resolver alertas históricos antigos; padrão False |

No Render, configure os segredos na seção **Environment** do serviço. Nunca coloque chaves reais em arquivos versionados.

### Seleção das ligas

Por padrão, o adapter consulta getLeagues e seleciona códigos reconhecidos para NBA, NFL, ATP, WTA, CS2 e VALORANT. Caso os códigos retornados pela conta usem nomes diferentes, informe os códigos reais em GOLAZO_LEAGUES. O formato é CODIGO:Categoria, separados por vírgula; por exemplo, ATP:Tênis ATP.

Não use exemplos sem antes verificar os códigos que a sua conta recebe.

## Odds Value

O Odds Value mantém a The Odds API como fonte externa de referência:

- exige Pinnacle e pelo menos uma casa independente;
- remove a margem de cada casa e usa a mediana das probabilidades justas;
- rejeita referências antigas e dispersão acima do limite configurado;
- associa partidas por participantes e horário;
- compara a probabilidade de referência com a melhor oferta Golazo da seleção;
- estima comissão taker usando commissionCharged do perfil da conta, quando disponível.

O EV é estimado a partir da melhor oferta visível e da comissão. Não garante que a oferta permaneça disponível nem que a aposta seja correspondida. O módulo não envia apostas.

Para economizar créditos, o polling da The Odds API mantém rotação de esportes, limite por ciclo e meta de consumo configurável.

## Alertas e histórico

O histórico SQLite continua registrando os alertas. Os registros antigos da Polymarket permanecem no banco, mas a resolução automática via Gamma fica desativada por padrão depois da migração. Para consultar resultados antigos da Polymarket, é possível habilitar explicitamente LEGACY_POLYMARKET_RESOLUTION_ENABLED=True; isso reativa chamadas à API Gamma apenas para os registros legados.

A resolução automática dos mercados Golazo ainda precisa de uma fonte documentada de resultados/liquidação antes de ser ativada. Por isso, os novos registros Golazo não são marcados como ganhos/perdas automaticamente.

## Análise de tênis e dados esportivos

A análise automática de tênis nos alertas Odds Value fica desativada por padrão (ACESAPI_AUTO_ANALYSIS_ENABLED=False) para preservar créditos. Os comandos manuais de perfil, confronto e pré-jogo continuam disponíveis.

O projeto suporta Upstash Redis REST opcional para cache e controle de consumo da AcesAPI.

## Persistência no Render gratuito

O histórico usa SQLite local por padrão. No Render Free, o sistema de arquivos é efêmero: o banco pode ser apagado em suspensão, reinicialização ou novo deploy. Portanto, histórico, cooldowns e contadores locais não devem ser considerados armazenamento permanente nesse plano.

## Testes

Execute:

   python -m unittest discover -s tests -v

Os testes unitários cobrem conversão de odds, identificação de ligas, normalização de ofertas e cálculo de EV. A validação ponta a ponta exige uma chave nova válida configurada no ambiente e uma conta com ligas disponíveis.

## Segurança

- Nunca versione .env, tokens, chaves de API ou IDs pessoais.
- Restrinja a chave por IP quando o ambiente de produção tiver IP de saída fixo.
- Use expiração quando possível e revogue imediatamente qualquer chave publicada.
- Não registre cabeçalhos de autorização nos logs.
