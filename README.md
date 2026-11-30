# Kroma'store MARKET! — Bot de loja no Telegram

Bot próprio da loja, em Python, com python-telegram-bot v21 + SQLite.
Não precisa de serviços pagos. O bot **nunca compra de fornecedor sozinho**:
ele guarda o saldo pré-pago do cliente, e a entrega é manual (o admin envia
o produto depois da compra).

## O que o bot faz

- **Cliente:** botões em PT-BR — Perfil, Produtos, Carteira, Ajuda,
  Meus pedidos, Meus depósitos.
- **Produtos:** por categoria, com foto, nome, emoji, descrição e preço em
  USDT. Comprar desconta do saldo pré-pago; sem saldo, o bot manda depositar.
- **Depósito:** o cliente escolhe 1, 5, 10, 20 USDT ou outro valor. O bot
  dá um valor exato com centavos únicos (ex.: 1 USDT → 1,00011 USDT).
  O cliente **só paga** — não precisa mandar hash, hora ou comprovante.
  Um verificador procura esse valor exato na TON (TonAPI) e na BEP-20
  (BscScan) a cada 60 segundos e credita o saldo sozinho.
  Pagamentos via FaucetPay são confirmados pelo admin.
- **Código de depósito (fluxo antigo):** o admin gera um código de
  14 caracteres com `/gerarcodigo <valor>` e o cliente resgata em Carteira.
- **Admin:** `/admin` — adicionar produtos passo a passo (nome, descrição,
  preço, categoria, emoji, foto, o que o cliente recebe), ver produtos,
  excluir produtos, ver pedidos pendentes, marcar pedido como entregue
  (`/entregar <nº>`), ver saldo de um cliente (`/saldo <id>`).

## Passo a passo para colocar no ar

### 1. Criar o bot no Telegram
1. Abra o Telegram e procure **@BotFather**.
2. Envie `/newbot`.
3. Escolha um nome (ex.: Kroma'store MARKET!) e um nome de usuário
   terminado em `bot` (ex.: `kromastore_market_bot`).
4. O BotFather vai dar um **token**. Guarde-o — é a senha do bot,
   não partilhe com ninguém.

### 2. Descobrir o seu ID numérico (para ser o admin)
1. Procure **@userinfobot** no Telegram.
2. Envie qualquer mensagem. Ele responde com o seu **Id** (um número).
3. Guarde esse número: é o `ADMIN_TELEGRAM_ID`.

### 3. Preparar o código
```bash
git clone <o seu repositório com esta pasta>
cd bot
cp .env.example .env
# Abra o .env e preencha BOT_TOKEN e ADMIN_TELEGRAM_ID
pip install -r requirements.txt
python bot.py
```

Se aparecer `❌ Falta o BOT_TOKEN`, é porque o `.env` não foi preenchido.
O bot lê as variáveis de ambiente; num servidor, defina-as no painel
do servidor em vez de usar `.env`.

### 4. Publicar no Render (grátis)
1. Crie uma conta grátis em https://render.com e ligue o seu GitHub.
2. Crie um **New → Worker** (ou use o `render.yaml` desta pasta:
   New → Blueprint e escolha o repositório).
3. Em **Environment**, preencha:
   - `BOT_TOKEN` — o token do @BotFather
   - `ADMIN_TELEGRAM_ID` — o seu ID numérico
   - `BSCSCAN_API_KEY` — opcional (sem ela, depósitos BEP-20 são
     confirmados manualmente pelo admin)
   - As carteiras e o e-mail FaucetPay já vêm preenchidos no `render.yaml`.
4. Clique em **Deploy** e espere o log mostrar
   `✅ Kroma'store MARKET! a arrancar... (polling)`.
5. No Telegram, abra o seu bot e envie `/start`.

> No plano gratuito o worker pode dormir quando ninguém usa.
> Se o bot demorar alguns segundos na primeira mensagem, é ele a acordar.
> Para ficar sempre ligado, use um plano pago do Render ou um VPS barato.

### 5. Testar
Siga o `TESTE.md` desta pasta. Teste primeiro sem dinheiro real:
código de depósito, compra com saldo de teste, e o fluxo de admin.

## Comandos

| Comando | Quem | O que faz |
|---|---|---|
| `/start` | todos | Mostra o menu da loja |
| `/admin` | admin | Painel do admin |
| `/adicionarproduto` | admin | Adicionar produto passo a passo |
| `/gerarcodigo <valor>` | admin | Gerar código de depósito de 14 caracteres |
| `/saldo <id>` | admin | Ver o saldo de um cliente |
| `/entregar <nº>` | admin | Marcar um pedido como entregue |
| `/editarpreco <id> <preço>` | admin | Mudar o preço de um produto |
| `/cancelar` | todos | Cancelar a ação atual |

## Ficheiros

- `bot.py` — o bot todo (único ficheiro principal)
- `requirements.txt` — python-telegram-bot v21 **com job-queue**
  (é o job-queue que faz o verificador de depósitos correr a cada 60 s) + aiohttp
- `.env.example` — exemplo das variáveis de ambiente (copie para `.env`)
- `render.yaml` — serviço worker no Render
- `Procfile` — para plataformas tipo Heroku/Railway
- `README.md` — este guia
- `TESTE.md` — lista de testes sem dinheiro real
- `bot.db` — base de dados SQLite (criada sozinha ao arrancar; não envie
  este ficheiro para o GitHub se tiver dados reais)
