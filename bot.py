#!/usr/bin/env python3
"""
Kroma'store MARKET! — bot de loja no Telegram (PT-BR)
=====================================================
Bot próprio da loja, feito com python-telegram-bot v21 (async) + SQLite.

O que ele faz:
- Mostra produtos por categoria, com foto, nome, emoji, descrição e preço em USDT.
- Guarda saldo pré-pago por cliente. O bot NUNCA compra de fornecedor sozinho.
  A entrega é manual: ao comprar, o pedido fica "aguardando entrega" e o
  admin é avisado para enviar o produto ao cliente.
- Depósito por valor único: o cliente escolhe um valor (1, 5, 10, 20 USDT
  ou outro), o bot soma centavos aleatórios e únicos (ex.: 1 USDT vira
  1,00011 USDT) e mostra o valor exato a pagar. O cliente SÓ PAGA, não
  precisa mandar hash, hora ou comprovante. Um verificador em segundo plano
  procura esse valor exato na rede TON (TonAPI) e na BEP-20 (BscScan) e,
  quando encontra, credita o saldo sozinho e avisa o cliente.
- Fluxo antigo (legado) de código de depósito: o admin gera um código de
  14 caracteres com /gerarcodigo <valor>, e o cliente resgata em Carteira.
- Admin (/admin, só ADMIN_TELEGRAM_ID): adiciona produtos passo a passo,
  lista/edita/exclui produtos, vê pedidos pendentes, marca pedido como
  entregue e consulta o saldo de um cliente.

Configuração: tudo por variáveis de ambiente (ver .env.example).
Nenhum token real está neste ficheiro.
"""

import asyncio
import logging
import os
import random
import re
import secrets
import sqlite3
import string
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

import aiohttp
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

# ---------------------------------------------------------------------------
# Configuração
# ---------------------------------------------------------------------------
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("kromastore")

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
ADMIN_ID = int(os.environ.get("ADMIN_TELEGRAM_ID", "0") or 0)
TON_WALLET = os.environ.get(
    "TON_WALLET", "UQB5aOuK3kNgFTNdPoAqc7JAZrAGASAZq8S0T_bkpi0Y2rdf"
)
BEP20_WALLET = os.environ.get(
    "BEP20_WALLET", "0x1946e7630126c53468FB6dB538A452193C516094"
)
FAUCETPAY_EMAIL = os.environ.get("FAUCETPAY_EMAIL", "norzitoa@gmail.com")
BSCSCAN_API_KEY = os.environ.get("BSCSCAN_API_KEY", "")
DB_PATH = os.environ.get("DB_PATH", os.path.join(os.path.dirname(__file__), "bot.db"))

STORE_NAME = "Kroma'store MARKET!"
CURRENCY = "USDT"
# 1 USDT = 1_000_000 micro-unidades (6 casas decimais, igual ao USDT na TON).
MICRO = 1_000_000
# Contrato do USDT na BNB Smart Chain (BEP-20).
USDT_BEP20_CONTRACT = "0x55d398326f99059fF775485246999027B3197955"
TONAPI_URL = "https://tonapi.io/v2/accounts/{address}/transactions?limit=20"
BSCSCAN_URL = "https://api.bscscan.com/api"

# ---------------------------------------------------------------------------
# Dinheiro (em micro-USDT, inteiro — nunca usar float para dinheiro)
# ---------------------------------------------------------------------------

def fmt_usdt(micro: int) -> str:
    """1_000_110 -> '1,00011' (formato PT-BR, vírgula decimal)."""
    texto = f"{micro / MICRO:.6f}".rstrip("0").rstrip(".")
    return texto.replace(".", ",")


def parse_usdt(texto: str):
    """'1,5' ou '1.5' -> 1_500_000 micro. Devolve None se for inválido."""
    try:
        valor = Decimal(texto.strip().replace(",", "."))
    except InvalidOperation:
        return None
    if valor <= 0 or valor > Decimal("100000"):
        return None
    return int(valor * MICRO)


# ---------------------------------------------------------------------------
# Banco de dados (SQLite, stdlib)
# ---------------------------------------------------------------------------

