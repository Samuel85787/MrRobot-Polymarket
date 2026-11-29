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
| `TELEGRAM_USER_ID` | Não | Restringe comandos a um usuário |
| `AUTO_START` | Não | Inicialização automática do monitor |

No Render, configure essas variáveis na seção **Environment** do serviço. Não coloque segredos em arquivos versionados.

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