def get_db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            telegram_id INTEGER PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            balance_micro INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            price_micro INTEGER NOT NULL,
            category TEXT NOT NULL DEFAULT 'Geral',
            emoji TEXT NOT NULL DEFAULT '🛍️',
            photo_file_id TEXT,
            delivery_text TEXT NOT NULL DEFAULT '',
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            product_id INTEGER NOT NULL,
            price_micro INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'awaiting_delivery',
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS deposits (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            base_micro INTEGER NOT NULL,
            exact_micro INTEGER NOT NULL UNIQUE,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS codes (
            code TEXT PRIMARY KEY,
            amount_micro INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'unused',
            created_by INTEGER,
            used_by INTEGER,
            created_at TEXT NOT NULL
        );
        """
    )
    conn.commit()
    conn.close()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def ensure_user(telegram_id: int, username: str | None, first_name: str):
    conn = get_db()
    conn.execute(
        "INSERT OR IGNORE INTO users (telegram_id, username, first_name, balance_micro, created_at)"
        " VALUES (?, ?, ?, 0, ?)",
        (telegram_id, username, first_name, now_iso()),
    )
    conn.execute(
        "UPDATE users SET username = ?, first_name = ? WHERE telegram_id = ?",
        (username, first_name, telegram_id),
    )
    conn.commit()
    conn.close()


def get_balance(telegram_id: int) -> int:
    conn = get_db()
    row = conn.execute(
        "SELECT balance_micro FROM users WHERE telegram_id = ?", (telegram_id,)
    ).fetchone()
    conn.close()
    return row["balance_micro"] if row else 0


def add_balance(telegram_id: int, amount_micro: int):
    conn = get_db()
    conn.execute(
        "UPDATE users SET balance_micro = balance_micro + ? WHERE telegram_id = ?",
        (amount_micro, telegram_id),
    )
    conn.commit()
    conn.close()


def make_unique_exact_amount(base_micro: int) -> int:
    """Soma centavos aleatórios e únicos: 1 USDT -> 1,00011 a 1,00999 USDT."""
    conn = get_db()
    for _ in range(100):
        # 100 a 999 micro = 0,000100 a 0,000999 USDT (ex.: 110 = 0,00011).
        exact = base_micro + random.randint(100, 999)
        row = conn.execute(
            "SELECT 1 FROM deposits WHERE exact_micro = ? AND status = 'pending'",
            (exact,),
        ).fetchone()
        if not row:
            conn.close()
            return exact
    conn.close()
    raise RuntimeError("Não consegui gerar um valor único. Tente novamente.")


def gerar_codigo() -> str:
    """Código de depósito de 14 caracteres (letras e números, sem confusos)."""
    alfabeto = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alfabeto) for _ in range(14))


# ---------------------------------------------------------------------------
# Teclados e textos
# ---------------------------------------------------------------------------

MAIN_KEYBOARD = ReplyKeyboardMarkup(
    [
        ["Perfil", "Produtos"],
        ["Carteira", "Ajuda"],
        ["Meus pedidos", "Meus depósitos"],
    ],
    resize_keyboard=True,
)

FAQ = {
    "como_depositar": (
        "💰 *Como depositar*\n\n"
        "1. Toque em *Carteira* e escolha o valor (1, 5, 10, 20 USDT ou outro valor).\n"
        "2. O bot vai mostrar um valor exato com centavos únicos, por exemplo "
        "1,00011 USDT para um depósito de 1 USDT. Cada cliente recebe centavos "
        "diferentes, e é por esse valor que sabemos que o pagamento é seu.\n"
        "3. Pague esse valor exato em TON, BEP-20 ou FaucetPay.\n"
        "4. Pronto — você só precisa pagar, não precisa mandar hash, hora ou "
        "comprovante. Quando o pagamento chegar, o saldo entra na sua Carteira "
        "e o bot avisa você aqui."
    ),
    "codigo": (
        "🔑 *Código de depósito (14 caracteres)*\n\n"
        "Se você recebeu um código de depósito, toque em *Carteira* e depois em "
        "“Resgatar código”. Envie o código de 14 caracteres e o valor entra no "
        "seu saldo na hora.\n\n"
        "Se você não tem um código, toque em “Solicitar um código de depósito” "
        "que o suporte da loja vai te ajudar."
    ),
    "pagamentos": (
        "💳 *Pagamentos aceites*\n\n"
        "• TON — carteira da loja na rede TON\n"
        "• BEP-20 — USDT na BNB Smart Chain\n"
        "• FaucetPay — conta da loja no FaucetPay\n\n"
        "O endereço de pagamento aparece quando você escolhe o valor em "
        "*Carteira*. Pague sempre o valor exato com os centavos únicos."
    ),
    "saldo": (
        "👛 *Saldo pré-pago*\n\n"
        "O seu saldo fica guardado na Carteira do bot. Você deposita antes e "
        "usa esse saldo para comprar. O bot nunca compra nada sozinho: quando "
        "você compra um produto, o valor é descontado do seu saldo e o pedido "
        "fica aguardando o envio pelo suporte da loja."
    ),
}


def is_admin(user_id: int) -> bool:
    return ADMIN_ID != 0 and user_id == ADMIN_ID


async def notify_admin(context: ContextTypes.DEFAULT_TYPE, texto: str):
    if ADMIN_ID:
        try:
            await context.bot.send_message(chat_id=ADMIN_ID, text=texto)
        except Exception as exc:  # noqa: BLE001 - admin pode ter bloqueado o bot
            logger.warning("Não consegui avisar o admin: %s", exc)


# ---------------------------------------------------------------------------
# Cliente — /start, perfil, ajuda
# ---------------------------------------------------------------------------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    ensure_user(user.id, user.username, user.first_name or "")
    await update.message.reply_text(
        f"Olá, {user.first_name or 'bem-vindo(a)'}! 👋\n\n"
        f"Bem-vindo(a) à *{STORE_NAME}*.\n"
        "Aqui você vê os produtos, deposita saldo na Carteira e compra com "
        "USDT.\n\n"
        "Use os botões abaixo para navegar.",
        reply_markup=MAIN_KEYBOARD,
        parse_mode="Markdown",
    )


async def perfil(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    ensure_user(user.id, user.username, user.first_name or "")
    saldo = get_balance(user.id)
    conn = get_db()
    pedidos = conn.execute(
        "SELECT COUNT(*) AS n FROM orders WHERE user_id = ?", (user.id,)
    ).fetchone()["n"]
    conn.close()
    await update.message.reply_text(
        "👤 *Perfil*\n\n"
        f"Nome: {user.first_name or '-'}\n"
        f"Usuário: @{user.username or '-'}\n"
        f"ID: `{user.id}`\n"
        f"Saldo: *{fmt_usdt(saldo)} USDT*\n"
        f"Pedidos: {pedidos}",
        parse_mode="Markdown",
        reply_markup=MAIN_KEYBOARD,
    )


async def ajuda(update: Update, context: ContextTypes.DEFAULT_TYPE):
    teclado = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("💰 Como depositar?", callback_data="faq_como_depositar")],
            [InlineKeyboardButton("🔑 Código de depósito", callback_data="faq_codigo")],
            [InlineKeyboardButton("💳 Pagamentos aceites", callback_data="faq_pagamentos")],
            [InlineKeyboardButton("👛 Saldo pré-pago", callback_data="faq_saldo")],
            [InlineKeyboardButton("🙋 Falar com o suporte", callback_data="falar_suporte")],
        ]
    )
    await update.message.reply_text(
        "❓ *Ajuda*\n\nEscolha uma dúvida abaixo:",
        parse_mode="Markdown",
        reply_markup=teclado,
    )


# ---------------------------------------------------------------------------
# Cliente — produtos e compra
# ---------------------------------------------------------------------------

async def listar_produtos(update: Update, context: ContextTypes.DEFAULT_TYPE):
    conn = get_db()
    categorias = conn.execute(
        "SELECT DISTINCT category FROM products WHERE active = 1 ORDER BY category"
    ).fetchall()
    conn.close()
    if not categorias:
        await update.message.reply_text(
            "Ainda não há produtos na loja. Volte em breve! 🛍️",
            reply_markup=MAIN_KEYBOARD,
        )
        return
    teclado = [
        [InlineKeyboardButton(f"📂 {c['category']}", callback_data=f"cat_{c['category']}")]
        for c in categorias
    ]
    await update.message.reply_text(
        "🛍️ *Produtos*\n\nEscolha uma categoria:",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(teclado),
    )


async def mostrar_categoria(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    categoria = query.data[len("cat_"):]
    conn = get_db()
    produtos = conn.execute(
        "SELECT id, name, emoji, price_micro FROM products "
        "WHERE active = 1 AND category = ? ORDER BY name",
        (categoria,),
    ).fetchall()
    conn.close()
    if not produtos:
        await query.edit_message_text("Nenhum produto nesta categoria.")
        return
    teclado = [
        [
            InlineKeyboardButton(
                f"{p['emoji']} {p['name']} — {fmt_usdt(p['price_micro'])} USDT",
                callback_data=f"prod_{p['id']}",
            )
        ]
        for p in produtos
    ]
    teclado.append([InlineKeyboardButton("⬅️ Voltar", callback_data="voltar_produtos")])
    await query.edit_message_text(
        f"📂 *{categoria}*",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(teclado),
    )


async def mostrar_produto(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    prod_id = int(query.data[len("prod_"):])
    conn = get_db()
    prod = conn.execute("SELECT * FROM products WHERE id = ?", (prod_id,)).fetchone()
    conn.close()
    if not prod:
        await query.edit_message_text("Produto não encontrado.")
        return
    texto = (
        f"{prod['emoji']} *{prod['name']}*\n\n"
        f"📂 Categoria: {prod['category']}\n"
        f"💰 Preço: *{fmt_usdt(prod['price_micro'])} USDT*\n\n"
        f"{prod['description']}"
    )
    teclado = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🛒 Comprar", callback_data=f"buy_{prod['id']}")],
            [InlineKeyboardButton("⬅️ Voltar", callback_data="voltar_produtos")],
        ]
    )
    if prod["photo_file_id"]:
        await query.message.reply_photo(
            photo=prod["photo_file_id"], caption=texto,
            parse_mode="Markdown", reply_markup=teclado,
        )
        await query.delete_message()
    else:
        await query.edit_message_text(texto, parse_mode="Markdown", reply_markup=teclado)


async def comprar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user = update.effective_user
    prod_id = int(query.data[len("buy_"):])
    conn = get_db()
    prod = conn.execute("SELECT * FROM products WHERE id = ?", (prod_id,)).fetchone()
    conn.close()
    if not prod:
        await query.edit_message_text("Produto não encontrado.")
        return
    saldo = get_balance(user.id)
    if saldo < prod["price_micro"]:
        await query.edit_message_text(
            "⚠️ *Saldo insuficiente*\n\n"
            f"Preço: *{fmt_usdt(prod['price_micro'])} USDT*\n"
            f"Seu saldo: *{fmt_usdt(saldo)} USDT*\n\n"
            "Deposite saldo em *Carteira* e tente novamente.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("💰 Ir para Carteira", callback_data="ir_carteira")]]
            ),
        )
        return
    teclado = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("✅ Confirmar compra", callback_data=f"confirm_{prod['id']}")],
            [InlineKeyboardButton("❌ Cancelar", callback_data=f"prod_{prod['id']}")],
        ]
    )
    await query.edit_message_text(
        f"🛒 *Confirmar compra*\n\n"
        f"{prod['emoji']} {prod['name']}\n"
        f"Preço: *{fmt_usdt(prod['price_micro'])} USDT*\n"
        f"Seu saldo após a compra: *{fmt_usdt(saldo - prod['price_micro'])} USDT*",
        parse_mode="Markdown",
        reply_markup=teclado,
    )


async def confirmar_compra(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user = update.effective_user
    prod_id = int(query.data[len("confirm_"):])
    conn = get_db()
    prod = conn.execute("SELECT * FROM products WHERE id = ?", (prod_id,)).fetchone()
    if not prod:
        conn.close()
        await query.edit_message_text("Produto não encontrado.")
        return
    saldo = conn.execute(
        "SELECT balance_micro FROM users WHERE telegram_id = ?", (user.id,)
    ).fetchone()["balance_micro"]
    if saldo < prod["price_micro"]:
        conn.close()
        await query.edit_message_text(
            "⚠️ Saldo insuficiente. Deposite saldo em Carteira e tente novamente."
        )
        return
    conn.execute(
        "UPDATE users SET balance_micro = balance_micro - ? WHERE telegram_id = ?",
        (prod["price_micro"], user.id),
    )
    cur = conn.execute(
        "INSERT INTO orders (user_id, product_id, price_micro, status, created_at)"
        " VALUES (?, ?, ?, 'awaiting_delivery', ?)",
        (user.id, prod_id, prod["price_micro"], now_iso()),
    )
    pedido_id = cur.lastrowid
    conn.commit()
    conn.close()
    await query.edit_message_text(
        "✅ *Compra confirmada!*\n\n"
        f"Pedido nº *{pedido_id}* — {prod['emoji']} {prod['name']}\n"
        f"Valor: *{fmt_usdt(prod['price_micro'])} USDT*\n\n"
        "Seu pedido está aguardando entrega. O suporte da loja vai enviar "
        "o que você comprou. Você pode acompanhar em *Meus pedidos*.",
        parse_mode="Markdown",
    )
    await notify_admin(
        context,
        f"🛒 *Novo pedido nº {pedido_id}*\n\n"
        f"Cliente: {user.first_name or ''} (@{user.username or '-'}, ID `{user.id}`)\n"
        f"Produto: {prod['emoji']} {prod['name']}\n"
        f"Valor: {fmt_usdt(prod['price_micro'])} USDT\n"
        f"O que o cliente recebe: {prod['delivery_text'] or '(não informado)'}\n\n"
        f"Marque como entregue com /entregar {pedido_id}",
    )


async def meus_pedidos(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    conn = get_db()
    pedidos = conn.execute(
        "SELECT o.id, o.status, o.price_micro, p.name, p.emoji FROM orders o "
        "JOIN products p ON p.id = o.product_id WHERE o.user_id = ? "
        "ORDER BY o.id DESC LIMIT 10",
        (user.id,),
    ).fetchall()
    conn.close()
    if not pedidos:
        await update.message.reply_text(
            "Você ainda não tem pedidos. 🛍️", reply_markup=MAIN_KEYBOARD
        )
        return
    status_txt = {"awaiting_delivery": "⏳ Aguardando entrega", "delivered": "✅ Entregue"}
    linhas = [
        f"#{p['id']} {p['emoji']} {p['name']} — {fmt_usdt(p['price_micro'])} USDT — "
        f"{status_txt.get(p['status'], p['status'])}"
        for p in pedidos
    ]
    await update.message.reply_text(
        "📦 *Meus pedidos*\n\n" + "\n".join(linhas),
        parse_mode="Markdown",
        reply_markup=MAIN_KEYBOARD,
    )


# ---------------------------------------------------------------------------
# Cliente — Carteira, depósito, código
# ---------------------------------------------------------------------------

async def carteira(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Chamado por botão do teclado (mensagem) ou por callback (ir_carteira).
    if update.callback_query:
        query = update.callback_query
        await query.answer()
        user = update.effective_user
        saldo = get_balance(user.id)
        teclado = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("💰 Depositar", callback_data="depositar")],
                [InlineKeyboardButton("🔑 Resgatar código", callback_data="resgatar_codigo")],
                [InlineKeyboardButton("🙋 Solicitar um código de depósito", callback_data="solicitar_codigo")],
            ]
        )
        await query.message.reply_text(
            f"👛 *Carteira*\n\nSaldo: *{fmt_usdt(saldo)} USDT*",
            parse_mode="Markdown",
            reply_markup=teclado,
        )
        return
    user = update.effective_user
    saldo = get_balance(user.id)
    teclado = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("💰 Depositar", callback_data="depositar")],
            [InlineKeyboardButton("🔑 Resgatar código", callback_data="resgatar_codigo")],
            [InlineKeyboardButton("🙋 Solicitar um código de depósito", callback_data="solicitar_codigo")],
        ]
    )
    await update.message.reply_text(
        f"👛 *Carteira*\n\nSaldo: *{fmt_usdt(saldo)} USDT*",
        parse_mode="Markdown",
        reply_markup=teclado,
    )


async def escolher_valor_deposito(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    teclado = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("1 USDT", callback_data="dep_1"),
                InlineKeyboardButton("5 USDT", callback_data="dep_5"),
            ],
            [
                InlineKeyboardButton("10 USDT", callback_data="dep_10"),
                InlineKeyboardButton("20 USDT", callback_data="dep_20"),
            ],
            [InlineKeyboardButton("✏️ Outro valor", callback_data="dep_outro")],
        ]
    )
    await query.edit_message_text(
        "💰 *Depositar*\n\nEscolha o valor do depósito:",
        parse_mode="Markdown",
        reply_markup=teclado,
    )


def texto_pagamento(exact_micro: int) -> str:
    return (
        "💰 *Pague este valor exato:*\n\n"
        f"👉 *{fmt_usdt(exact_micro)} USDT*\n\n"
        "Os centavos são únicos só para você — é por esse valor que sabemos "
        "que o pagamento é seu. Você só precisa pagar, não precisa mandar "
        "hash, hora ou comprovante.\n\n"
        "*TON:*\n"
        f"`{TON_WALLET}`\n\n"
        "*BEP-20 (USDT na BNB Smart Chain):*\n"
        f"`{BEP20_WALLET}`\n\n"
        "*FaucetPay:*\n"
        f"`{FAUCETPAY_EMAIL}`\n\n"
        "Quando o pagamento chegar, o saldo entra na sua Carteira e o bot "
        "avisa você aqui. Pagamentos via FaucetPay são confirmados pelo "
        "suporte — se demorar, toque em “Falar com o suporte”."
    )


async def criar_deposito(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user = update.effective_user
    base = int(query.data[len("dep_"):]) * MICRO
    try:
        exact = make_unique_exact_amount(base)
    except RuntimeError as exc:
        await query.edit_message_text(str(exc))
        return
    conn = get_db()
    conn.execute(
        "INSERT INTO deposits (user_id, base_micro, exact_micro, status, created_at)"
        " VALUES (?, ?, ?, 'pending', ?)",
        (user.id, base, exact, now_iso()),
    )
    conn.commit()
    conn.close()
    await query.edit_message_text(texto_pagamento(exact), parse_mode="Markdown")


async def meus_depositos(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    conn = get_db()
    deps = conn.execute(
        "SELECT exact_micro, status, created_at FROM deposits WHERE user_id = ? "
        "ORDER BY id DESC LIMIT 10",
        (user.id,),
    ).fetchall()
    conn.close()
    if not deps:
        await update.message.reply_text(
            "Você ainda não tem depósitos. Toque em Carteira para depositar.",
            reply_markup=MAIN_KEYBOARD,
        )
        return
    status_txt = {"pending": "⏳ Aguardando pagamento", "confirmed": "✅ Confirmado"}
    linhas = [
        f"{fmt_usdt(d['exact_micro'])} USDT — {status_txt.get(d['status'], d['status'])}"
        for d in deps
    ]
    await update.message.reply_text(
        "💰 *Meus depósitos*\n\n" + "\n".join(linhas),
        parse_mode="Markdown",
        reply_markup=MAIN_KEYBOARD,
    )


# Conversa: valor personalizado de depósito
DEP_VALOR = 1
# Conversa: resgatar código
RESGATAR_CODIGO = 1


async def pedir_outro_valor(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    await query.edit_message_text(
        "✏️ Envie o valor do depósito em USDT (exemplo: 3 ou 2,5)."
    )
    return DEP_VALOR


async def receber_outro_valor(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    micro = parse_usdt(update.message.text or "")
    if micro is None:
        await update.message.reply_text(
            "Valor inválido. Envie um número, por exemplo: 3 ou 2,5."
        )
        return DEP_VALOR
    try:
        exact = make_unique_exact_amount(micro)
    except RuntimeError as exc:
        await update.message.reply_text(str(exc))
        return ConversationHandler.END
    conn = get_db()
    conn.execute(
        "INSERT INTO deposits (user_id, base_micro, exact_micro, status, created_at)"
        " VALUES (?, ?, ?, 'pending', ?)",
        (user.id, micro, exact, now_iso()),
    )
    conn.commit()
    conn.close()
    await update.message.reply_text(texto_pagamento(exact), parse_mode="Markdown")
    return ConversationHandler.END


async def pedir_codigo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    await query.edit_message_text(
        "🔑 Envie seu *código de depósito (14 caracteres)*.",
        parse_mode="Markdown",
    )
    return RESGATAR_CODIGO


async def receber_codigo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    codigo = (update.message.text or "").strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{14}", codigo):
        await update.message.reply_text(
            "Esse código não parece válido. O código tem 14 caracteres "
            "(letras e números). Envie novamente ou toque em Cancelar com /cancelar."
        )
        return RESGATAR_CODIGO
    conn = get_db()
    row = conn.execute("SELECT * FROM codes WHERE code = ?", (codigo,)).fetchone()
    if not row:
        conn.close()
        await update.message.reply_text(
            "❌ Código não encontrado. Confira o código e tente novamente, "
            "ou toque em “Solicitar um código de depósito”."
        )
        return ConversationHandler.END
    if row["status"] != "unused":
        conn.close()
        await update.message.reply_text("❌ Esse código já foi usado.")
        return ConversationHandler.END
    conn.execute(
        "UPDATE codes SET status = 'used', used_by = ? WHERE code = ?",
        (user.id, codigo),
    )
    conn.execute(
        "UPDATE users SET balance_micro = balance_micro + ? WHERE telegram_id = ?",
        (row["amount_micro"], user.id),
    )
    conn.commit()
    conn.close()
    saldo = get_balance(user.id)
    await update.message.reply_text(
        "✅ *Código resgatado!*\n\n"
        f"Valor creditado: *{fmt_usdt(row['amount_micro'])} USDT*\n"
        f"Seu saldo agora: *{fmt_usdt(saldo)} USDT*",
        parse_mode="Markdown",
    )
    return ConversationHandler.END


async def solicitar_codigo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user = update.effective_user
    await query.edit_message_text(
        "🙋 Pedido enviado ao suporte da loja. "
        "O suporte vai te enviar um código de depósito. Aguarde, por favor."
    )
    await notify_admin(
        context,
        f"🙋 *Cliente pediu um código de depósito*\n\n"
        f"Cliente: {user.first_name or ''} (@{user.username or '-'}, ID `{user.id}`)\n"
        "Gere um código com: `/gerarcodigo <valor em USDT>`\n"
        "Exemplo: `/gerarcodigo 5`",
    )


async def falar_suporte(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user = update.effective_user
    await query.edit_message_text(
        "🙋 Sua mensagem foi enviada ao suporte da loja. "
        "Escreva agora a sua dúvida aqui no chat que o suporte vai responder."
    )
    await notify_admin(
        context,
        f"🙋 *Cliente quer falar com o suporte*\n\n"
        f"Cliente: {user.first_name or ''} (@{user.username or '-'}, ID `{user.id}`)",
    )


async def cancelar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Cancelado.", reply_markup=MAIN_KEYBOARD)
    return ConversationHandler.END


# ---------------------------------------------------------------------------
# Verificador de depósitos (segundo plano)
# ---------------------------------------------------------------------------

def _numeros_no_json(obj):
    """Procura números inteiros em qualquer lugar de um JSON (dict/list)."""
    if isinstance(obj, bool):
        return
    if isinstance(obj, int):
        yield obj
    elif isinstance(obj, dict):
        for valor in obj.values():
            yield from _numeros_no_json(valor)
    elif isinstance(obj, list):
        for item in obj:
            yield from _numeros_no_json(item)


async def checar_ton(session: aiohttp.ClientSession, pendentes):
    """Procura valores exatos nas transações recentes da carteira TON."""
    try:
        async with session.get(
            TONAPI_URL.format(address=TON_WALLET), timeout=aiohttp.ClientTimeout(total=20)
        ) as resp:
            if resp.status != 200:
                logger.warning("TonAPI respondeu %s", resp.status)
                return []
            dados = await resp.json()
    except Exception as exc:  # noqa: BLE001 - rede pode falhar; tenta de novo depois
        logger.warning("Erro ao consultar TonAPI: %s", exc)
        return []
    encontrados = []
    transacoes = dados.get("transactions", []) if isinstance(dados, dict) else []
    for tx in transacoes:
        # USDT na TON é um jetton de 6 casas: o valor transferido aparece
        # nos dados decodificados da mensagem. Também aceitamos o valor em
        # nanoTON dividido por 1000, caso o pagamento venha em TON.
        for numero in _numeros_no_json(tx):
            for dep in pendentes:
                exact = dep["exact_micro"]
                if numero in (exact, exact * 1000):
                    encontrados.append(dep["id"])
    return list(set(encontrados))


async def checar_bep20(session: aiohttp.ClientSession, pendentes):
    """Procura transferências de USDT BEP-20 para a carteira da loja."""
    if not BSCSCAN_API_KEY:
        return []
    params = {
        "module": "account",
        "action": "tokentx",
        "address": BEP20_WALLET,
        "contractaddress": USDT_BEP20_CONTRACT,
        "sort": "desc",
        "apikey": BSCSCAN_API_KEY,
    }
    try:
        async with session.get(
            BSCSCAN_URL, params=params, timeout=aiohttp.ClientTimeout(total=20)
        ) as resp:
            if resp.status != 200:
                logger.warning("BscScan respondeu %s", resp.status)
                return []
            dados = await resp.json()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Erro ao consultar BscScan: %s", exc)
        return []
    encontrados = []
    for tx in dados.get("result", []) if isinstance(dados, dict) else []:
        if not isinstance(tx, dict) or tx.get("to", "").lower() != BEP20_WALLET.lower():
            continue
        try:
            # USDT BEP-20 tem 18 casas: valor / 10**12 = micro-USDT.
            valor_micro = int(tx["value"]) // (10 ** 12)
        except (KeyError, ValueError, TypeError):
            continue
        for dep in pendentes:
            if valor_micro == dep["exact_micro"]:
                encontrados.append(dep["id"])
    return list(set(encontrados))


async def verificar_depositos(context: ContextTypes.DEFAULT_TYPE):
    conn = get_db()
    pendentes = conn.execute(
        "SELECT id, user_id, exact_micro FROM deposits WHERE status = 'pending'"
    ).fetchall()
    conn.close()
    if not pendentes:
        return
    if not BSCSCAN_API_KEY:
        logger.info(
            "BSCSCAN_API_KEY não definida: a checagem automática BEP-20 está "
            "pausada. O admin pode confirmar esses depósitos manualmente."
        )
    pendentes = [dict(p) for p in pendentes]
    async with aiohttp.ClientSession() as session:
        confirmados = set(await checar_ton(session, pendentes))
        confirmados |= set(await checar_bep20(session, pendentes))
    if not confirmados:
        return
    conn = get_db()
    for dep_id in confirmados:
        row = conn.execute(
            "SELECT user_id, exact_micro, base_micro FROM deposits WHERE id = ?",
            (dep_id,),
        ).fetchone()
        if not row:
            continue
        conn.execute(
            "UPDATE deposits SET status = 'confirmed' WHERE id = ?", (dep_id,)
        )
        conn.execute(
            "UPDATE users SET balance_micro = balance_micro + ? WHERE telegram_id = ?",
            (row["base_micro"], row["user_id"]),
        )
        conn.commit()
        try:
            await context.bot.send_message(
                chat_id=row["user_id"],
                text=(
                    "✅ *Depósito confirmado!*\n\n"
                    f"Valor creditado: *{fmt_usdt(row['base_micro'])} USDT*\n"
                    "Seu saldo já está disponível na Carteira. Boas compras! 🛍️"
                ),
                parse_mode="Markdown",
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Não consegui avisar o cliente %s: %s", row["user_id"], exc)
        logger.info(
            "Depósito %s confirmado: %s USDT para o usuário %s",
            dep_id, fmt_usdt(row["base_micro"]), row["user_id"],
        )
    conn.close()


# ---------------------------------------------------------------------------
# Admin
# ---------------------------------------------------------------------------

async def admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_admin(user.id):
        await update.message.reply_text("Você não tem acesso ao painel de admin.")
        return
    teclado = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("➕ Adicionar produto", callback_data="admin_add")],
            [InlineKeyboardButton("📋 Ver produtos", callback_data="admin_products")],
            [InlineKeyboardButton("📦 Pedidos pendentes", callback_data="admin_orders")],
        ]
    )
    await update.message.reply_text(
        "🛠️ *Painel do admin*\n\n"
        "• /adicionarproduto — adicionar um produto passo a passo\n"
        "• /gerarcodigo <valor> — gerar um código de depósito de 14 caracteres\n"
        "• /saldo <id do cliente> — ver o saldo de um cliente\n"
        "• /entregar <nº do pedido> — marcar um pedido como entregue",
        parse_mode="Markdown",
        reply_markup=teclado,
    )


async def gerarcodigo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_admin(user.id):
        await update.message.reply_text("Você não tem acesso a este comando.")
        return
    if not context.args:
        await update.message.reply_text(
            "Use: /gerarcodigo <valor em USDT>\nExemplo: /gerarcodigo 5"
        )
        return
    micro = parse_usdt(context.args[0])
    if micro is None:
        await update.message.reply_text("Valor inválido. Exemplo: /gerarcodigo 5")
        return
    codigo = gerar_codigo()
    conn = get_db()
    conn.execute(
        "INSERT INTO codes (code, amount_micro, status, created_by, created_at)"
        " VALUES (?, ?, 'unused', ?, ?)",
        (codigo, micro, user.id, now_iso()),
    )
    conn.commit()
    conn.close()
    await update.message.reply_text(
        f"🔑 Código gerado: `{codigo}`\nValor: *{fmt_usdt(micro)} USDT*\n\n"
        "Envie este código ao cliente. Ele resgata em Carteira → Resgatar código.",
        parse_mode="Markdown",
    )


async def saldo_cliente(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_admin(user.id):
        await update.message.reply_text("Você não tem acesso a este comando.")
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("Use: /saldo <id do cliente no Telegram>")
        return
    alvo = int(context.args[0])
    saldo = get_balance(alvo)
    await update.message.reply_text(
        f"Saldo do cliente `{alvo}`: *{fmt_usdt(saldo)} USDT*",
        parse_mode="Markdown",
    )


async def entregar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_admin(user.id):
        await update.message.reply_text("Você não tem acesso a este comando.")
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("Use: /entregar <nº do pedido>")
        return
    pedido_id = int(context.args[0])
    conn = get_db()
    row = conn.execute(
        "SELECT o.user_id, o.status, p.name FROM orders o "
        "JOIN products p ON p.id = o.product_id WHERE o.id = ?",
        (pedido_id,),
    ).fetchone()
    if not row:
        conn.close()
        await update.message.reply_text("Pedido não encontrado.")
        return
    if row["status"] == "delivered":
        conn.close()
        await update.message.reply_text("Esse pedido já foi entregue.")
        return
    conn.execute(
        "UPDATE orders SET status = 'delivered' WHERE id = ?", (pedido_id,)
    )
    conn.commit()
    conn.close()
    await update.message.reply_text(f"✅ Pedido nº {pedido_id} marcado como entregue.")
    try:
        await context.bot.send_message(
            chat_id=row["user_id"],
            text=(
                f"✅ Seu pedido nº *{pedido_id}* ({row['name']}) foi entregue! "
                "Obrigado por comprar na Kroma'store MARKET! 🎉"
            ),
            parse_mode="Markdown",
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Não consegui avisar o cliente: %s", exc)


async def admin_products(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    conn = get_db()
    produtos = conn.execute(
        "SELECT id, name, price_micro, active FROM products ORDER BY id"
    ).fetchall()
    conn.close()
    if not produtos:
        await query.edit_message_text("Nenhum produto cadastrado. Use /adicionarproduto.")
        return
    linhas = []
    teclado = []
    for p in produtos:
        estado = "✅" if p["active"] else "⏸️"
        linhas.append(
            f"{estado} ID {p['id']} — {p['name']} — {fmt_usdt(p['price_micro'])} USDT"
        )
        teclado.append(
            [
                InlineKeyboardButton(
                    f"🗑️ Excluir ID {p['id']}", callback_data=f"delprod_{p['id']}"
                )
            ]
        )
    await query.edit_message_text(
        "📋 *Produtos*\n\n" + "\n".join(linhas) + "\n\n"
        "Para mudar o preço: /editarpreco <id> <novo preço>\n"
        "Exemplo: /editarpreco 1 7,5",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(teclado),
    )


async def excluir_produto(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not is_admin(update.effective_user.id):
        return
    prod_id = int(query.data[len("delprod_"):])
    conn = get_db()
    conn.execute("DELETE FROM products WHERE id = ?", (prod_id,))
    conn.commit()
    conn.close()
    await query.edit_message_text(f"Produto ID {prod_id} excluído.")


async def admin_orders(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    conn = get_db()
    pedidos = conn.execute(
        "SELECT o.id, o.user_id, p.name FROM orders o "
        "JOIN products p ON p.id = o.product_id "
        "WHERE o.status = 'awaiting_delivery' ORDER BY o.id"
    ).fetchall()
    conn.close()
    if not pedidos:
        await query.edit_message_text("Nenhum pedido pendente. 🎉")
        return
    linhas = [
        f"Pedido nº {p['id']} — {p['name']} — cliente ID `{p['user_id']}`"
        for p in pedidos
    ]
    teclado = [
        [InlineKeyboardButton(f"✅ Entregar nº {p['id']}", callback_data=f"entregar_{p['id']}")]
        for p in pedidos
    ]
    await query.edit_message_text(
        "📦 *Pedidos pendentes*\n\n" + "\n".join(linhas),
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(teclado),
    )


async def entregar_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not is_admin(update.effective_user.id):
        return
    pedido_id = int(query.data[len("entregar_"):])
    conn = get_db()
    row = conn.execute(
        "SELECT o.user_id, o.status, p.name FROM orders o "
        "JOIN products p ON p.id = o.product_id WHERE o.id = ?",
        (pedido_id,),
    ).fetchone()
    if not row:
        conn.close()
        await query.edit_message_text("Pedido não encontrado.")
        return
    conn.execute("UPDATE orders SET status = 'delivered' WHERE id = ?", (pedido_id,))
    conn.commit()
    conn.close()
    await query.edit_message_text(f"✅ Pedido nº {pedido_id} marcado como entregue.")
    try:
        await context.bot.send_message(
            chat_id=row["user_id"],
            text=f"✅ Seu pedido nº *{pedido_id}* ({row['name']}) foi entregue! 🎉",
            parse_mode="Markdown",
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Não consegui avisar o cliente: %s", exc)


async def editar_preco(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_admin(user.id):
        await update.message.reply_text("Você não tem acesso a este comando.")
        return
    if len(context.args) < 2 or not context.args[0].isdigit():
        await update.message.reply_text(
            "Use: /editarpreco <id do produto> <novo preço>\nExemplo: /editarpreco 1 7,5"
        )
        return
    micro = parse_usdt(context.args[1])
    if micro is None:
        await update.message.reply_text("Preço inválido. Exemplo: /editarpreco 1 7,5")
        return
    conn = get_db()
    conn.execute(
        "UPDATE products SET price_micro = ? WHERE id = ?", (micro, int(context.args[0]))
    )
    conn.commit()
    conn.close()
    await update.message.reply_text(
        f"Preço do produto ID {context.args[0]} alterado para "
        f"*{fmt_usdt(micro)} USDT*.",
        parse_mode="Markdown",
    )


# Conversa: adicionar produto (admin, passo a passo)
(ADD_NAME, ADD_DESC, ADD_PRICE, ADD_CATEGORY, ADD_EMOJI, ADD_PHOTO, ADD_DELIVERY) = range(7)


async def add_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_admin(user.id):
        await update.message.reply_text("Você não tem acesso a este comando.")
        return ConversationHandler.END
    await update.message.reply_text(
        "➕ *Adicionar produto — passo 1 de 7*\n\nQual é o *nome* do produto?",
        parse_mode="Markdown",
    )
    return ADD_NAME


async def add_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["prod_name"] = (update.message.text or "").strip()
    await update.message.reply_text(
        "Passo 2 de 7\n\nEscreva a *descrição* do produto.",
        parse_mode="Markdown",
    )
    return ADD_DESC


async def add_desc(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["prod_desc"] = (update.message.text or "").strip()
    await update.message.reply_text(
        "Passo 3 de 7\n\nQual é o *preço em USDT*? (exemplo: 5 ou 7,5)",
        parse_mode="Markdown",
    )
    return ADD_PRICE


async def add_price(update: Update, context: ContextTypes.DEFAULT_TYPE):
    micro = parse_usdt(update.message.text or "")
    if micro is None:
        await update.message.reply_text(
            "Preço inválido. Envie um número, por exemplo: 5 ou 7,5."
        )
        return ADD_PRICE
    context.user_data["prod_price"] = micro
    await update.message.reply_text(
        "Passo 4 de 7\n\nQual é a *categoria*? (exemplo: Contas, Jogos, Recargas)",
        parse_mode="Markdown",
    )
    return ADD_CATEGORY


async def add_category(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["prod_category"] = (update.message.text or "").strip()
    await update.message.reply_text(
        "Passo 5 de 7\n\nQual *emoji* representa o produto? (exemplo: 🎮)\n"
        "Se não quiser, envie qualquer letra que eu uso 🛍️.",
        parse_mode="Markdown",
    )
    return ADD_EMOJI


async def add_emoji(update: Update, context: ContextTypes.DEFAULT_TYPE):
    texto = (update.message.text or "").strip()
    context.user_data["prod_emoji"] = texto[:2] if texto else "🛍️"
    await update.message.reply_text(
        "Passo 6 de 7\n\nEnvie a *foto* do produto, ou escreva `pular` se não tiver foto.",
        parse_mode="Markdown",
    )
    return ADD_PHOTO


async def add_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.photo:
        context.user_data["prod_photo"] = update.message.photo[-1].file_id
    else:
        context.user_data["prod_photo"] = None
    await update.message.reply_text(
        "Passo 7 de 7\n\n*O que o cliente recebe quando comprar?*\n"
        "Escreva o que ele vai receber (conta, código, link, instruções...). "
        "Se a entrega for manual, escreva por exemplo: "
        "“O suporte vai enviar para você”.",
        parse_mode="Markdown",
    )
    return ADD_DELIVERY


async def add_delivery(update: Update, context: ContextTypes.DEFAULT_TYPE):
    dados = context.user_data
    conn = get_db()
    cur = conn.execute(
        "INSERT INTO products (name, description, price_micro, category, emoji,"
        " photo_file_id, delivery_text, active, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)",
        (
            dados["prod_name"],
            dados["prod_desc"],
            dados["prod_price"],
            dados["prod_category"],
            dados["prod_emoji"],
            dados.get("prod_photo"),
            (update.message.text or "").strip(),
            now_iso(),
        ),
    )
    prod_id = cur.lastrowid
    conn.commit()
    conn.close()
    await update.message.reply_text(
        "✅ *Produto adicionado!*\n\n"
        f"{dados['prod_emoji']} {dados['prod_name']} — "
        f"*{fmt_usdt(dados['prod_price'])} USDT*\n"
        f"Categoria: {dados['prod_category']} (ID {prod_id})\n\n"
        "Ele já aparece em Produtos para os clientes.",
        parse_mode="Markdown",
    )
    return ConversationHandler.END


# ---------------------------------------------------------------------------
# Suporte — resposta a texto livre (só FAQ, nunca inventa)
# ---------------------------------------------------------------------------

async def texto_livre(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    texto = (update.message.text or "").lower()
    if texto in ("perfil",):
        await perfil(update, context)
        return
    if texto in ("produtos",):
        await listar_produtos(update, context)
        return
    if texto in ("carteira",):
        await carteira(update, context)
        return
    if texto in ("ajuda",):
        await ajuda(update, context)
        return
    if texto in ("meus pedidos",):
        await meus_pedidos(update, context)
        return
    if texto in ("meus depósitos",):
        await meus_depositos(update, context)
        return
    if "deposit" in texto or "depósito" in texto or "deposito" in texto:
        await update.message.reply_text(FAQ["como_depositar"], parse_mode="Markdown")
        return
    if "código" in texto or "codigo" in texto:
        await update.message.reply_text(FAQ["codigo"], parse_mode="Markdown")
        return
    if "pagamento" in texto or "pagar" in texto or "faucetpay" in texto or "ton" in texto:
        await update.message.reply_text(FAQ["pagamentos"], parse_mode="Markdown")
        return
    if "saldo" in texto or "carteira" in texto:
        await update.message.reply_text(FAQ["saldo"], parse_mode="Markdown")
        return
    # Não está no FAQ: não inventa — passa ao suporte.
    await update.message.reply_text(
        "Obrigado pela mensagem! 🙋\n"
        "Vou passar a sua dúvida ao suporte da loja, que vai responder você. "
        "Enquanto isso, toque em *Ajuda* para ver as dúvidas mais comuns.",
        parse_mode="Markdown",
    )
    await notify_admin(
        context,
        f"💬 *Mensagem de cliente sem resposta automática*\n\n"
        f"Cliente: {user.first_name or ''} (@{user.username or '-'}, ID `{user.id}`)\n"
        f"Mensagem: {update.message.text}",
    )


# ---------------------------------------------------------------------------
# Callbacks genéricos
# ---------------------------------------------------------------------------

async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data
    if data.startswith("faq_"):
        chave = data[len("faq_"):]
        await query.answer()
        await query.edit_message_text(FAQ[chave], parse_mode="Markdown")
    elif data == "falar_suporte":
        await falar_suporte(update, context)
    elif data == "solicitar_codigo":
        await solicitar_codigo(update, context)
    elif data == "depositar":
        await escolher_valor_deposito(update, context)
    elif data.startswith("dep_") and data != "dep_outro":
        await criar_deposito(update, context)
    elif data == "ir_carteira":
        await carteira(update, context)
    elif data == "resgatar_codigo":
        # A conversa de resgate é iniciada pelo ConversationHandler; este
        # callback apenas pede o código — o handler de entrada é o botão.
        await pedir_codigo(update, context)
    elif data.startswith("cat_"):
        await mostrar_categoria(update, context)
    elif data.startswith("prod_"):
        await mostrar_produto(update, context)
    elif data.startswith("buy_"):
        await comprar(update, context)
    elif data.startswith("confirm_"):
        await confirmar_compra(update, context)
    elif data == "voltar_produtos":
        await query.answer()
        conn = get_db()
        categorias = conn.execute(
            "SELECT DISTINCT category FROM products WHERE active = 1 ORDER BY category"
        ).fetchall()
        conn.close()
        if not categorias:
            await query.edit_message_text("Ainda não há produtos na loja.")
        else:
            teclado = [
                [InlineKeyboardButton(f"📂 {c['category']}", callback_data=f"cat_{c['category']}")]
                for c in categorias
            ]
            await query.edit_message_text(
                "🛍️ *Produtos*\n\nEscolha uma categoria:",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup(teclado),
            )
    elif data == "admin_add":
        await query.answer()
        await query.message.reply_text(
            "Use /adicionarproduto para adicionar um produto passo a passo."
        )
    elif data == "admin_products":
        await admin_products(update, context)
    elif data == "admin_orders":
        await admin_orders(update, context)
    elif data.startswith("delprod_"):
        await excluir_produto(update, context)
    elif data.startswith("entregar_"):
        await entregar_callback(update, context)
    else:
        await query.answer("Opção desconhecida.")


# ---------------------------------------------------------------------------
# main()
# ---------------------------------------------------------------------------

def main():
    if not BOT_TOKEN:
        print(
            "❌ Falta o BOT_TOKEN.\n"
            "Crie um ficheiro .env com BOT_TOKEN=... (veja .env.example) "
            "ou defina a variável de ambiente BOT_TOKEN e tente novamente."
        )
        raise SystemExit(1)
    if not ADMIN_ID:
        print(
            "⚠️ Atenção: ADMIN_TELEGRAM_ID não definido. "
            "Os comandos de admin (/admin, /gerarcodigo, /entregar) não vão funcionar "
            "até você definir o seu ID numérico do Telegram."
        )
    init_db()
    # A API do Telegram deve ser contactada diretamente. Variáveis de proxy
    # do ambiente (por exemplo, as de uma sandbox, incluindo entradas IPv6
    # em NO_PROXY que o httpx não consegue interpretar) fazem o httpx falhar
    # ao construir o cliente; no Render estas variáveis não existem, por isso
    # isto não muda nada lá.
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
                "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"):
        os.environ.pop(var, None)
    app = Application.builder().token(BOT_TOKEN).build()

    # Conversa: adicionar produto (admin)
    conv_add = ConversationHandler(
        entry_points=[
            CommandHandler("adicionarproduto", add_start),
            CallbackQueryHandler(add_start, pattern="^admin_add$"),
        ],
        states={
            ADD_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_name)],
            ADD_DESC: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_desc)],
            ADD_PRICE: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_price)],
            ADD_CATEGORY: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_category)],
            ADD_EMOJI: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_emoji)],
            ADD_PHOTO: [
                MessageHandler(filters.PHOTO, add_photo),
                MessageHandler(filters.TEXT & ~filters.COMMAND, add_photo),
            ],
            ADD_DELIVERY: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_delivery)],
        },
        fallbacks=[CommandHandler("cancelar", cancelar)],
        per_message=False,
    )

    # Conversa: valor personalizado de depósito
    conv_dep = ConversationHandler(
        entry_points=[CallbackQueryHandler(pedir_outro_valor, pattern="^dep_outro$")],
        states={DEP_VALOR: [MessageHandler(filters.TEXT & ~filters.COMMAND, receber_outro_valor)]},
        fallbacks=[CommandHandler("cancelar", cancelar)],
        per_message=False,
    )

    # Conversa: resgatar código de depósito
    conv_codigo = ConversationHandler(
        entry_points=[CallbackQueryHandler(pedir_codigo, pattern="^resgatar_codigo$")],
        states={RESGATAR_CODIGO: [MessageHandler(filters.TEXT & ~filters.COMMAND, receber_codigo)]},
        fallbacks=[CommandHandler("cancelar", cancelar)],
        per_message=False,
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("admin", admin))
    app.add_handler(CommandHandler("gerarcodigo", gerarcodigo))
    app.add_handler(CommandHandler("saldo", saldo_cliente))
    app.add_handler(CommandHandler("entregar", entregar))
    app.add_handler(CommandHandler("editarpreco", editar_preco))
    app.add_handler(CommandHandler("cancelar", cancelar))
    app.add_handler(conv_add)
    app.add_handler(conv_dep)
    app.add_handler(conv_codigo)
    # Botões do teclado principal (texto)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, texto_livre))
    # Botões inline — o resgate de código e o depósito personalizado são
    # tratados pelas conversas acima; os restantes passam por aqui.
    app.add_handler(CallbackQueryHandler(on_callback))

    # Verificador de depósitos a cada 60 segundos (não bloqueia o bot).
    if app.job_queue:
        app.job_queue.run_repeating(verificar_depositos, interval=60, first=10)

    print(f"✅ {STORE_NAME} a arrancar... (polling)")
    app.run_polling()


if __name__ == "__main__":
    main()
