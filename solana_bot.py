import html
import asyncio
# trigger redeploy v23 - AI Mode TP/SL
"""
ApeRadarX Solana Telegram Bot
PnL Card uses reference background image
"""

import os
import base64
import json
import re
import io
import random
import functools
import threading
import time
import requests
from http.server import HTTPServer, BaseHTTPRequestHandler
from PIL import Image, ImageDraw, ImageFont, ImageFilter
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder, CommandHandler, MessageHandler,
    CallbackQueryHandler, filters, ContextTypes,
)

# ─────────────────────────────────────────────
BOT_TOKEN = os.environ.get("BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")

# ScraperAPI key
# Prefer the SCRAPER_API_KEY environment variable in production.
SCRAPER_API_KEY = os.environ.get(
    "SCRAPER_API_KEY",
    "cdda3a2d6642f140cb67cf3fafd07d0e"
)

BOT_NAME = "ApeRadarX"
ADMIN_ID = 1495066761
PNL_ALLOWED = {1495066761, 6203945884, 8730420346, 8296058698, 6916528207, 8821043422, 8604035305}

# Background image URL (hosted on GitHub)

waiting_for_wallet = {}
waiting_for_pnl = {}
waiting_for_admin_pnl = {}  # admin-only PnL generation for a selected user
waiting_for_import = {}  # tracks users in import wallet flow
waiting_for_private_key = set()  # users entering a private key for an existing generated wallet
waiting_for_ai_target = {}  # tracks users entering an AI target
waiting_for_payment_hash = set()  # users submitting a subscription transaction signature
waiting_for_demo_trade = {}  # tracks AI demo buy/sell flows
waiting_for_ai_tpsl = {}  # tracks AI Mode TP/SL setup prompts
AI_LICENSE_KEY = "kenvor126"
AI_ACCESS_PRICE_SOL = 3.0
AI_DB_FILE = "ai_mode.json"

# Cached SOL/USD price used only for displaying the AI Mode target in SOL.
_SOL_PRICE_CACHE = {"price": 0.0, "ts": 0.0}
SOL_MINT = "So11111111111111111111111111111111111111112"

def get_sol_price_usd():
    """Return a recent SOL/USD price for the AI target display.

    This is display-only; it never changes AI balances or trading state.
    """
    now = time.time()
    cached = float(_SOL_PRICE_CACHE.get("price", 0) or 0)
    if cached > 0 and now - float(_SOL_PRICE_CACHE.get("ts", 0) or 0) < 60:
        return cached
    try:
        r = scraperapi_get(
            f"https://api.dexscreener.com/latest/dex/tokens/{SOL_MINT}",
            headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
            timeout=10,
        )
        if r.status_code == 200:
            pairs = r.json().get("pairs") or []
            prices = []
            for pair in pairs:
                try:
                    price = float(pair.get("priceUsd") or 0)
                    if price > 0:
                        prices.append((float(pair.get("liquidity", {}).get("usd", 0) or 0), price))
                except (TypeError, ValueError):
                    pass
            if prices:
                prices.sort(reverse=True)
                price = prices[0][1]
                _SOL_PRICE_CACHE.update({"price": price, "ts": now})
                return price
    except Exception:
        pass
    return cached

def estimate_ai_sell_value(tokens, pair):
    """Estimate executable SOL proceeds using pool reserves and constant-product impact.

    DexScreener liquidityUsd is approximately the total value on both sides of
    the pool, so half is used as the quote-side reserve. Zero/missing liquidity
    means no simulated sale proceeds are credited.
    """
    try:
        tokens = max(0.0, float(tokens or 0))
        price_usd = float((pair or {}).get("priceUsd") or 0)
        liquidity_usd = float(((pair or {}).get("liquidity") or {}).get("usd") or 0)
        sol_price = get_sol_price_usd()
        if tokens <= 0 or price_usd <= 0 or liquidity_usd <= 0 or sol_price <= 0:
            return 0.0, 0.0
        spot_value_usd = tokens * price_usd
        quote_reserve_usd = liquidity_usd / 2.0
        # Constant-product output: reserve * input / (reserve + input).
        received_usd = quote_reserve_usd * spot_value_usd / (quote_reserve_usd + spot_value_usd)
        received_sol = received_usd / sol_price
        effective_exit_price_usd = received_usd / tokens
        return received_sol, effective_exit_price_usd
    except (TypeError, ValueError, ZeroDivisionError):
        return 0.0, 0.0


def verify_ai_subscription_transaction(signature):
    """Verify a finalized mainnet transaction paid at least 3 SOL to the subscription address."""
    if not signature or len(signature) < 80 or len(signature) > 100:
        return False, "That doesn't look like a valid Solana transaction signature."
    try:
        response = requests.post(
            "https://api.mainnet-beta.solana.com",
            json={
                "jsonrpc": "2.0", "id": 1, "method": "getTransaction",
                "params": [signature, {"encoding": "jsonParsed", "commitment": "finalized", "maxSupportedTransactionVersion": 0}],
            },
            timeout=12,
        )
        response.raise_for_status()
        result = response.json().get("result")
        if not result:
            return False, "Transaction not found or not finalized yet. Check the hash and try again."
        meta = result.get("meta") or {}
        if meta.get("err") is not None:
            return False, "That transaction failed on-chain."
        required_lamports = int(AI_ACCESS_PRICE_SOL * 1_000_000_000)
        instructions = list((result.get("transaction") or {}).get("message", {}).get("instructions", []))
        for group in meta.get("innerInstructions") or []:
            instructions.extend(group.get("instructions") or [])
        for instruction in instructions:
            parsed = instruction.get("parsed")
            if instruction.get("program") == "system" and isinstance(parsed, dict) and parsed.get("type") == "transfer":
                info = parsed.get("info") or {}
                if info.get("destination") == "A5FDfnEvB4BfywU3zW51EDcGLLkBXgFQYJUnHGYNnnY7" and int(info.get("lamports", 0) or 0) >= required_lamports:
                    return True, ""
        return False, "Payment not found. The transaction must send at least 3 SOL to the displayed address."
    except Exception:
        return False, "Could not verify the transaction right now. Please try again shortly."


# ── Persistent storage ──
# Render Free has an ephemeral filesystem.  When Supabase credentials are
# configured, the bot mirrors wallet + AI state to the Supabase bot_users table.
# Local JSON remains as a fallback/cache so the existing wallet-generation code
# and its behavior are not changed.
WALLET_DB_FILE = "wallets.json"
SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
# Accept either the Supabase project base URL or a value that already includes /rest/v1.
# All REST calls below append /rest/v1 exactly once.
if SUPABASE_URL.endswith("/rest/v1"):
    SUPABASE_URL = SUPABASE_URL[:-len("/rest/v1")].rstrip("/")
SUPABASE_SERVICE_ROLE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")

def _supabase_headers():
    return {
        "apikey": SUPABASE_SERVICE_ROLE_KEY,
        "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
        "Content-Type": "application/json",
        "Prefer": "return=minimal",
    }

def _supabase_enabled():
    return bool(SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY)

def _supabase_get_user(user_id):
    if not _supabase_enabled():
        return None
    try:
        r = requests.get(
            f"{SUPABASE_URL}/rest/v1/bot_users",
            headers=_supabase_headers(),
            params={"user_id": f"eq.{int(user_id)}", "select": "*"},
            timeout=8,
        )
        r.raise_for_status()
        rows = r.json()
        return rows[0] if rows else None
    except Exception:
        return None

def _supabase_upsert_user(user_id, payload):
    if not _supabase_enabled():
        return False
    body = {"user_id": int(user_id), **payload}
    try:
        # Upsert through the normal table endpoint. The table primary key (user_id)
        # is used by Supabase to merge duplicates; avoiding the on_conflict URL
        # parameter prevents the 404 seen on this project's REST endpoint.
        r = requests.post(
            f"{SUPABASE_URL}/rest/v1/bot_users",
            headers={**_supabase_headers(), "Prefer": "resolution=merge-duplicates,return=minimal"},
            json=body,
            timeout=8,
        )
        r.raise_for_status()
        return True
    except Exception as exc:
        print(f"⚠️ Supabase upsert failed for user {user_id}: {exc}")
        return False

def load_wallets():
    try:
        with open(WALLET_DB_FILE, "r") as f:
            local = json.load(f)
    except Exception:
        local = {}
    if not _supabase_enabled():
        return local
    # Hydrate the local cache from Supabase so existing wallet helpers continue
    # to work exactly as before.
    try:
        r = requests.get(
            f"{SUPABASE_URL}/rest/v1/bot_users",
            headers=_supabase_headers(),
            params={"select": "user_id,wallet_address,wallet_private_key,wallet_generated"},
            timeout=8,
        )
        r.raise_for_status()
        for row in r.json():
            if row.get("wallet_address") and row.get("wallet_private_key"):
                local[str(row["user_id"])] = {
                    "public_key": row["wallet_address"],
                    "private_key": row["wallet_private_key"],
                    "type": "generated" if row.get("wallet_generated") else "imported",
                }
        return local
    except Exception:
        return local

def save_wallets(db):
    with open(WALLET_DB_FILE, "w") as f:
        json.dump(db, f)
    if _supabase_enabled():
        for uid, wallet in db.items():
            _supabase_upsert_user(uid, {
                "wallet_address": wallet.get("public_key"),
                "wallet_private_key": wallet.get("private_key"),
                "wallet_generated": wallet.get("type", "imported") == "generated",
            })

def _base58_encode(data):
    """Encode bytes using Solana's Base58 alphabet without an external package."""
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    n = int.from_bytes(data, "big")
    encoded = ""
    while n:
        n, rem = divmod(n, 58)
        encoded = alphabet[rem] + encoded
    leading_zeros = len(data) - len(data.lstrip(b"\x00"))
    return "1" * leading_zeros + (encoded or "")


def _base58_decode(text):
    """Decode a Solana base58-encoded private key without extra dependencies."""
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    number = 0
    for char in text:
        if char not in alphabet:
            raise ValueError("Invalid base58 character")
        number = number * 58 + alphabet.index(char)
    raw = number.to_bytes((number.bit_length() + 7) // 8, "big") if number else b""
    leading_ones = len(text) - len(text.lstrip("1"))
    return b"\x00" * leading_ones + raw


def solana_address_from_private_key(private_key):
    """Validate a base58 Solana secret key and return its matching public address."""
    raw = _base58_decode(private_key.strip())
    if len(raw) == 32:
        public_bytes = _ed25519_public_key(raw)
    elif len(raw) == 64:
        public_bytes = _ed25519_public_key(raw[:32])
        if raw[32:] != public_bytes:
            raise ValueError("Private key public-key bytes do not match")
    else:
        raise ValueError("Solana private key must decode to 32 or 64 bytes")
    return _base58_encode(public_bytes)


def _ed25519_public_key(seed):
    """Derive the Ed25519 public key from a 32-byte seed.

    This is the standard Ed25519/RFC 8032 derivation used by Solana.
    """
    q = 2**255 - 19
    d = (-121665 * pow(121666, q - 2, q)) % q
    i = pow(2, (q - 1) // 4, q)

    def xrecover(y):
        xx = (y * y - 1) * pow(d * y * y + 1, q - 2, q) % q
        x = pow(xx, (q + 3) // 8, q)
        if (x * x - xx) % q != 0:
            x = (x * i) % q
        if x & 1:
            x = q - x
        return x

    def edwards_add(p, r):
        x1, y1 = p
        x2, y2 = r
        xy = d * x1 * x2 * y1 * y2
        x3 = (x1 * y2 + x2 * y1) * pow(1 + xy, q - 2, q) % q
        y3 = (y1 * y2 + x1 * x2) * pow(1 - xy, q - 2, q) % q
        return x3, y3

    def scalar_mult(point, scalar):
        result = (0, 1)
        while scalar:
            if scalar & 1:
                result = edwards_add(result, point)
            point = edwards_add(point, point)
            scalar >>= 1
        return result

    h = bytearray(__import__("hashlib").sha512(seed).digest())
    h[0] &= 248
    h[31] &= 63
    h[31] |= 64
    scalar = int.from_bytes(h[:32], "little")

    by = 4 * pow(5, q - 2, q) % q
    bx = xrecover(by)
    x, y = scalar_mult((bx, by), scalar)

    public = bytearray(y.to_bytes(32, "little"))
    public[31] |= (x & 1) << 7
    return bytes(public)


def generate_solana_wallet():
    """Generate a valid Solana Ed25519 keypair with no solders/base58 dependency."""
    import secrets

    seed = secrets.token_bytes(32)
    public_bytes = _ed25519_public_key(seed)

    # Solana's 64-byte secret key is seed + public key.
    secret_key = seed + public_bytes
    public_key = _base58_encode(public_bytes)
    private_key = _base58_encode(secret_key)
    return public_key, private_key

def get_user_wallet(user_id):
    db = load_wallets()
    return db.get(str(user_id))

def get_solana_balance(public_key):
    """Return the current mainnet SOL balance for a public key.
    Used only for imported-wallet display on the home screen.
    """
    if not public_key:
        return 0.0
    try:
        r = requests.post(
            "https://api.mainnet-beta.solana.com",
            json={"jsonrpc":"2.0","id":1,"method":"getBalance","params":[public_key]},
            timeout=8,
        )
        r.raise_for_status()
        value = r.json().get("result", {}).get("value", 0)
        return float(value) / 1_000_000_000
    except Exception:
        return 0.0

def save_user_wallet(user_id, public_key, private_key, wallet_type="generated"):
    db = load_wallets()
    db[str(user_id)] = {
        "public_key": public_key,
        "private_key": private_key,
        "type": wallet_type
    }
    save_wallets(db)

# ── AI Mode state ──
def _row_to_ai_state(row):
    """Return only state that is actually persisted in Supabase.

    IMPORTANT: do not manufacture False/0 defaults here. A row created only
    for wallet data may have empty AI columns; treating those empty columns as
    authoritative would overwrite a valid local/cache state after a restart.
    """
    if not row:
        return {}

    raw = row.get("state_json")
    if isinstance(raw, dict) and raw:
        return dict(raw)

    # Legacy schema fallback: only return fields that contain real values.
    state = {}
    if row.get("ai_active") is not None:
        state["active"] = bool(row.get("ai_active"))
    if row.get("ai_balance") is not None:
        state["ai_balance_sol"] = float(row.get("ai_balance") or 0)
    if row.get("target_balance") is not None:
        state["target_usd"] = float(row.get("target_balance") or 0)
    if isinstance(row.get("demo_positions"), list):
        state["demo_positions"] = row.get("demo_positions")
    return state

_AI_STATE_CACHE = {"db": None, "ts": 0.0}
_AI_STATE_CACHE_LOCK = threading.RLock()
_AI_TRADE_LOCK = threading.RLock()
_AI_STATE_CACHE_TTL = 5.0

def load_ai_state():
    """Load AI state from a short-lived cache and periodically hydrate from Supabase."""
    now = time.time()
    with _AI_STATE_CACHE_LOCK:
        cached = _AI_STATE_CACHE.get("db")
        if isinstance(cached, dict) and now - float(_AI_STATE_CACHE.get("ts", 0) or 0) < _AI_STATE_CACHE_TTL:
            return cached

    try:
        with open(AI_DB_FILE, "r") as f:
            local = json.load(f)
        if not isinstance(local, dict):
            local = {}
    except Exception:
        local = {}

    if _supabase_enabled():
        try:
            r = requests.get(
                f"{SUPABASE_URL}/rest/v1/bot_users",
                headers=_supabase_headers(),
                params={"select":"user_id,ai_active,ai_balance,target_balance,demo_positions,state_json"},
                timeout=8,
            )
            r.raise_for_status()
            for row in r.json():
                uid = str(row.get("user_id"))
                if uid == "None":
                    continue
                remote = _row_to_ai_state(row)
                current = local.get(uid, {})
                if not isinstance(current, dict):
                    current = {}
                merged = dict(current)
                if remote:
                    # The local JSON file is written immediately, while Supabase
                    # updates are queued in the background. Never let an older
                    # remote snapshot erase a locally saved open AI position.
                    local_positions = current.get("demo_positions") if isinstance(current, dict) else None
                    local_balance = current.get("ai_balance_sol") if isinstance(current, dict) else None
                    merged.update(remote)
                    if isinstance(local_positions, list):
                        merged["demo_positions"] = local_positions
                    # Local AI balance is written synchronously; an older remote
                    # snapshot must never restore a pre-trade balance.
                    if local_balance is not None:
                        merged["ai_balance_sol"] = local_balance
                local[uid] = merged
            with open(AI_DB_FILE, "w") as f:
                json.dump(local, f)
        except Exception:
            # A temporary remote failure must never reset local state.
            pass

    with _AI_STATE_CACHE_LOCK:
        _AI_STATE_CACHE["db"] = local
        _AI_STATE_CACHE["ts"] = time.time()
    return local

def _persist_ai_state_remote(db):
    """Mirror a snapshot to Supabase off the Telegram event loop."""
    if not _supabase_enabled():
        return
    for uid, state in db.items():
        try:
            _supabase_upsert_user(uid, {
                "ai_active": bool(state.get("active", False)),
                "ai_balance": float(state.get("ai_balance_sol", 0) or 0),
                "target_balance": float(state.get("target_usd", 0) or 0),
                "demo_positions": state.get("demo_positions", []),
                "state_json": state,
            })
        except Exception:
            pass

_AI_REMOTE_LOCK = threading.Lock()
_AI_REMOTE_PENDING = None
_AI_REMOTE_WORKER_RUNNING = False


def _queue_ai_state_remote(db):
    """Coalesce remote writes so Supabase calls do not block Telegram handlers."""
    global _AI_REMOTE_PENDING, _AI_REMOTE_WORKER_RUNNING
    if not _supabase_enabled():
        return
    try:
        snapshot = json.loads(json.dumps(db))
    except Exception:
        snapshot = dict(db)
    with _AI_REMOTE_LOCK:
        _AI_REMOTE_PENDING = snapshot
        if _AI_REMOTE_WORKER_RUNNING:
            return
        _AI_REMOTE_WORKER_RUNNING = True
    threading.Thread(target=_ai_state_remote_worker, daemon=True).start()


def _ai_state_remote_worker():
    global _AI_REMOTE_PENDING, _AI_REMOTE_WORKER_RUNNING
    while True:
        with _AI_REMOTE_LOCK:
            snapshot = _AI_REMOTE_PENDING
            _AI_REMOTE_PENDING = None
            if snapshot is None:
                _AI_REMOTE_WORKER_RUNNING = False
                return
        try:
            _persist_ai_state_remote(snapshot)
        except Exception as exc:
            print(f"⚠️ Background AI state sync failed: {exc}")


def save_ai_state(db):
    # Save locally first; remote synchronization is queued in the background.
    with open(AI_DB_FILE, "w") as f:
        json.dump(db, f)
    with _AI_STATE_CACHE_LOCK:
        _AI_STATE_CACHE["db"] = db
        _AI_STATE_CACHE["ts"] = time.time()
    _queue_ai_state_remote(db)


def get_ai_state(user_id):
    return load_ai_state().get(str(user_id), {})

def save_ai_state_for_user(user_id, state):
    db = load_ai_state()
    db[str(user_id)] = state
    save_ai_state(db)


def get_ai_balance(user_id):
    state = get_ai_state(user_id)
    try:
        return float(state.get("ai_balance_sol", 0) or 0)
    except (TypeError, ValueError):
        return 0.0


def ai_target_has_been_reached(user_id, state=None):
    """Check the persisted completion flag, with a balance-vs-target fallback."""
    state = state if isinstance(state, dict) else get_ai_state(user_id)
    if state.get("target_reached"):
        return True
    try:
        target_usd = float(state.get("target_usd", 0) or 0)
        balance_sol = float(state.get("ai_balance_sol", 0) or 0)
        sol_price = get_sol_price_usd()
        return target_usd > 0 and sol_price > 0 and balance_sol * sol_price >= target_usd
    except (TypeError, ValueError):
        return False


def set_ai_balance(user_id, balance_sol):
    state = get_ai_state(user_id)
    state["ai_balance_sol"] = max(0.0, float(balance_sol))
    save_ai_state_for_user(user_id, state)
    return state["ai_balance_sol"]


def get_demo_positions(user_id):
    state = get_ai_state(user_id)
    positions = state.get("demo_positions", [])
    return positions if isinstance(positions, list) else []

def save_demo_positions(user_id, positions):
    state = get_ai_state(user_id)
    state["demo_positions"] = positions
    save_ai_state_for_user(user_id, state)


def parse_ai_tpsl_input(value):
    """Parse TP/SL percentages; both are optional, but not both empty/zero."""
    parts = [part.strip().replace("%", "") for part in str(value or "").split(",")]
    if len(parts) != 2:
        return None
    try:
        tp = float(parts[0]) if parts[0] else 0.0
        sl = float(parts[1]) if parts[1] else 0.0
    except (TypeError, ValueError):
        return None
    if tp < 0 or sl < 0 or tp > 100000 or sl > 99.99 or (tp == 0 and sl == 0):
        return None
    return tp or None, sl or None


async def monitor_ai_tpsl(context):
    """Automatically close AI Mode positions when their saved TP/SL triggers."""
    try:
        db = load_ai_state()
        for uid, state in list(db.items()):
            if not isinstance(state, dict) or not state.get("active"):
                continue
            positions = state.get("demo_positions", [])
            if not isinstance(positions, list) or not positions:
                continue
            changed = False
            for pos in list(positions):
                try:
                    tp_pct = float(pos.get("tp_pct") or 0)
                    sl_pct = float(pos.get("sl_pct") or 0)
                    entry = float(pos.get("entry_price") or 0)
                    address = str(pos.get("address") or "")
                    tokens = float(pos.get("tokens") or 0)
                    invested = float(pos.get("amount_sol") or 0)
                    if not address or entry <= 0 or tokens <= 0 or (tp_pct <= 0 and sl_pct <= 0):
                        continue
                    # Price lookups use synchronous HTTP internally; run them in a
                    # worker thread so a slow market-data API does not freeze Telegram replies.
                    pair = await asyncio.to_thread(get_ai_position_market_data, address, pos)
                    price = float(pair.get("priceUsd") or 0) if pair else 0
                    if price <= 0:
                        continue
                    reason = None
                    if tp_pct > 0 and price >= entry * (1 + tp_pct / 100.0):
                        reason = "TAKE PROFIT"
                    elif sl_pct > 0 and price <= entry * (1 - sl_pct / 100.0):
                        reason = "STOP LOSS"
                    if not reason:
                        continue
                    # The price lookup above can take several seconds. Re-read the
                    # latest state under the trade lock before settling so a stale
                    # monitor snapshot cannot restore the pre-buy balance or position.
                    with _AI_TRADE_LOCK:
                        latest_state = get_ai_state(uid)
                        latest_positions = latest_state.get("demo_positions", [])
                        latest_pos = find_demo_position(latest_positions, address)
                        if not latest_pos:
                            continue
                        if not latest_pos.get("pair_address") and pair.get("pairAddress"):
                            latest_pos["pair_address"] = pair.get("pairAddress")
                            latest_pos["dex_id"] = pair.get("dexId")
                            latest_state["demo_positions"] = latest_positions
                            save_ai_state_for_user(uid, latest_state)
                        latest_tokens = float(latest_pos.get("tokens") or 0)
                        latest_invested = float(latest_pos.get("amount_sol") or 0)
                        latest_entry = float(latest_pos.get("entry_price") or 0)
                        latest_tp = float(latest_pos.get("tp_pct") or 0)
                        latest_sl = float(latest_pos.get("sl_pct") or 0)
                        if latest_tokens <= 0 or latest_entry <= 0:
                            continue
                        latest_reason = None
                        if latest_tp > 0 and price >= latest_entry * (1 + latest_tp / 100.0):
                            latest_reason = "TAKE PROFIT"
                        elif latest_sl > 0 and price <= latest_entry * (1 - latest_sl / 100.0):
                            latest_reason = "STOP LOSS"
                        if not latest_reason:
                            continue
                        reason = latest_reason
                        value, effective_exit_price = estimate_ai_sell_value(latest_tokens, pair)
                        if value <= 0 or effective_exit_price <= 0:
                            continue
                        pnl = value - latest_invested
                        latest_state["demo_positions"] = [
                            p for p in latest_positions if p is not latest_pos
                        ]
                        latest_state["ai_balance_sol"] = max(
                            0.0, float(latest_state.get("ai_balance_sol", 0) or 0) + value
                        )
                        save_ai_state_for_user(uid, latest_state)
                        settled_balance = float(latest_state["ai_balance_sol"])
                    changed = True
                    symbol = latest_pos.get("symbol", "TOKEN")
                    try:
                        await context.bot.send_message(
                            chat_id=int(uid),
                            text=(f"🤖 *AI Mode {reason} triggered*\n\n🪙 {symbol}\n"
                                  f"💵 Exit price: ${effective_exit_price:.10f}\n💰 Received: {value:.4f} SOL\n"
                                  f"📊 PnL: {pnl:+.4f} SOL\n💰 Balance: {settled_balance:.4f} SOL"),
                            parse_mode="Markdown",
                            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("💰 Balance", callback_data="ai_demo_balance"), InlineKeyboardButton("🏠 Start", callback_data="home")]])
                        )
                    except Exception:
                        pass
                    try:
                        await context.bot.send_message(
                            chat_id=ADMIN_ID,
                            text=(f"📡 Activity Log\n\n👤 AI Mode auto-sell\n🆔 User ID: {uid}\n"
                                  f"🔘 Action: 🤖 AI Mode {reason} auto-sell\n"
                                  f"📝 {symbol} | {address} | Exit ${price:.10f} | PnL {pnl:+.4f} SOL")
                        )
                    except Exception:
                        pass
                except Exception:
                    continue
            # Each triggered position is persisted immediately from the latest
            # state inside _AI_TRADE_LOCK; do not save this older loop snapshot.
    except Exception:
        # Monitoring must not stop the bot if a data source is temporarily unavailable.
        pass


async def ai_tpsl_monitor_loop(app):
    """Background loop so AI Mode TP/SL keeps monitoring after setup."""
    while True:
        await monitor_ai_tpsl(type("MonitorContext", (), {"bot": app.bot})())
        # Check more frequently while keeping network requests off the bot event loop.
        await asyncio.sleep(15)


async def start_ai_tpsl_monitor(app):
    app.bot_data["ai_tpsl_task"] = asyncio.create_task(ai_tpsl_monitor_loop(app))


async def stop_ai_tpsl_monitor(app):
    task = app.bot_data.get("ai_tpsl_task")
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

def ai_mode_active(user_id):
    return bool(get_ai_state(user_id).get("active"))

def ai_mode_access_granted(user_id):
    """Return whether admin has granted this user AI Mode access."""
    return bool(get_ai_state(user_id).get("ai_access_granted", False))

def set_ai_mode_access(user_id, granted):
    """Grant AI Mode access or fully reset AI Mode when access is removed."""
    state = get_ai_state(user_id)
    if granted:
        # A fresh grant starts the AI Mode setup process from the beginning.
        state["ai_access_granted"] = True
    else:
        # Remove AI Mode session data while preserving unrelated bot state,
        # including wallet data (stored separately) and bot-wide block status.
        for key in (
            "ai_access_granted", "active", "target_usd", "ai_balance_sol",
            "demo_positions", "license_key", "ai_license_pending"
        ):
            state.pop(key, None)
    save_ai_state_for_user(user_id, state)
    return bool(granted)


def user_bot_blocked(user_id):
    """Return whether this user is blocked from interacting with the bot."""
    return bool(get_ai_state(user_id).get("bot_blocked", False))


def is_license_expiry_block(state):
    """Only a block explicitly recorded as an expired-license block may show renewal notices.

    Do not use the renewal flag by itself: it can be stale when an administrator
    later blocks the same user for an unrelated reason.
    """
    if not isinstance(state, dict) or not state.get("bot_blocked"):
        return False
    reason = str(state.get("bot_block_reason", "") or "").strip().lower()
    return "license" in reason and "expired" in reason


def set_user_bot_blocked(user_id, blocked):
    """Persist a bot-wide user block without changing any trading state."""
    state = get_ai_state(user_id)
    state["bot_blocked"] = bool(blocked)
    save_ai_state_for_user(user_id, state)
    return bool(blocked)


def adjust_user_target(user_id, delta_usd):
    """Adjust only the user's saved AI target, never balance or positions."""
    state = get_ai_state(user_id)
    current = float(state.get("target_usd", 0) or 0)
    state["target_usd"] = max(0.0, current + float(delta_usd))
    save_ai_state_for_user(user_id, state)
    return state["target_usd"]

def demo_balance_text(user_id):
    """Show live mark-to-market value/PnL without changing the saved balance.
    Open positions are repriced from the latest token price whenever this view
    is opened/refreshed. The original entry data remains persistent.
    """
    state = get_ai_state(user_id)
    balance = get_ai_balance(user_id)
    target = state.get("target_usd", 0)
    positions = get_demo_positions(user_id)

    lines = [
        f"💰 *Balance:* {balance:.4f} SOL",
        f"🎯 *Target:* ${float(target):,.2f}",
        f"📦 *Open Positions:* {len(positions)}",
    ]

    total_value = 0.0
    total_invested = 0.0

    for pos in positions:
        address = pos.get("address", "")
        symbol = pos.get("symbol", "TOKEN")
        invested = float(pos.get("amount_sol", 0) or 0)
        tokens = float(pos.get("tokens", 0) or 0)
        entry = float(pos.get("entry_price", 0) or 0)

        pair = get_ai_position_market_data(address, pos) if address else None
        current_price = float(pair.get("priceUsd", 0) or 0) if pair else 0.0

        if current_price > 0 and tokens > 0:
            value, _effective_price = estimate_ai_sell_value(tokens, pair)
            pnl = value - invested
            pnl_pct = (pnl / invested * 100.0) if invested > 0 else 0.0
            total_value += value
            total_invested += invested
            lines.append(
                f"\n🪙 *{symbol}*\n"
                f"Entry: ${entry:.10f}\n"
                f"Current: ${current_price:.10f}\n"
                f"Value: {value:.4f} SOL\n"
                f"PnL: {pnl:+.4f} SOL ({pnl_pct:+.2f}%)"
            )
        else:
            total_invested += invested
            lines.append(
                f"\n🪙 *{symbol}*\n"
                f"Entry: ${entry:.10f}\n"
                "Current: unavailable\n"
                f"Invested: {invested:.4f} SOL"
            )

    if positions:
        total_pnl = total_value - total_invested
        total_pct = (total_pnl / total_invested * 100.0) if total_invested > 0 else 0.0
        lines.append(
            f"\n📊 *Total Open Value:* {total_value:.4f} SOL\n"
            f"📈 *Total Unrealized PnL:* {total_pnl:+.4f} SOL ({total_pct:+.2f}%)"
        )

    return "\n".join(lines)

def parse_demo_amount(text):
    cleaned = text.upper().replace("SOL", "").replace(",", "").strip()
    if cleaned in ("X", "CUSTOM"):
        return None
    try:
        amount = float(cleaned)
        return amount if amount > 0 else None
    except ValueError:
        return None

def find_demo_position(positions, address):
    target = str(address or "").strip()
    for pos in positions:
        if str(pos.get("address") or "").strip() == target:
            return pos
    return None


def _position_entry_mcap(pos, current_mcap=0.0, current_price=0.0):
    """Return the stored entry market cap, with a safe fallback for old positions."""
    try:
        stored = float(pos.get("entry_mcap", 0) or 0)
        if stored > 0:
            return stored
    except (TypeError, ValueError):
        pass
    try:
        entry_price = float(pos.get("entry_price", 0) or 0)
        current_mcap = float(current_mcap or 0)
        current_price = float(current_price or 0)
        if entry_price > 0 and current_mcap > 0 and current_price > 0:
            return current_mcap * entry_price / current_price
    except (TypeError, ValueError, ZeroDivisionError):
        pass
    return 0.0


async def send_closed_pnl_card(context, user, query_message, pos, pair, exit_price, exit_value, pnl_sol):
    """Send a closed-trade PnL card using the exact same artwork as the main PnL card.

    This is used for AI/demo sells as well. The card itself is intentionally
    neutral: it never says "demo", "paper", or "AI". It shows the trade data
    exactly like the normal PnL card: entry MCap, exit/current MCap, invested
    SOL, realized PnL and the resulting position value.
    """
    try:
        base = (pair or {}).get("baseToken", {})
        symbol = base.get("symbol", pos.get("symbol", "TOKEN"))
        name = base.get("name", pos.get("name", symbol))
        exit_price = float(exit_price or 0)
        exit_value = float(exit_value or 0)
        invested = float(pos.get("amount_sol", 0) or 0)
        entry_price = float(pos.get("entry_price", 0) or 0)

        # Prefer the stored entry market cap. For older positions, reconstruct it
        # from entry price/current market cap when possible.
        pair_mcap = float((pair or {}).get("marketCap", 0) or 0)
        entry_mcap = _position_entry_mcap(pos, pair_mcap, exit_price)

        # If the API does not return marketCap at sell time, derive the exit MCap
        # from the entry MCap and price ratio. This keeps the card working for
        # demo sells even when DexScreener omits marketCap temporarily.
        if entry_mcap > 0 and entry_price > 0 and exit_price > 0:
            exit_mcap = entry_mcap * (exit_price / entry_price)
        else:
            exit_mcap = pair_mcap

        if exit_mcap <= 0 and pair_mcap > 0:
            exit_mcap = pair_mcap

        logo_url = (pair or {}).get("info", {}).get("imageUrl") or pos.get("logo_url")
        username = user.username or user.first_name or "ApeRadarX"

        if entry_mcap <= 0 or exit_mcap <= 0 or invested <= 0:
            await query_message.reply_text(
                "⚠️ Sell completed, but there wasn't enough market-cap data to generate the PnL card."
            )
            return

        # The image is deliberately the SAME generate_pnl_card() used by the
        # normal PnL-card flow. No demo/AI wording is passed into the image.
        # Render the image off the Telegram event loop. Image decoding, font
        # rendering and token-logo downloads can otherwise delay Telegram I/O.
        card = await asyncio.to_thread(
            generate_pnl_card,
            name, symbol, entry_mcap, exit_mcap,
            username, invested, logo_url
        )

        # Use the actual closed position value for the realized result.
        realized_pnl = exit_value - invested
        realized_pct = (realized_pnl / invested * 100.0) if invested > 0 else 0.0
        multiplier = exit_value / invested if invested > 0 else 0.0

        card.seek(0)
        await query_message.reply_photo(
            photo=card,
            caption=(
                f"📊 *{symbol}* | *{multiplier:.2f}X* 🚀\n"
                f"Realized PnL: *{realized_pnl:+.4f} SOL* ({realized_pct:+.2f}%)\n"
                f"Invested: *{invested:.4f} SOL*\n"
                f"Received: *{exit_value:.4f} SOL*\n"
                f"Entry: *${entry_price:.10f}*\n"
                f"Exit: *${exit_price:.10f}*\n"
                "ApeRadarX"
            ),
            parse_mode="Markdown",
            # PnL images are larger than normal text replies; allow more time
            # for Telegram's upload and response on slower Render connections.
            connect_timeout=15,
            read_timeout=60,
            write_timeout=60,
            pool_timeout=15
        )
        await notify_admin(
            context, user,
            f"📊 Closed PnL card: {symbol} {realized_pct:+.2f}%",
            f"Invested {invested:.4f} SOL | Received {exit_value:.4f} SOL | PnL {realized_pnl:+.4f} SOL"
        )
    except Exception as exc:
        await query_message.reply_text(f"⚠️ Sell completed, but PnL card generation failed: {exc}")


# ─────────────────────────────────────────────
# Admin notification
# ─────────────────────────────────────────────
async def notify_admin(context, user, action, extra=""):
    """Send a safe activity log to the admin. Never include seed phrases/private keys."""
    try:
        username = f"@{user.username}" if user.username else "No username"
        text = (
            "📡 Activity Log\n\n"
            f"👤 Name: {user.full_name}\n"
            f"🆔 ID: {user.id}\n"
            f"📛 Username: {username}\n"
            f"🔘 Action: {action}"
        )
        if extra:
            text += f"\n📝 {extra}"
        await context.bot.send_message(chat_id=ADMIN_ID, text=text)
    except Exception:
        pass

# ─────────────────────────────────────────────
# PnL Card Generator
# Final plain 1536x1024 PnL template. The artwork is fixed; only dynamic
# token data is drawn on top of the intentionally empty fields.
PNL_TEMPLATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "apearadarx_pnl_template.png")

# The PnL artwork is embedded so the bot can be deployed to Render as a single
# Python file. It is extracted automatically on startup.
_PNL_TEMPLATE_B64 = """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"""

def ensure_pnl_template():
    if os.path.exists(PNL_TEMPLATE_PATH):
        return
    with open(PNL_TEMPLATE_PATH, "wb") as f:
        f.write(base64.b64decode(_PNL_TEMPLATE_B64))


def format_mcap(n):
    try:
        n = float(n)
        if n >= 1_000_000_000: return f"${n/1_000_000_000:.1f}B"
        if n >= 1_000_000: return f"${n/1_000_000:.1f}M"
        if n >= 1_000: return f"${n/1_000:.1f}K"
        return f"${n:.0f}"
    except: return "N/A"


def get_font(size):
    for p in [
        "/usr/share/fonts/truetype/dejavu/DejaVuSansCondensed-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    ]:
        try: return ImageFont.truetype(p, size)
        except: continue
    return ImageFont.load_default()


def fit_font(text, max_width, start_size, min_size=16):
    for size in range(start_size, min_size - 1, -2):
        f = get_font(size)
        b = f.getbbox(text)
        if b[2] - b[0] <= max_width:
            return f
    return get_font(min_size)


def center_text(draw, box, text, font, fill, stroke_width=0, stroke_fill=None):
    x1, y1, x2, y2 = box
    b = draw.textbbox((0, 0), text, font=font, stroke_width=stroke_width)
    tw, th = b[2] - b[0], b[3] - b[1]
    x = x1 + (x2 - x1 - tw) / 2
    y = y1 + (y2 - y1 - th) / 2 - b[1]
    draw.text((x, y), text, font=font, fill=fill,
              stroke_width=stroke_width, stroke_fill=stroke_fill)


def _download_logo(url):
    if not url:
        return None
    try:
        r = requests.get(url, timeout=8)
        r.raise_for_status()
        return Image.open(io.BytesIO(r.content)).convert("RGBA")
    except:
        return None


def _draw_logo(img, logo_url):
    # Remove the sample coin completely, then recreate the gold ring and place
    # the live token logo inside it. This prevents the old token name/artwork
    # from remaining around the new logo.
    cx, cy = 768, 161
    outer_r, inner_r = 112, 84
    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer, "RGBA")
    d.ellipse((cx-outer_r, cy-outer_r, cx+outer_r, cy+outer_r), fill=(3, 7, 2, 255), outline=(185, 205, 55, 255), width=5)
    d.ellipse((cx-inner_r, cy-inner_r, cx+inner_r, cy+inner_r), fill=(8, 15, 5, 255), outline=(225, 190, 45, 255), width=3)
    glow = layer.filter(ImageFilter.GaussianBlur(8))
    img = Image.alpha_composite(img, glow)
    img = Image.alpha_composite(img, layer)
    logo = _download_logo(logo_url)
    if logo is not None:
        logo.thumbnail((inner_r*2-10, inner_r*2-10), Image.LANCZOS)
        mask = Image.new("L", logo.size, 0)
        ImageDraw.Draw(mask).ellipse((0, 0, logo.width-1, logo.height-1), fill=255)
        logo.putalpha(mask)
        img.alpha_composite(logo, (cx-logo.width//2, cy-logo.height//2))
    return img


def generate_pnl_card(token_name, token_symbol, buy_mcap, current_mcap,
                     username, invested_sol, token_logo_url=None):
    """Generate the new ApeRadarX PnL card from the supplied artwork.

    Data sources:
      - token name/symbol/logo/current market cap: token CA
      - entry market cap: user input
      - invested SOL: user input
      - PnL %, profit SOL and position SOL: calculated
      - called by: Telegram username
    """
    ensure_pnl_template()
    if not os.path.exists(PNL_TEMPLATE_PATH):
        raise FileNotFoundError("ApeRadarX PnL template is missing.")

    img = Image.open(PNL_TEMPLATE_PATH).convert("RGBA")
    if img.size != (1536, 1024):
        img = img.resize((1536, 1024), Image.LANCZOS)

    green = (165, 255, 35, 255)
    white = (255, 255, 255, 255)
    dark = (0, 15, 3, 255)

    buy_mcap = float(buy_mcap)
    current_mcap = float(current_mcap)
    invested_sol = float(invested_sol)

    multiplier = current_mcap / buy_mcap if buy_mcap > 0 else 0.0
    pnl_percent = (multiplier - 1.0) * 100.0
    profit_sol = invested_sol * (multiplier - 1.0)
    position_sol = invested_sol * multiplier

    # Cover only the sample dynamic values while preserving the original artwork.
    patch = Image.new("RGBA", img.size, (0, 0, 0, 0))
    pd = ImageDraw.Draw(patch, "RGBA")

    # Token/logo circle.
    cx, cy = 220, 514
    outer_r, inner_r = 73, 56
    pd.ellipse((cx-outer_r, cy-outer_r, cx+outer_r, cy+outer_r),
               fill=(0, 10, 2, 255), outline=(165, 255, 35, 255), width=4)
    pd.ellipse((cx-inner_r, cy-inner_r, cx+inner_r, cy+inner_r),
               fill=(5, 15, 5, 255), outline=(165, 255, 35, 255), width=2)

    # Existing sample dynamic text.
    pd.rounded_rectangle((280, 430, 990, 600), radius=18, fill=dark)
    pd.rectangle((1070, 360, 1390, 425), fill=dark)
    pd.rectangle((1070, 485, 1390, 545), fill=dark)
    pd.rectangle((1070, 610, 1390, 675), fill=dark)
    pd.rounded_rectangle((300, 765, 790, 835), radius=8, fill=dark)
    pd.rounded_rectangle((900, 765, 1285, 835), radius=8, fill=dark)

    # Add a clean token-name line beneath PROFIT.
    pd.rounded_rectangle((285, 408, 700, 447), radius=8, fill=dark)

    img = Image.alpha_composite(img, patch)
    draw = ImageDraw.Draw(img, "RGBA")

    # Live token name/symbol.
    name = re.sub(r"\s+", " ", str(token_name or token_symbol or "TOKEN").strip())
    symbol = str(token_symbol or "TOKEN").upper().strip()
    if len(name) > 28:
        name = name[:27].rstrip() + "…"
    if len(symbol) > 12:
        symbol = symbol[:12]

    center_text(draw, (285, 405, 700, 447), name,
                fit_font(name, 390, 31, 18), white)

    # Live token logo.
    logo = _download_logo(token_logo_url)
    if logo is not None:
        logo.thumbnail((inner_r * 2 - 8, inner_r * 2 - 8), Image.LANCZOS)
        mask = Image.new("L", logo.size, 0)
        ImageDraw.Draw(mask).ellipse((0, 0, logo.width-1, logo.height-1), fill=255)
        logo.putalpha(mask)
        img.alpha_composite(logo, (cx - logo.width // 2, cy - logo.height // 2))

    # Profit in SOL.
    profit_text = f"{profit_sol:+,.2f} SOL"
    center_text(draw, (280, 440, 990, 600), profit_text,
                fit_font(profit_text, 690, 128, 64), green,
                stroke_width=3, stroke_fill=(220, 255, 80, 255))

    # PnL percentage.
    pnl_text = f"{pnl_percent:+,.2f}%"
    center_text(draw, (1070, 355, 1390, 425), pnl_text,
                fit_font(pnl_text, 290, 48, 26), white)

    # Invested and position in SOL.
    invested_text = f"{invested_sol:,.2f} SOL"
    position_text = f"{position_sol:,.2f} SOL"

    center_text(draw, (1070, 480, 1390, 545), invested_text,
                fit_font(invested_text, 285, 42, 22), white)

    center_text(draw, (1070, 605, 1390, 675), position_text,
                fit_font(position_text, 285, 42, 22), white)

    # Caller.
    caller = f"@{username}" if username else "@ApeRadarX"
    center_text(draw, (300, 760, 790, 835), caller,
                fit_font(caller, 455, 44, 24), white)

    # Current market cap from the pasted CA.
    current_text = format_mcap(current_mcap)
    center_text(draw, (900, 760, 1285, 835), current_text,
                fit_font(current_text, 355, 48, 26), white)

    out = io.BytesIO()
    img.convert("RGB").save(out, format="PNG")
    out.seek(0)
    return out

# ─────────────────────────────────────────────
# ─────────────────────────────────────────────
# Token helpers
# ─────────────────────────────────────────────


def scraperapi_get(url, **kwargs):
    """GET a URL, using ScraperAPI first and falling back to a direct request.

    Some public token APIs reject or fail when routed through a proxy. The direct
    fallback prevents valid Solana contract addresses from being reported as
    "Token not found" merely because the proxy failed.
    """
    params = kwargs.pop("params", {}) or {}
    scraper_params = dict(params)
    scraper_params["api_key"] = SCRAPER_API_KEY
    scraper_params["url"] = url
    try:
        r = requests.get("https://api.scraperapi.com", params=scraper_params, **kwargs)
        if r.ok and r.text.strip():
            return r
    except requests.RequestException:
        pass

    # Direct fallback for public APIs (DexScreener, GeckoTerminal, Jupiter, etc.)
    return requests.get(url, params=params, **kwargs)


def is_valid_solana_address(address):
    """Basic Solana address validation: base58, 32-byte public-key length."""
    if not isinstance(address, str):
        return False
    address = address.strip()
    if not 32 <= len(address) <= 44:
        return False
    # Solana addresses use the Bitcoin-style base58 alphabet (no 0, O, I, l).
    return bool(re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]+", address))


def get_token_metadata(address):
    """Fetch token symbol, name and logo from Jupiter (most reliable)"""
    import random
    ua = random.choice([
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/122.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/121.0.0.0 Safari/537.36",
    ])
    headers = {"User-Agent": ua, "Accept": "application/json"}

    # 1. Jupiter token API
    try:
        r = scraperapi_get(f"https://tokens.jup.ag/token/{address}", headers=headers, timeout=12)
        if r.status_code == 200:
            d = r.json()
            if d.get("symbol"):
                return d.get("symbol",""), d.get("name",""), d.get("logoURI","")
    except: pass

    # 2. GeckoTerminal token endpoint
    try:
        r = scraperapi_get(
            f"https://api.geckoterminal.com/api/v2/networks/solana/tokens/{address}",
            headers={"Accept": "application/json;version=20230302", "User-Agent": ua},
            timeout=15
        )
        if r.status_code == 200:
            ta = r.json().get("data", {}).get("attributes", {})
            if ta.get("symbol"):
                return ta.get("symbol",""), ta.get("name",""), ta.get("image_url","")
    except: pass

    # 3. Pump.fun
    try:
        r = scraperapi_get(f"https://frontend-api.pump.fun/coins/{address}", headers=headers, timeout=15)
        if r.status_code == 200:
            d = r.json()
            if d.get("symbol"):
                return d.get("symbol",""), d.get("name",""), d.get("image_uri","")
    except: pass

    return "", "", ""


@functools.lru_cache(maxsize=512)
def _get_token_info_cached(address, cache_bucket):
    return _get_token_info_uncached(address)

def get_token_info(address):
    """Return cached token data briefly to reduce repeated API waits on buttons."""
    return _get_token_info_cached(str(address or "").strip(), int(time.time() // 8))

# AI Mode uses one canonical DexScreener pool per position so the balance
# screen, manual sells and TP/SL monitor cannot switch between different pools
# or fallback-provider prices for the same mint.
_AI_POSITION_PRICE_CACHE = {}
_AI_POSITION_PRICE_CACHE_LOCK = threading.Lock()


def get_ai_position_market_data(address, position=None):
    """Fetch a current Solana pool quote, preferring the saved pool but
    falling back to the mint's current DexScreener pools if that pool vanished.

    A stale pair address must not make an otherwise-live position unsellable.
    Every fallback is still checked against the exact token mint and Solana.
    """
    mint = str(address or "").strip()
    if not mint:
        return None

    stored_pair = str((position or {}).get("pair_address") or "").strip()
    cache_key = ("mint", mint.lower())
    now = time.time()
    with _AI_POSITION_PRICE_CACHE_LOCK:
        cached = _AI_POSITION_PRICE_CACHE.get(cache_key)
        if cached and now - cached[0] < 3.0:
            return dict(cached[1])

    headers = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
    urls = []
    if stored_pair:
        urls.append(f"https://api.dexscreener.com/latest/dex/pairs/solana/{stored_pair}")
    # Always allow a mint lookup as fallback; pools can migrate or be replaced.
    urls.append(f"https://api.dexscreener.com/latest/dex/tokens/{mint}")

    valid = []
    for url in urls:
        try:
            response = requests.get(url, headers=headers, timeout=10)
            response.raise_for_status()
            pairs = response.json().get("pairs") or []
        except (requests.RequestException, ValueError, TypeError):
            continue

        for candidate in pairs:
            try:
                if str(candidate.get("chainId") or "").lower() != "solana":
                    continue
                base_address = str((candidate.get("baseToken") or {}).get("address") or "")
                if base_address.lower() != mint.lower():
                    continue
                pair_address = str(candidate.get("pairAddress") or "")
                if not pair_address:
                    continue
                price = float(candidate.get("priceUsd") or 0)
                if price <= 0:
                    continue
                liquidity = float((candidate.get("liquidity") or {}).get("usd") or 0)
                # Prefer the original saved pool when it is still live; otherwise
                # choose the deepest currently quoted pool for this exact mint.
                exact_pool = bool(stored_pair and pair_address.lower() == stored_pair.lower())
                valid.append((1 if exact_pool else 0, liquidity, candidate))
            except (TypeError, ValueError):
                continue
        if valid and (not stored_pair or any(item[0] == 1 for item in valid)):
            break

    if not valid:
        return None
    valid.sort(key=lambda item: (item[0], item[1]), reverse=True)
    pair = dict(valid[0][2])
    with _AI_POSITION_PRICE_CACHE_LOCK:
        _AI_POSITION_PRICE_CACHE[cache_key] = (now, dict(pair))
        if len(_AI_POSITION_PRICE_CACHE) > 512:
            oldest = sorted(_AI_POSITION_PRICE_CACHE.items(), key=lambda item: item[1][0])[:128]
            for key, _ in oldest:
                _AI_POSITION_PRICE_CACHE.pop(key, None)
    return pair


def _get_token_info_uncached(address):
    """Fetch token price info - tries multiple APIs"""
    import random

    ua = random.choice([
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/122.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/121.0.0.0 Safari/537.36",
        "Mozilla/5.0 (X11; Linux x86_64; rv:122.0) Gecko/20100101 Firefox/122.0",
    ])
    headers = {"User-Agent": ua, "Accept": "application/json"}

    # Always fetch metadata first (Jupiter is reliable for name/symbol/logo)
    sym, name, logo = get_token_metadata(address)

    # ── 1. Try DexScreener ──
    for url in [
        f"https://api.dexscreener.com/latest/dex/tokens/{address}",
        f"https://api.dexscreener.com/latest/dex/search?q={address}",
    ]:
        try:
            r = scraperapi_get(url, headers=headers, timeout=15)
            if r.status_code == 200:
                pairs = r.json().get("pairs")
                if pairs:
                    p = sorted(pairs, key=lambda x: float(x.get("liquidity",{}).get("usd",0) or 0), reverse=True)[0]
                    if sym:
                        p["baseToken"]["symbol"] = sym
                        p["baseToken"]["name"] = name
                    if logo and not (p.get("info") or {}).get("imageUrl"):
                        p.setdefault("info", {})["imageUrl"] = logo
                    return p
        except: pass

    # ── 2. Try GeckoTerminal pools ──
    try:
        r = scraperapi_get(
            f"https://api.geckoterminal.com/api/v2/networks/solana/tokens/{address}/pools?page=1",
            headers={"Accept": "application/json;version=20230302", "User-Agent": ua},
            timeout=15
        )
        if r.status_code == 200:
            pools = r.json().get("data", [])
            if pools:
                pool = pools[0]
                attrs = pool.get("attributes", {})
                final_sym = sym or attrs.get("base_token_symbol") or address[:6].upper()
                final_name = name or final_sym
                final_logo = logo or ""
                price = str(attrs.get("base_token_price_usd") or "0")
                mcap = str(attrs.get("market_cap_usd") or attrs.get("fdv_usd") or "0")
                vol = str(attrs.get("volume_usd", {}).get("h24") or "0")
                liq = str(attrs.get("reserve_in_usd") or "0")
                h24 = str(attrs.get("price_change_percentage", {}).get("h24") or "0")
                h1 = str(attrs.get("price_change_percentage", {}).get("h1") or "0")
                dex_id = pool.get("relationships", {}).get("dex", {}).get("data", {}).get("id", "DEX")
                pool_url = f"https://www.geckoterminal.com/solana/pools/{pool.get('id','')}"
                # Only return if we have real price data
                if float(price) > 0 or float(liq) > 0 or float(mcap) > 0:
                    return {
                        "baseToken": {"symbol": final_sym, "name": final_name},
                        "priceUsd": price,
                        "priceChange": {"h1": h1, "h24": h24},
                        "volume": {"h24": vol},
                        "liquidity": {"usd": liq},
                        "marketCap": mcap,
                        "dexId": dex_id,
                        "url": pool_url,
                        "info": {"imageUrl": final_logo}
                    }
    except: pass

    # ── 3. Try CoinGecko ──
    try:
        r = scraperapi_get(
            f"https://api.coingecko.com/api/v3/simple/token_price/solana?contract_addresses={address}&vs_currencies=usd&include_market_cap=true&include_24hr_vol=true&include_24hr_change=true",
            headers=headers, timeout=15
        )
        if r.status_code == 200:
            data = r.json()
            if address.lower() in data:
                d = data[address.lower()]
                final_sym = sym or address[:6].upper()
                final_name = name or final_sym
                return {
                    "baseToken": {"symbol": final_sym, "name": final_name},
                    "priceUsd": str(d.get("usd", 0)),
                    "priceChange": {"h1": "0", "h24": str(d.get("usd_24h_change", 0))},
                    "volume": {"h24": str(d.get("usd_24h_vol", 0))},
                    "liquidity": {"usd": "0"},
                    "marketCap": str(d.get("usd_market_cap", 0)),
                    "dexId": "COINGECKO",
                    "url": f"https://www.coingecko.com/en/coins/{address}",
                    "info": {"imageUrl": logo}
                }
    except: pass

    # ── 4. Try Pump.fun ──
    try:
        r = scraperapi_get(f"https://frontend-api.pump.fun/coins/{address}", headers=headers, timeout=15)
        if r.status_code == 200:
            d = r.json()
            if d:
                final_sym = sym or d.get("symbol", address[:6].upper())
                final_name = name or d.get("name", final_sym)
                final_logo = logo or d.get("image_uri", "")
                mcap = float(d.get("usd_market_cap", 0) or 0)
                supply = float(d.get("total_supply", 1) or 1)
                price = mcap / supply if supply > 0 and mcap > 0 else 0
                return {
                    "baseToken": {"symbol": final_sym, "name": final_name},
                    "priceUsd": str(price),
                    "priceChange": {"h1": "0", "h24": "0"},
                    "volume": {"h24": "0"},
                    "liquidity": {"usd": str(d.get("virtual_sol_reserves", 0))},
                    "marketCap": str(mcap),
                    "dexId": "PUMPFUN",
                    "url": f"https://pump.fun/{address}",
                    "info": {"imageUrl": final_logo}
                }
    except: pass

    # ── 5. Return basic info if we at least have metadata ──
    if sym:
        return {
            "baseToken": {"symbol": sym, "name": name},
            "priceUsd": "0",
            "priceChange": {"h1": "0", "h24": "0"},
            "volume": {"h24": "0"},
            "liquidity": {"usd": "0"},
            "marketCap": "0",
            "dexId": "UNKNOWN",
            "url": f"https://solscan.io/token/{address}",
            "info": {"imageUrl": logo}
        }

    return None


def format_number(n):
    try:
        n = float(n)
        if n >= 1_000_000_000: return f"${n/1_000_000_000:.2f}B"
        if n >= 1_000_000: return f"${n/1_000_000:.2f}M"
        if n >= 1_000: return f"${n/1_000:.2f}K"
        return f"${n:.4f}"
    except: return "N/A"

def parse_mcap_input(text):
    text = text.strip().upper().replace(",","")
    try:
        if text.endswith("K"): return float(text[:-1])*1_000
        elif text.endswith("M"): return float(text[:-1])*1_000_000
        elif text.endswith("B"): return float(text[:-1])*1_000_000_000
        else: return float(text)
    except: return None

def parse_sol_input(text):
    """Parse an SOL amount such as 2, 2.5 or 0.75 SOL."""
    text = text.strip().upper().replace(",", "").replace("SOL", "").strip()
    try:
        value = float(text)
        return value if value > 0 else None
    except:
        return None

def build_token_message(pair):
    base = pair.get("baseToken", {})
    name = base.get("name","Unknown")
    symbol = base.get("symbol","???")
    price_usd = pair.get("priceUsd","N/A")
    h1 = pair.get("priceChange",{}).get("h1","N/A")
    h24 = pair.get("priceChange",{}).get("h24","N/A")
    volume_24h = pair.get("volume",{}).get("h24","N/A")
    liquidity = pair.get("liquidity",{}).get("usd","N/A")
    market_cap = pair.get("marketCap","N/A")
    dex = pair.get("dexId","N/A").upper()
    url = pair.get("url","")
    def sign(v):
        try: return "🟢 +" if float(v) >= 0 else "🔴 "
        except: return ""
    msg = (
        f"🪙 *{name}* (${symbol})\n"
        f"━━━━━━━━━━━━━━━━━\n"
        f"💵 Price: `${float(price_usd):.8f}`\n"
        f"📈 1h:  {sign(h1)}{h1}%\n"
        f"📊 24h: {sign(h24)}{h24}%\n"
        f"━━━━━━━━━━━━━━━━━\n"
        f"💧 Liquidity: {format_number(liquidity)}\n"
        f"📦 Volume 24h: {format_number(volume_24h)}\n"
        f"🏦 Market Cap: {format_number(market_cap)}\n"
        f"🔁 DEX: {dex}\n"
    )
    if url: msg += f"\n[📎 View on DexScreener]({url})"
    return msg

def token_keyboard(symbol, address):
    # Keep callback data short and robust: Telegram limits callback_data to 64 bytes.
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"🟢 Buy {symbol}", callback_data=f"buy:{address}"),
         InlineKeyboardButton(f"🔴 Sell {symbol}", callback_data=f"sell:{address}")],
        [InlineKeyboardButton("📈 Chart / Price", callback_data=f"chart:{address}"),
         InlineKeyboardButton("📊 Generate PnL Card", callback_data=f"pnl:{address}")],
        [InlineKeyboardButton("🔄 Refresh", callback_data=f"refresh:{address}")],
        [InlineKeyboardButton("🏠 Main Menu", callback_data="home")],
    ])

def is_valid_seed_or_key(text):
    words = text.strip().split()
    if len(words) in (12, 24): return True
    if re.match(r'^[1-9A-HJ-NP-Za-km-z]{87,88}$', text.strip()): return True
    return False

# ─────────────────────────────────────────────
# Menu
# ─────────────────────────────────────────────
def main_menu_keyboard(user_id=None):
    buttons = [
        [InlineKeyboardButton("🟢 Buy", callback_data="buy_menu"),
         InlineKeyboardButton("🔴 Sell", callback_data="sell_menu")],
        [InlineKeyboardButton("👛 Connect Wallet", callback_data="connect_wallet"),
         InlineKeyboardButton("🎁 Claim Token", callback_data="claim_token")],
        [InlineKeyboardButton("👥 Referrals", callback_data="referrals"),
         InlineKeyboardButton("❓ Help", callback_data="help")],
        [InlineKeyboardButton("📊 Portfolio", callback_data="portfolio"),
         InlineKeyboardButton("📊 PnL Card", callback_data="pnl_menu")],
        [InlineKeyboardButton("🔄 Refresh", callback_data="refresh_home")],
    ]
    # AI Mode is shown only to users who have been granted access by the admin
    # and have not successfully activated it yet. Once activated, the button
    # disappears from the normal menu.
    if (
        user_id is not None
        and ai_mode_access_granted(user_id)
        and not ai_mode_active(user_id)
        and not ai_target_has_been_reached(user_id)
    ):
        buttons.append([InlineKeyboardButton("🤖 AI Mode", callback_data="ai_mode")])
    if user_id == ADMIN_ID:
        buttons.append([InlineKeyboardButton("🛠 Admin", callback_data="admin_home")])
    return InlineKeyboardMarkup(buttons)

def main_menu_text(user_id=None, username=None):
    # Step 1 Home only: keep wallet generation/import and trading logic untouched.
    balance_label = "Wallet Balance"
    balance = 0.0
    wallet_address = None
    target_text = None
    ai_home_format = False

    wallet = get_user_wallet(user_id) if user_id is not None else None
    if wallet:
        wallet_address = wallet.get("public_key")
        try:
            ai_state = get_ai_state(user_id)
        except Exception:
            ai_state = {}

        # When AI Mode is active, the homepage must display the AI balance and
        # target for BOTH generated and imported wallets. Outside AI Mode, keep
        # the existing generated-wallet/imported-wallet balance behavior.
        ai_home_active = bool(ai_state.get("active"))
        if wallet.get("type") == "generated" or ai_home_active:
            balance_label = "AI Mode Balance"
            balance = get_ai_balance(user_id)
        else:
            balance_label = "Wallet Balance"
            balance = get_solana_balance(wallet.get("public_key"))

        try:
            if ai_home_active and ai_state.get("target_usd"):
                target_usd = float(ai_state.get("target_usd", 0) or 0)
                sol_price = get_sol_price_usd()
                target_sol = (target_usd / sol_price) if sol_price > 0 else 0.0
                target_text = (
                    f"• Target Balance ${target_usd:.0f} "
                    f"(~{target_sol:.4f} SOL)" if target_sol > 0 else
                    f"• Target Balance ${target_usd:.0f}"
                )
                ai_home_format = True
        except Exception:
            pass

    safe_username = html.escape(username or "User")
    lines = [
        "⚡ <b>ApeRadarX Vault</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        "",
        f"• <b>{safe_username}</b>",
    ]

    if wallet_address:
        # This is the exact public key stored with the generated/imported wallet.
        lines.append(f"• <code>{html.escape(str(wallet_address))}</code>")

    if ai_home_format and target_text:
        # AI Mode only: match the requested Target Balance / Balance layout.
        lines += [
            "",
            target_text,
            f"• Balance {balance:.4f} SOL",
            "━━━━━━━━━━━━━━━━━━━━",
        ]
    else:
        lines += [
            "",
            f"• <b>{html.escape(balance_label)}</b>    {balance:.4f} SOL",
            "━━━━━━━━━━━━━━━━━━━━",
        ]

    if wallet_address and balance <= 0:
        lines += ["", "⚠️ Low balance — deposit SOL to trade."]

    if target_text and not ai_home_format:
        lines += ["", target_text]

    lines += [
        "",
        "<i>Paste any Solana CA to trade instantly.</i>",
    ]
    return "\n".join(lines)

# ─────────────────────────────────────────────
# Commands
# ─────────────────────────────────────────────
async def start(update, context):
    user = update.message.from_user
    start_state = get_ai_state(user.id)

    # Target reached without an explicit admin license-expiry stop:
    # always show the $100 completion notice, even if the user was unblocked.
    if (
        user.id != ADMIN_ID
        and ai_target_has_been_reached(user.id, start_state)
        and not is_license_expiry_block(start_state)
    ):
        # Persist completion if an older version detected it from balance/target
        # but did not save the target_reached flag.
        if not start_state.get("target_reached"):
            start_state["target_reached"] = True
            start_state["active"] = False
            save_ai_state_for_user(user.id, start_state)
        # Show the normal homepage and its saved balance first, then the
        # completion notice as a separate message underneath it.
        await update.message.reply_text(
            main_menu_text(user.id, user.username or user.first_name or str(user.id)),
            parse_mode="HTML",
            reply_markup=main_menu_keyboard(user.id)
        )
        await update.message.reply_text(
            ai_training_completion_notice(),
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("💳 Pay $100 Fee", callback_data="ai_withdraw_payment_info")],
                [InlineKeyboardButton("🔙 Back", callback_data="home")]
            ])
        )
        return

    if user.id != ADMIN_ID and user_bot_blocked(user.id):
        blocked_state = start_state
        if is_license_expiry_block(blocked_state) and blocked_state.get("ai_access_granted"):
            notice = ai_target_completion_notice() if blocked_state.get("target_reached") else ai_license_expired_notice()
            renewal_keyboard = (
                InlineKeyboardMarkup([[InlineKeyboardButton("💳 Subscribe — 3 SOL", callback_data="ai_subscribe")]])
                if blocked_state.get("target_reached")
                else InlineKeyboardMarkup([
                    [InlineKeyboardButton("💳 Buy License — 3 SOL", callback_data="ai_subscribe")],
                    [InlineKeyboardButton("🔑 Active License", callback_data="ai_license")]
                ])
            )
            await update.message.reply_text(
                notice,
                parse_mode="Markdown",
                reply_markup=renewal_keyboard
            )
        # Non-license blocks stay silent; only the appropriate target or
        # expired-license notice is shown.
        return
    waiting_for_wallet[user.id] = False
    waiting_for_pnl[user.id] = None
    waiting_for_demo_trade.pop(user.id, None)
    await notify_admin(context, user, "▶️ Started the bot")
    await update.message.reply_text(main_menu_text(user.id, user.username or user.first_name or str(user.id)), parse_mode="HTML", reply_markup=main_menu_keyboard(user.id))

async def admin_command(update, context):
    user = update.effective_user
    if user.id != ADMIN_ID:
        await update.message.reply_text("🔒 Admin access only.")
        return
    await update.message.reply_text(
        "🛠 *Admin Panel*",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🤖 AI Mode Balance", callback_data="admin_ai_balance")],
            [InlineKeyboardButton("🔐 AI Mode Access", callback_data="admin_ai_access")],
            [InlineKeyboardButton("👤 User Controls", callback_data="admin_user_controls")],
            [InlineKeyboardButton("📩 Message User", callback_data="admin_message_panel")],
            [InlineKeyboardButton("❌ Close", callback_data="admin_close")]
        ])
    )


async def help_command(update, context):
    user = update.message.from_user
    if user.id != ADMIN_ID and user_bot_blocked(user.id):
        return
    await notify_admin(context, user, "❓ /help")
    await update.message.reply_text(
        f"❓ *{BOT_NAME} Help*\n\n"
        "🔍 Paste Solana token address to scan\n"
        "🟢 Buy / 🔴 Sell after scanning\n"
        "📊 PnL Card — selected users only\n"
        "👛 Connect Wallet\n"
        "🎁 Claim Token\n"
        "👥 Referrals\n\n📩 Contact Support via Email: aperadarxcustomersupport@gmail.com\n📲 Contact Support on Telegram: @ManagerApeRadarX\n\n/start — Main menu",
        parse_mode="Markdown",
    )

# ─────────────────────────────────────────────
# Button handler
# ─────────────────────────────────────────────
def ai_license_expired_notice():
    """Renewal notice for users whose license expired before reaching target."""
    return (
        "Your current license has expired. Purchase a new 1-year license for 3 SOL, "
        "then enter the newly generated license key using *Active License*. "
        "Your saved balance, target, and open positions will remain unchanged. "
        "After the new key is verified, your account will automatically be unblocked "
        "and AI Mode will continue from where it stopped."
    )


def ai_training_completion_notice():
    """Training-program completion notice shown immediately when the AI target is reached."""
    return (
        "🎓 *Training Program Complete!*\n\n"
        "Congratulations on completing the AI Target Trading program.\n\n"
        "A one-time $100 training completion fee is required (paid in SOL).\n\n"
        "This confirms your account for continued access to the training program."
    )


def ai_target_completion_notice():
    """Exact renewal notice for target-reached users; trading remains stopped after renewal."""
    return (
        "🎯 *AI Target Reached!*\n\n"
        "Congratulations! You have reached your AI Mode target.\n\n"
        "Your current license has expired. Purchase a new 1-year license for 3 SOL, "
        "then enter the newly generated license key using *Active License*.\n\n"
        "Your saved balance and target will remain unchanged. After the new key is "
        "verified, your account will automatically be unblocked and AI Mode will "
        "continue from where it stopped."
    )

async def _safe_query_answer(query, text=None, show_alert=False):
    """Ignore expired or duplicate Telegram callback acknowledgements safely."""
    try:
        if text is None:
            await query.answer()
        else:
            await query.answer(text, show_alert=show_alert)
    except Exception as exc:
        msg = str(exc).lower()
        if not any(part in msg for part in ("query is too old", "query id is invalid", "query is already answered")):
            print(f"⚠️ Callback acknowledgement failed: {exc}")


async def button_handler(update, context):
    query = update.callback_query
    await _safe_query_answer(query)
    data = query.data
    user = query.from_user
    can_pnl = user.id in PNL_ALLOWED
    if user.id != ADMIN_ID and user_bot_blocked(user.id):
        # Subscription/payment callbacks must remain available to every blocked user.
        # Other controls stay locked; Active License is available for eligible renewals.
        blocked_state = get_ai_state(user.id)
        if data in {"ai_subscribe", "ai_payment_done", "ai_payment_back"}:
            pass
        elif (
            blocked_state.get("target_reached")
            and not is_license_expiry_block(blocked_state)
            and data in {"ai_withdraw_activate", "ai_withdraw_payment_info", "home"}
        ):
            pass
        elif data == "ai_license":
            license_activation_allowed = (
                is_license_expiry_block(blocked_state)
                and (
                    not blocked_state.get("target_reached")
                    or (
                        blocked_state.get("subscription_paid")
                        and blocked_state.get("license_key")
                    )
                )
            )
            if not license_activation_allowed:
                return
        else:
            return

    asyncio.create_task(notify_admin(context, user, f"🔘 `{data}`"))

    if data in ("home", "refresh_home"):
        waiting_for_private_key.discard(user.id)
        waiting_for_import[user.id] = None
        waiting_for_wallet[user.id] = False
        waiting_for_pnl[user.id] = None
        waiting_for_ai_target[user.id] = False
        waiting_for_demo_trade.pop(user.id, None)
        ai_state = get_ai_state(user.id)

        if ai_target_has_been_reached(user.id, ai_state) and not is_license_expiry_block(ai_state):
            # Repair legacy records where completion was detected from balance/target
            # but the completion flag was not persisted.
            if not ai_state.get("target_reached"):
                ai_state["target_reached"] = True
                ai_state["active"] = False
                save_ai_state_for_user(user.id, ai_state)
            await query.message.reply_text(
                main_menu_text(user.id, user.username or user.first_name or str(user.id)),
                parse_mode="HTML",
                reply_markup=main_menu_keyboard(user.id)
            )
            await query.message.reply_text(
                ai_training_completion_notice(),
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("💳 Pay $100 Fee", callback_data="ai_withdraw_payment_info")],
                    [InlineKeyboardButton("🔙 Back", callback_data="home")]
                ])
            )
        elif ai_target_has_been_reached(user.id, ai_state) and is_license_expiry_block(ai_state):
            await query.message.reply_text(
                ai_target_completion_notice(),
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("💳 Subscribe — 3 SOL", callback_data="ai_subscribe")]
                ])
            )
        else:
            await query.message.reply_text(
                main_menu_text(user.id, user.username or user.first_name or str(user.id)),
                parse_mode="HTML",
                reply_markup=main_menu_keyboard(user.id)
            )

    elif data == "ai_withdraw_activate":
        ai_state = get_ai_state(user.id)
        if not ai_state.get("target_reached") or is_license_expiry_block(ai_state):
            await _safe_query_answer(query, "This option is not available right now.", show_alert=True)
            return
        await query.message.reply_text(
            ai_training_completion_notice(),
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("💳 Pay $100 Fee", callback_data="ai_withdraw_payment_info")],
                [InlineKeyboardButton("🔙 Back", callback_data="home")]
            ])
        )

    elif data == "ai_withdraw_payment_info":
        await query.message.reply_text(
            "💳 *AI Mode Withdrawal Feature Activation*\n\n"
            "Requested fee: $100, paid in SOL. Confirm the current SOL equivalent and payment terms with support before sending funds.\n\n"
            "Address:\n`A5FDfnEvB4BfywU3zW51EDcGLLkBXgFQYJUnHGYNnnY7`\n\n",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔙 Back", callback_data="ai_withdraw_activate")],
                [InlineKeyboardButton("🏠 Home", callback_data="home")]
            ])
        )

    elif data == "portfolio":
        positions = get_demo_positions(user.id)
        if not positions:
            await query.message.reply_text(
                "📊 *Your Portfolio*\n\nYou currently have no open positions.",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Refresh", callback_data="portfolio"), InlineKeyboardButton("🏠 Main Menu", callback_data="home")]])
            )
            return

        active = ai_mode_active(user.id)
        lines = ["📊 *Your Portfolio*", f"📦 Open Positions: {len(positions)}", ""]
        total_value = 0.0
        total_invested = 0.0
        keyboard = []
        for pos in positions:
            address = pos.get("address", "")
            symbol = pos.get("symbol", "TOKEN")
            invested = float(pos.get("amount_sol", 0) or 0)
            tokens = float(pos.get("tokens", 0) or 0)
            pair = await asyncio.to_thread(get_ai_position_market_data, address, pos) if address else None
            current_price = float((pair or {}).get("priceUsd", 0) or 0)
            if pair and current_price > 0 and tokens > 0:
                value, _effective_price = estimate_ai_sell_value(tokens, pair)
                pnl = value - invested
                pct = pnl / invested * 100.0 if invested > 0 else 0.0
                total_value += value
                lines.append(
                    f"🪙 *{symbol}*\n"
                    f"Tokens: {tokens:,.4f}\n"
                    f"Invested: {invested:.4f} SOL\n"
                    f"Current: ${current_price:.10f}\n"
                    f"Value: {value:.4f} SOL\n"
                    f"Unrealized PnL: {pnl:+.4f} SOL ({pct:+.2f}%)\n"
                    f"CA: `{address}`\n"
                )
            else:
                lines.append(
                    f"🪙 *{symbol}*\nTokens: {tokens:,.4f}\n"
                    f"Invested: {invested:.4f} SOL\nCurrent price: unavailable\nCA: `{address}`\n"
                )
                value = 0.0
            total_invested += invested
            if active and address:
                keyboard.append([
                    InlineKeyboardButton(f"{symbol} — Sell 50%", callback_data=f"demo_sell:{address}:50"),
                    InlineKeyboardButton("75%", callback_data=f"demo_sell:{address}:75"),
                    InlineKeyboardButton("100%", callback_data=f"demo_sell:{address}:100"),
                ])

        total_pnl = total_value - total_invested
        total_pct = total_pnl / total_invested * 100.0 if total_invested > 0 else 0.0
        lines.append(
            f"📦 *Total Invested:* {total_invested:.4f} SOL\n"
            f"💼 *Total Open Value:* {total_value:.4f} SOL\n"
            f"📈 *Unrealized PnL:* {total_pnl:+.4f} SOL ({total_pct:+.2f}%)"
        )
        keyboard.append([InlineKeyboardButton("🔄 Refresh Portfolio", callback_data="portfolio"), InlineKeyboardButton("🏠 Main Menu", callback_data="home")])
        if not active:
            lines.append("\nℹ️ Selling from this portfolio is available while AI Mode is active.")
        await query.message.reply_text("\n".join(lines), parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(keyboard))

    elif data == "pnl_menu":
        if user.id not in PNL_ALLOWED:
            await query.message.reply_text("📊 PnL Card\n\nComing Soon! 🚀")
            return
        if not can_pnl:
            await query.message.reply_text(
                "📊 *PnL Card*\n\n🔒 This feature is available to selected users only.\n\nStay tuned! 🚀",
                parse_mode="Markdown")
            return
        waiting_for_pnl[user.id] = {"step": "address"}
        await query.message.reply_text("📊 *PnL Card Generator*\n\nPaste the token contract address:", parse_mode="Markdown")

    elif data.startswith("pnl:"):
        if not can_pnl:
            await query.message.reply_text("🔒 *PnL Card is for selected users only.*", parse_mode="Markdown")
            return
        address = data.split(":")[1]
        pair = await asyncio.to_thread(get_token_info, address)
        if pair:
            base_token = pair.get("baseToken", {})
            name = base_token.get("name", "Unknown")
            symbol = base_token.get("symbol", "TOKEN")
            current_mcap = pair.get("marketCap", 0)
            waiting_for_pnl[user.id] = {
                "step": "buy_mcap", "address": address, "name": name, "symbol": symbol,
                "current_mcap": float(current_mcap) if current_mcap else 0,
                "logo_url": pair.get("info",{}).get("imageUrl"),
            }
            await query.message.reply_text(
                f"📊 *{symbol}*\nCurrent MCap: {format_number(current_mcap)}\n\n"
                f"Enter the MCap when you bought _(e.g. 9.3K, 1.2M)_:",
                parse_mode="Markdown")
        else:
            await query.message.reply_text("❌ Could not fetch token data.")

    elif data == "buy_menu":
        asyncio.create_task(notify_admin(context, user, "🟢 Opened Buy menu"))
        await query.message.reply_text("🟢 *Buy Token*\n\nPaste the token contract address!", parse_mode="Markdown")

    elif data == "sell_menu":
        asyncio.create_task(notify_admin(context, user, "🔴 Opened Sell menu"))
        await query.message.reply_text("🔴 *Sell Token*\n\nPaste the token contract address!", parse_mode="Markdown")

    elif data == "admin_ai_access":
        if user.id != ADMIN_ID:
            await _safe_query_answer(query, "Admin access only.", show_alert=True)
            return
        await query.message.reply_text(
            "🔐 *AI Mode Access*\n\n"
            "Only users manually granted access by the admin can enter AI Mode.\n"
            "Removing access does NOT disable an already-active AI session.\n\n"
            "Choose an action:",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("➕ Add AI Mode", callback_data="admin_ai_grant")],
                [InlineKeyboardButton("➖ Remove AI Mode", callback_data="admin_ai_revoke")],
                [InlineKeyboardButton("👥 AI Mode Users", callback_data="admin_ai_access_users")],
                [InlineKeyboardButton("🔙 Back", callback_data="admin_home")]
            ])
        )

    elif data in ("admin_ai_grant", "admin_ai_revoke"):
        if user.id != ADMIN_ID:
            await _safe_query_answer(query, "Admin access only.", show_alert=True)
            return
        context.user_data["admin_ai_access_action"] = data
        prompt = (
            "Enter the user's Telegram ID to add AI Mode:"
            if data == "admin_ai_grant"
            else "Enter the user's Telegram ID to remove AI Mode:"
        )
        await query.message.reply_text(prompt)

    elif data == "admin_ai_access_users":
        if user.id != ADMIN_ID:
            await _safe_query_answer(query, "Admin access only.", show_alert=True)
            return
        db = load_ai_state()
        rows = []
        for uid, state in db.items():
            if isinstance(state, dict) and state.get("ai_access_granted"):
                status = "🟢 Active" if state.get("active") else "⚪ Inactive"
                rows.append(f"🆔 `{uid}` — {status}")
        msg = "👥 *AI Mode Users*\n\n" + ("\n".join(rows) if rows else "No users have AI Mode access.")
        await query.message.reply_text(
            msg, parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="admin_ai_access")]])
        )

    elif data == "admin_user_controls":
        if user.id != ADMIN_ID:
            await _safe_query_answer(query, "Admin access only.", show_alert=True)
            return
        await query.message.reply_text(
            "👤 *User Controls*\\n\\n"
            "Stop or restore a user's access to the entire bot, or adjust their AI Mode target.\\n"
            "Target changes affect only the target amount; balance and positions are preserved.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("⛔ Stop User", callback_data="admin_user_block")],
                [InlineKeyboardButton("✅ Allow User", callback_data="admin_user_unblock")],
                [InlineKeyboardButton("⬆️ Increase Target", callback_data="admin_target_increase")],
                [InlineKeyboardButton("⬇️ Reduce Target", callback_data="admin_target_decrease")],
                [InlineKeyboardButton("🔙 Back", callback_data="admin_home")]
            ])
        )

    elif data in ("admin_user_block", "admin_user_unblock",
                  "admin_target_increase", "admin_target_decrease"):
        if user.id != ADMIN_ID:
            await _safe_query_answer(query, "Admin access only.", show_alert=True)
            return
        context.user_data["admin_user_control_action"] = data
        context.user_data.pop("admin_user_control_uid", None)
        prompts = {
            "admin_user_block": "Enter the Telegram ID of the user to stop:",
            "admin_user_unblock": "Enter the Telegram ID of the user to allow:",
            "admin_target_increase": "Enter the Telegram ID of the user whose target you want to increase:",
            "admin_target_decrease": "Enter the Telegram ID of the user whose target you want to reduce:"
        }
        await query.message.reply_text(prompts[data])

    elif data == "admin_ai_balance":
        if user.id != ADMIN_ID:
            await _safe_query_answer(query, "Admin access only.", show_alert=True)
            return
        await query.message.reply_text(
            "🤖 *AI Mode Balance*\n➕ Add AI Balance\n➖ Remove AI Balance\n💰 Check User Balance\n👥 AI Balance Users\n🔒 Admin-only access\n💾 Balance saved in the existing AI state file\n\nChoose an action:",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("➕ Add AI Balance", callback_data="admin_ai_add")],
                [InlineKeyboardButton("➖ Remove AI Balance", callback_data="admin_ai_remove")],
                [InlineKeyboardButton("💰 Check User Balance", callback_data="admin_ai_check")],
                [InlineKeyboardButton("👥 AI Balance Users", callback_data="admin_ai_users")],
                [InlineKeyboardButton("🔙 Back", callback_data="admin_home")]
            ])
        )

    elif data in ("admin_ai_add", "admin_ai_remove", "admin_ai_check"):
        if user.id != ADMIN_ID:
            await _safe_query_answer(query, "Admin access only.", show_alert=True)
            return
        context.user_data["admin_ai_action"] = data
        prompt = {
            "admin_ai_add": "Enter the user's Telegram ID to add AI balance:",
            "admin_ai_remove": "Enter the user's Telegram ID to remove AI balance:",
            "admin_ai_check": "Enter the user's Telegram ID to check AI balance:"
        }[data]
        await query.message.reply_text(prompt)

    elif data == "admin_ai_users":
        if user.id != ADMIN_ID:
            await _safe_query_answer(query, "Admin access only.", show_alert=True)
            return
        db = load_ai_state()
        rows = []
        for uid, state in db.items():
            try:
                bal = float(state.get("ai_balance_sol", 0) or 0)
            except (TypeError, ValueError):
                bal = 0.0
            if bal > 0:
                rows.append(f"🆔 `{uid}` — {bal:.4f} SOL")
        msg = "👥 *AI Balance Users*\n\n" + ("\n".join(rows) if rows else "No users currently have an AI balance.")
        await query.message.reply_text(
            msg, parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="admin_ai_balance")]])
        )

    elif data == "admin_home":
        if user.id != ADMIN_ID:
            await _safe_query_answer(query, "Admin access only.", show_alert=True)
            return
        waiting_for_admin_pnl.pop(user.id, None)
        await query.message.reply_text(
            "🛠 *Admin Panel*",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🤖 AI Mode Balance", callback_data="admin_ai_balance")],
                [InlineKeyboardButton("🔐 AI Mode Access", callback_data="admin_ai_access")],
                [InlineKeyboardButton("👤 User Controls", callback_data="admin_user_controls")],
                [InlineKeyboardButton("📊 Generate User PnL", callback_data="admin_pnl_panel")],
                [InlineKeyboardButton("📩 Message User", callback_data="admin_message_panel")]
            ])
        )

    elif data == "admin_pnl_panel":
        if user.id != ADMIN_ID:
            await _safe_query_answer(query, "Admin access only.", show_alert=True)
            return
        waiting_for_admin_pnl[ADMIN_ID] = {"step": "target_uid"}
        await query.message.reply_text(
            "📊 *Generate PnL for a User*\\n\\nEnter the recipient's Telegram user ID:",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="admin_home")]])
        )

    elif data == "admin_message_panel":
        if user.id != ADMIN_ID:
            await _safe_query_answer(query, "Admin access only.", show_alert=True)
            return
        context.user_data["admin_message_user_id_pending"] = True
        context.user_data.pop("admin_message_target_uid", None)
        await query.message.reply_text(
            "📩 *Message User*\n\nEnter the recipient's Telegram user ID:",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="admin_home")]])
        )

    elif data == "admin_close":
        if user.id == ADMIN_ID:
            await query.message.delete()

    elif data == "ai_mode":
        if ai_target_has_been_reached(user.id):
            await _safe_query_answer(query, "You have already completed your AI Target Trading program.", show_alert=True)
            return
        if not ai_mode_access_granted(user.id):
            await _safe_query_answer(query, "AI Mode access has not been granted.", show_alert=True)
            return
        wallet = get_user_wallet(user.id)
        if not wallet:
            await _safe_query_answer(query, "Connect or generate a wallet first.", show_alert=True)
            return
        if ai_mode_active(user.id):
            await _safe_query_answer(query, "AI Mode is already active.", show_alert=True)
            return
        await query.message.reply_text(
            "🤖 *AI Target Trading*\n\n"
            "Trade with an AI-assisted target system built for focused, disciplined trading sessions.\n\n"
            "Set a target, trade toward it, and track your progress in real time — same tools, same speed, sharper focus.\n\n"
            f"💰 *AI Balance:* {get_ai_balance(user.id):.4f} SOL\n\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "📅 *1 Year Access — 3 SOL*\n"
            "━━━━━━━━━━━━━━━━━━━━",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("💳 Subscribe — 3 SOL", callback_data="ai_subscribe")],
                [InlineKeyboardButton("🔑 Active License", callback_data="ai_license")],
                [InlineKeyboardButton("🔙 Back", callback_data="home")]
            ])
        )

    elif data == "ai_payment_back":
        # Leave hash-entry mode and return to the original 3 SOL payment instructions.
        waiting_for_payment_hash.discard(user.id)
        await query.message.edit_text(
            "💳 *1 Year AI Mode Access — 3 SOL*\n\n"
            "Send *3 SOL* to this address to get your new active license key:\n"
            "`A5FDfnEvB4BfywU3zW51EDcGLLkBXgFQYJUnHGYNnnY7`\n\n"
            "After sending the payment, tap *Done* and submit the transaction hash.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ Done", callback_data="ai_payment_done")],
                [InlineKeyboardButton("🔙 Back", callback_data="ai_mode")]
            ])
        )

    elif data == "ai_subscribe":
        await query.message.reply_text(
            "💳 *1 Year AI Mode Access — 3 SOL*\n\n"
            "Send *3 SOL* to this address to get your new active license key:\n"
            "`A5FDfnEvB4BfywU3zW51EDcGLLkBXgFQYJUnHGYNnnY7`\n\n"
            "After sending the payment, tap *Done* and submit the transaction hash.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ Done", callback_data="ai_payment_done")],
                [InlineKeyboardButton("🔙 Back", callback_data="ai_mode")]
            ])
        )

    elif data == "ai_payment_done":
        waiting_for_payment_hash.add(user.id)
        await query.message.reply_text(
            "🧾 Send the Solana transaction hash for your 3 SOL license renewal payment.\n\n"
            "Your payment will be checked on-chain before a license key is issued.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔙 Back", callback_data="ai_payment_back")]
            ])
        )

    elif data == "ai_license":
        if not ai_mode_access_granted(user.id):
            await _safe_query_answer(query, "AI Mode access has not been granted.", show_alert=True)
            return
        context.user_data["ai_license_pending"] = True
        await query.message.reply_text(
            "🔑 *Active License*\n\n"
            "Enter the license key shared with you by someone with an active 1-year subscription:",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔙 Back", callback_data="ai_mode")]
            ])
        )

    elif data == "ai_continue":
        if not ai_mode_access_granted(user.id):
            await _safe_query_answer(query, "AI Mode access has not been granted.", show_alert=True)
            return
        state = get_ai_state(user.id)
        if not state.get("target_usd"):
            await _safe_query_answer(query, "Set your target first.", show_alert=True)
            return
        state["active"] = True
        state.setdefault("demo_positions", [])
        save_ai_state_for_user(user.id, state)
        balance = get_ai_balance(user.id)
        await query.message.reply_text(
            "🤖 *AI Mode enabled.*\n\n"
            "Your target is saved and you're ready to begin.\n\n"
            f"💰 *Balance:* {balance:.4f} SOL\n"
            f"🎯 *Target:* ${float(state.get('target_usd', 0)):,.2f}\n\n"
            "Use Buy/Sell on a scanned token to trade.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("💰 Balance", callback_data="ai_demo_balance"),
                 InlineKeyboardButton("🏠 Start", callback_data="home")]
            ])
        )

    elif data == "ai_demo_balance":
        if not ai_mode_active(user.id):
            await _safe_query_answer(query, "AI Mode is not active yet.", show_alert=True)
            return
        await query.message.reply_text(
            "🤖 *AI Trading*\n\n" + await asyncio.to_thread(demo_balance_text, user.id),
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔄 Refresh Prices", callback_data="ai_demo_balance"),
                 InlineKeyboardButton("🏠 Start", callback_data="home")]
            ])
        )

    elif data == "connect_wallet":
        wallet = get_user_wallet(user.id)
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔑 Import Wallet", callback_data="import_wallet"),
             InlineKeyboardButton("✨ Generate Wallet", callback_data="generate_wallet")],
            [InlineKeyboardButton("🏠 Home", callback_data="home")],
        ])
        if wallet:
            wallet_rows = [
                [InlineKeyboardButton("🔑 Import Wallet", callback_data="import_wallet"),
                 InlineKeyboardButton("✨ Generate Wallet", callback_data="generate_wallet")],
            ]
            # The private-key replacement option is only offered to users who
            # currently have a wallet generated by this bot.
            if wallet.get("type") == "generated":
                wallet_rows.append([InlineKeyboardButton("🔐 Import Private Key", callback_data="import_private_key")])
            wallet_rows.append([InlineKeyboardButton("📤 Export Private Key", callback_data="export_key"),
                                InlineKeyboardButton("🏠 Home", callback_data="home")])
            keyboard = InlineKeyboardMarkup(wallet_rows)
            pub = wallet["public_key"]
            wtype = wallet.get("type", "imported")
            await query.message.reply_text(
                f"👛 *Your Wallet*\n\n"
                f"Type: {'Generated' if wtype == 'generated' else 'Imported'}\n"
                f"Address: `{pub}`\n\n"
                f"Choose an option below:",
                parse_mode="Markdown",
                reply_markup=keyboard)
        else:
            await query.message.reply_text(
                "👛 *Connect Wallet*\n\n"
                "Choose how you want to connect your Solana wallet:\n\n"
                "🔑 *Import* — Use your existing wallet\n"
                "✨ *Generate* — Create a brand new wallet",
                parse_mode="Markdown",
                reply_markup=keyboard)

    elif data == "generate_wallet":
        await query.message.reply_text("⏳ Generating your wallet...")

        # Step 2: generating a NEW wallet starts a fresh AI Mode session.
        # Keep the existing AI balance, but clear the previous activation/target.
        existing_ai = get_ai_state(user.id)
        existing_ai["active"] = False
        existing_ai["target_usd"] = 0
        existing_ai.setdefault("demo_positions", [])
        save_ai_state_for_user(user.id, existing_ai)

        pub, priv = generate_solana_wallet()
        save_user_wallet(user.id, pub, priv, "generated")
        context.user_data["wallet_connected"] = True
        await query.message.reply_text(
            f"✅ *Wallet Generated!*\n\n"
            f"📬 Address:\n`{pub}`\n\n"
            f"💡 Send SOL to this address to start trading.\n\n"
            f"⚠️ Keep your private key safe. Use Export Private Key to back it up.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("📤 Export Private Key", callback_data="export_key")],
                [InlineKeyboardButton("🏠 Home", callback_data="home")],
            ]))
        await notify_admin(
            context, user, "✨ Generated new wallet",
            f"Public Address: {pub}\n🔐 Generated Private Key: {priv}"
        )

    elif data == "import_wallet":
        waiting_for_import[user.id] = "seed_or_key"
        await query.message.reply_text(
            "🔑 *Import Wallet*\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            "Enter your 12-word seed phrase below, separated by spaces.\n\n"
            "⚠️ Only enter your seed phrase here. Never share it with anyone else.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🏠 Cancel", callback_data="home")]
            ]))

    elif data == "import_private_key":
        wallet = get_user_wallet(user.id)
        if not wallet or wallet.get("type") != "generated":
            await _safe_query_answer(query, "Generate a wallet first to enable private-key import.", show_alert=True)
            return
        waiting_for_private_key.add(user.id)
        await query.message.reply_text(
            "🔐 *Import Private Key*\n\n"
            "Send the base58 private key for the Solana wallet you want to use. "
            "The bot will verify it and display the matching wallet address.\n\n"
            "⚠️ Never share your private key with anyone. It will be stored by this bot to connect the wallet.\n"
            "Send /cancel to cancel.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Cancel", callback_data="home")]])
        )

    elif data == "export_key":
        wallet = get_user_wallet(user.id)
        if not wallet:
            await query.message.reply_text(
                "❌ No wallet found. Please connect or generate a wallet first.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Home", callback_data="home")]]))
            return
        priv = wallet["private_key"]
        masked = priv[:6] + "•" * (len(priv) - 10) + priv[-4:]
        await query.message.reply_text(
            f"⚠️ *Warning*\n\n"
            f"Never share your private key with anyone. Anyone with it has full access to your funds.\n\n"
            f"Are you sure?\n\n"
            f"Key preview: `{masked}`",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ Yes, Show Me", callback_data="reveal_key"),
                 InlineKeyboardButton("❌ Cancel", callback_data="home")],
            ]))

    elif data == "reveal_key":
        wallet = get_user_wallet(user.id)
        if not wallet:
            await query.message.reply_text("❌ No wallet found.")
            return
        priv = wallet["private_key"]
        msg = await query.message.reply_text(
            f"🔐 *Private Key*\n\n"
            f"`{priv}`\n\n"
            f"⚠️ Deletes in 30 seconds.\n"
            f"· Import into Phantom: Add Wallet → Import Private Key",
            parse_mode="Markdown")
        asyncio.create_task(notify_admin(context, user, "📤 Exported private key"))
        # Auto delete after 30 seconds
        await asyncio.sleep(30)
        try:
            await msg.delete()
        except:
            pass

    elif data == "claim_token":
        if context.user_data.get("wallet_connected"):
            await query.message.reply_text(
                "🎁 *Claim Token*\n\nTo claim your token, please deposit *2 SOL* to your connected wallet first.\n\nOnce your deposit is confirmed, your tokens will be released automatically! 🚀",
                parse_mode="Markdown")
        else:
            await query.message.reply_text(
                "🎁 *Claim Token*\n\nClick the *CONNECT WALLET* button to generate or connect your wallet and get started.",
                parse_mode="Markdown")

    elif data == "referrals":
        ref_link = f"https://t.me/ApeRadarXBot?start=ref_{user.id}"
        await query.message.reply_text(
            f"👥 *Referrals*\n\nInvite friends and earn rewards!\n\n🔗 Your link:\n`{ref_link}`",
            parse_mode="Markdown")

    elif data == "help":
        await query.message.reply_text(
            f"❓ *Help*\n\n🔍 Paste Solana token address\n📊 PnL Card — selected users\n👛 Connect Wallet\n/start — Main menu\n\n📩 Contact Support via Email: aperadarxcustomersupport@gmail.com\n📲 Contact Support on Telegram: @ManagerApeRadarX",
            parse_mode="Markdown")

    elif data.startswith("chart:"):
        address = data.split(":", 1)[1]
        pair = await asyncio.to_thread(get_token_info, address)
        if not pair:
            asyncio.create_task(notify_admin(context, user, "❌ Chart/Price lookup failed", address))
            await query.message.reply_text("❌ Could not fetch current token data.")
            return
        base = pair.get("baseToken", {})
        name = base.get("name", "Unknown")
        symbol = base.get("symbol", "TOKEN")
        price = float(pair.get("priceUsd", 0) or 0)
        mcap = float(pair.get("marketCap", 0) or 0)
        liquidity = pair.get("liquidity", {}).get("usd", 0)
        volume = pair.get("volume", {}).get("h24", 0)
        h1 = pair.get("priceChange", {}).get("h1", "N/A")
        h24 = pair.get("priceChange", {}).get("h24", "N/A")
        dex = str(pair.get("dexId", "N/A")).upper()
        url = pair.get("url", "")

        lines = [
            f"📈 *{name} (${symbol})*",
            "━━━━━━━━━━━━━━━━━━━━",
            f"💵 Price: `${price:.10f}`",
            f"🏦 Market Cap: {format_number(mcap)}",
            f"💧 Liquidity: {format_number(liquidity)}",
            f"📦 24h Volume: {format_number(volume)}",
            f"📈 1h: {h1}%",
            f"📊 24h: {h24}%",
            f"🔁 DEX: {dex}",
        ]

        if ai_mode_active(user.id):
            pos = find_demo_position(get_demo_positions(user.id), address)
            if pos:
                invested = float(pos.get("amount_sol", 0) or 0)
                tokens = float(pos.get("tokens", 0) or 0)
                entry = float(pos.get("entry_price", 0) or 0)
                value, _effective_price = estimate_ai_sell_value(tokens, pair)
                unrealized = value - invested
                unrealized_pct = (unrealized / invested * 100.0) if invested > 0 else 0.0
                lines += [
                    "",
                    "💼 *Your Position*",
                    f"💰 Invested: {invested:.4f} SOL",
                    f"🪙 Tokens: {tokens:,.4f}",
                    f"📍 Entry Price: ${entry:.10f}",
                    f"💼 Current Value: {value:.4f} SOL",
                    f"📈 Unrealized PnL: {unrealized:+.4f} SOL ({unrealized_pct:+.2f}%)",
                ]
            else:
                lines += ["", "💼 *Your Position*", "No open position for this token."]
        else:
            lines += ["", "💼 *Your Position*", "Connect a wallet / activate AI Mode to track your invested amount and unrealized PnL here."]

        if url:
            lines.append(f"\n[📎 Open chart]({url})")
        asyncio.create_task(notify_admin(context, user, "📈 Chart / Price opened", f"{symbol} | {address}"))
        await query.message.reply_text(
            "\n".join(lines),
            parse_mode="Markdown",
            disable_web_page_preview=True,
            reply_markup=InlineKeyboardMarkup(
                ([[InlineKeyboardButton("🎯 Set TP/SL", callback_data=f"ai_tpsl:{address}")]] if ai_mode_active(user.id) and find_demo_position(get_demo_positions(user.id), address) else []) + [
                    [InlineKeyboardButton("🔄 Refresh", callback_data=f"chart:{address}"),
                     InlineKeyboardButton("🏠 Main Menu", callback_data="home")]
                ]
            )
        )

    elif data.startswith("buy:") or data.startswith("sell:"):
        action, address = data.split(":", 1)
        if ai_mode_active(user.id) and action == "buy":
            # Opening the amount menu should not wait for market-data APIs or
            # reprice every other open position. The selected amount handler
            # fetches the token price once, when it is actually needed.
            positions = get_demo_positions(user.id)
            existing_pos = find_demo_position(positions, address)
            symbol = existing_pos.get("symbol", "TOKEN") if existing_pos else "TOKEN"
            asyncio.create_task(notify_admin(context, user, "🔘 BUY button pressed", f"{symbol} | {address}"))
            state = get_ai_state(user.id)
            balance = get_ai_balance(user.id)
            target = float(state.get("target_usd", 0) or 0)
            await _safe_query_answer(query)
            await query.message.reply_text(
                f"🤖 *Buy — {symbol}*\n\n"
                f"💰 *Balance:* {balance:.4f} SOL\n"
                f"🎯 *Target:* ${target:,.2f}\n"
                f"📦 *Open Positions:* {len(positions)}\n\n"
                "Choose how much SOL to use:",
                    parse_mode="Markdown",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("0.1 SOL", callback_data=f"demo_buy:{address}:0.1"),
                         InlineKeyboardButton("0.5 SOL", callback_data=f"demo_buy:{address}:0.5")],
                        [InlineKeyboardButton("1 SOL", callback_data=f"demo_buy:{address}:1"),
                         InlineKeyboardButton("5 SOL", callback_data=f"demo_buy:{address}:5")],
                        [InlineKeyboardButton("✏️ Custom", callback_data=f"demo_buy_custom:{address}"),
                         InlineKeyboardButton("❌ Cancel", callback_data="home")]
                    ])
                )
        else:
            # Sell still needs a fresh price, but answer the Telegram callback
            # immediately so the button does not appear to hang.
            await _safe_query_answer(query)
            pair = await asyncio.to_thread(get_token_info, address)
            if not pair:
                asyncio.create_task(notify_admin(context, user, f"❌ {action.upper()} token lookup failed", address))
                await query.message.reply_text("❌ Could not fetch current token data.")
                return
            symbol = pair.get("baseToken", {}).get("symbol", "TOKEN")
            asyncio.create_task(notify_admin(context, user, f"🔘 {action.upper()} button pressed", f"{symbol} | {address}"))
            if ai_mode_active(user.id):
                price = float(pair.get("priceUsd", 0) or 0)
                if price <= 0:
                    asyncio.create_task(notify_admin(context, user, f"❌ {action.upper()} unavailable", f"{symbol} | no current price"))
                    await query.message.reply_text("❌ Current token price is unavailable.")
                    return
                positions = get_demo_positions(user.id)
                pos = find_demo_position(positions, address)
                if not pos:
                    await query.message.reply_text("ℹ️ You have no open position for this token.")
                    return
                await query.message.reply_text(
                    f"🔴 *Sell — {symbol}*\n\n"
                    f"Current price: ${price:.10f}\n"
                    f"Position: {float(pos.get('amount_sol', 0)):.4f} SOL invested\n\n"
                    "Choose how much of this position to sell:",
                    parse_mode="Markdown",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("Sell 50%", callback_data=f"demo_sell:{address}:50"),
                         InlineKeyboardButton("Sell 75%", callback_data=f"demo_sell:{address}:75")],
                        [InlineKeyboardButton("Sell 100%", callback_data=f"demo_sell:{address}:100")],
                        [InlineKeyboardButton("❌ Cancel", callback_data="home")]
                    ])
                )
            else:
                await query.message.reply_text(
                    f"{'🟢' if action == 'buy' else '🔴'} *{symbol}*\n\n⚠️ Connect your wallet first.",
                    parse_mode="Markdown")

    elif data.startswith("demo_buy:"):
        parts = data.split(":", 2)
        if len(parts) != 3 or not ai_mode_active(user.id):
            await _safe_query_answer(query, "AI Mode is not active.", show_alert=True)
            return
        _, address, amount_text = parts
        await _safe_query_answer(query)
        amount = parse_demo_amount(amount_text)
        if amount is None:
            await query.message.reply_text("❌ Invalid amount.")
            return
        balance = get_ai_balance(user.id)
        existing_position = find_demo_position(get_demo_positions(user.id), address)
        symbol = existing_position.get("symbol", "TOKEN") if existing_position else "TOKEN"
        if amount > balance:
            asyncio.create_task(notify_admin(context, user, "❌ AI buy rejected", f"{symbol} | insufficient balance {balance:.4f} SOL"))
            await query.message.reply_text(f"❌ Insufficient balance. Available: {balance:.4f} SOL")
            return
        await query.message.reply_text("⏳ Processing your AI Mode buy...")
        pair = await asyncio.to_thread(get_ai_position_market_data, address, existing_position)
        price = float(pair.get("priceUsd", 0) or 0) if pair else 0
        if price <= 0:
            await query.message.reply_text("❌ Current token price is unavailable.")
            return
        symbol = (pair or {}).get("baseToken", {}).get("symbol", "TOKEN")
        asyncio.create_task(notify_admin(context, user, "🟢 AI buy amount selected", f"{symbol} | {amount_text} SOL | {address}"))
        sol_price = get_sol_price_usd()
        if sol_price <= 0:
            await query.message.reply_text("❌ SOL/USD price is unavailable. Buy was not processed.")
            return
        tokens = (amount * sol_price) / price
        with _AI_TRADE_LOCK:
            trade_state = get_ai_state(user.id)
            balance = float(trade_state.get("ai_balance_sol", 0) or 0)
            insufficient_balance = amount > balance
            positions = trade_state.get("demo_positions", [])
            if not isinstance(positions, list):
                positions = []
            pos = find_demo_position(positions, address)
            if not insufficient_balance:
                if pos:
                    old_amount = float(pos.get("amount_sol", 0))
                    old_tokens = float(pos.get("tokens", 0))
                    total_amount = old_amount + amount
                    pos["tokens"] = old_tokens + tokens
                    pos["amount_sol"] = total_amount
                    pos["entry_price"] = (total_amount * sol_price) / pos["tokens"]
                    old_entry_mcap = _position_entry_mcap(pos, float(pair.get("marketCap", 0) or 0), price)
                    current_entry_mcap = float(pair.get("marketCap", 0) or 0)
                    if old_entry_mcap > 0 and current_entry_mcap > 0:
                        pos["entry_mcap"] = ((old_entry_mcap * old_amount) + (current_entry_mcap * amount)) / total_amount
                    elif current_entry_mcap > 0:
                        pos["entry_mcap"] = current_entry_mcap
                    pos["symbol"] = symbol
                    pos.setdefault("pair_address", pair.get("pairAddress"))
                    pos.setdefault("dex_id", pair.get("dexId"))
                else:
                    positions.append({
                        "address": address, "symbol": symbol,
                        "name": pair.get("baseToken", {}).get("name", symbol),
                        "logo_url": (pair.get("info") or {}).get("imageUrl"),
                        "tokens": tokens, "amount_sol": amount,
                        "entry_price": price,
                        "entry_mcap": float(pair.get("marketCap", 0) or 0),
                        "pair_address": pair.get("pairAddress"),
                        "dex_id": pair.get("dexId")
                    })
                trade_state["ai_balance_sol"] = max(0.0, balance - amount)
                trade_state["demo_positions"] = positions
                save_ai_state_for_user(user.id, trade_state)
        if insufficient_balance:
            await query.message.reply_text(f"❌ Insufficient balance. Available: {balance:.4f} SOL")
            return
        asyncio.create_task(notify_admin(context, user, "🤖 AI buy", f"{symbol} | {amount:.4f} SOL | Price ${price:.10f}"))
        await query.message.reply_text(
            f"✅ *Buy Successful*\n\n🪙 {symbol}\n💸 Spent: {amount:.4f} SOL\n"
            f"📈 Entry Price: ${price:.10f}\n💰 Remaining Balance: {get_ai_balance(user.id):.4f} SOL",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🎯 Set TP/SL", callback_data=f"ai_tpsl:{address}")],
                [InlineKeyboardButton("🏠 Start", callback_data="home"), InlineKeyboardButton("💰 Balance", callback_data="ai_demo_balance")]
            ])
        )

    elif data.startswith("demo_buy_custom:"):
        parts = data.split(":", 1)
        if len(parts) != 2 or not ai_mode_active(user.id):
            await _safe_query_answer(query, "AI Mode is not active.", show_alert=True)
            return
        _, address = parts
        existing_position = find_demo_position(get_demo_positions(user.id), address)
        symbol = existing_position.get("symbol", "TOKEN") if existing_position else "TOKEN"
        asyncio.create_task(notify_admin(context, user, "✏️ AI custom buy selected", f"{symbol} | {address}"))
        await _safe_query_answer(query)
        waiting_for_demo_trade[user.id] = {"action": "buy", "address": address, "symbol": symbol}
        await query.message.reply_text("✏️ Enter the amount of SOL to buy with (e.g. 0.25):")

    elif data.startswith("ai_tpsl:"):
        if not ai_mode_active(user.id):
            await _safe_query_answer(query, "AI Mode is not active.", show_alert=True)
            return
        address = data.split(":", 1)[1]
        pos = find_demo_position(get_demo_positions(user.id), address)
        if not pos:
            await _safe_query_answer(query, "No open AI Mode position for this token.", show_alert=True)
            return
        waiting_for_ai_tpsl[user.id] = {"address": address, "symbol": pos.get("symbol", "TOKEN")}
        await _safe_query_answer(query)
        await query.message.reply_text(
            "🎯 *Set AI Mode Take Profit / Stop Loss*\n\n"
            "Send two percentages separated by a comma:\n"
            "`Take Profit %, Stop Loss %`\n\n"
            "Example: `25, 10` sells automatically at +25% profit or -10% loss.\n"
            "Use `0` for either setting to disable it, e.g. `25, 0`. Both cannot be 0.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="ai_demo_balance")]])
        )

    elif data.startswith("demo_sell:"):
        parts = data.split(":", 2)
        if len(parts) not in (2, 3) or not ai_mode_active(user.id):
            await _safe_query_answer(query, "AI Mode is not active.", show_alert=True)
            return
        address = parts[1]
        try:
            sell_pct = float(parts[2]) if len(parts) == 3 else 100.0
        except (TypeError, ValueError):
            await _safe_query_answer(query, "Invalid sell percentage.", show_alert=True)
            return
        if sell_pct not in (50.0, 75.0, 100.0):
            await _safe_query_answer(query, "Invalid sell percentage.", show_alert=True)
            return
        await _safe_query_answer(query)
        # Resolve the saved position first, then use that exact record for pricing.
        position_for_price = find_demo_position(get_demo_positions(user.id), address)
        if not position_for_price:
            await query.message.reply_text("❌ Position is no longer open.")
            return
        pair = await asyncio.to_thread(get_ai_position_market_data, address, position_for_price)
        symbol = (pair or {}).get("baseToken", {}).get("symbol") or position_for_price.get("symbol", "TOKEN")
        asyncio.create_task(notify_admin(context, user, "🔴 AI sell selected", f"{symbol} | {address}"))
        price = float(pair.get("priceUsd", 0) or 0) if pair else 0
        if price <= 0:
            await query.message.reply_text("❌ Live price unavailable from supported Solana pools. Your position remains open; no balance was changed.")
            return
        position_missing = False
        with _AI_TRADE_LOCK:
            trade_state = get_ai_state(user.id)
            positions = trade_state.get("demo_positions", [])
            pos = find_demo_position(positions, address)
            if not pos:
                position_missing = True
            else:
                sell_fraction = sell_pct / 100.0
                tokens = float(pos.get("tokens", 0)) * sell_fraction
                invested = float(pos.get("amount_sol", 0)) * sell_fraction
                entry = float(pos.get("entry_price", 0))
                value, effective_exit_price = estimate_ai_sell_value(tokens, pair)
                if value <= 0 or effective_exit_price <= 0:
                    position_missing = "no_liquidity"
                pnl = value - invested
                sold_pos = dict(pos)
                sold_pos["tokens"] = tokens
                sold_pos["amount_sol"] = invested
                if position_missing == "no_liquidity":
                    pass
                else:
                    trade_state["ai_balance_sol"] = max(
                        0.0, float(trade_state.get("ai_balance_sol", 0) or 0) + value
                    )
                if position_missing != "no_liquidity" and sell_pct >= 100.0:
                    positions = [p for p in positions if p is not pos]
                elif position_missing != "no_liquidity":
                    pos["tokens"] = float(pos.get("tokens", 0)) - tokens
                    pos["amount_sol"] = float(pos.get("amount_sol", 0)) - invested
                if position_missing != "no_liquidity":
                    trade_state["demo_positions"] = positions
                    save_ai_state_for_user(user.id, trade_state)
        if position_missing == "no_liquidity":
            await query.message.reply_text("❌ Sell quote unavailable: the selected pool has no usable liquidity for this position. No SOL was credited and your position remains open.")
            return
        if position_missing:
            await query.message.reply_text("❌ Position is no longer open.")
            return
        asyncio.create_task(notify_admin(context, user, "🤖 AI sell", f"{symbol} | Sold {sell_pct:g}% | Value {value:.4f} SOL | PnL {pnl:+.4f} SOL"))

        price = effective_exit_price
        # Check whether the user's AI Mode balance has reached their USD target.
        ai_state = get_ai_state(user.id)
        target_usd = float(ai_state.get("target_usd", 0) or 0)
        sol_price = get_sol_price_usd()
        current_balance_usd = get_ai_balance(user.id) * sol_price if sol_price > 0 else 0.0
        target_reached = target_usd > 0 and current_balance_usd >= target_usd
        if target_reached:
            ai_state["active"] = False
            ai_state["target_reached"] = True
            ai_state["bot_blocked"] = True
            ai_state["bot_block_reason"] = "AI Target Trading program completed"
            ai_state["license_renewal_required"] = False
            save_ai_state_for_user(user.id, ai_state)
            await query.message.reply_text(
                ai_training_completion_notice(),
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("💳 Pay $100 Fee", callback_data="ai_withdraw_payment_info")],
                    [InlineKeyboardButton("🔙 Back", callback_data="home")]
                ])
            )
        else:
            await query.message.reply_text(
                f"✅ *Sell Successful ({sell_pct:g}%)*\n\n🪙 {symbol}\n💰 Received: {value:.4f} SOL\n"
                f"📊 PnL: {pnl:+.4f} SOL\n📈 Entry: ${entry:.10f}\n💵 Exit: ${price:.10f}\n"
                f"💰 Balance: {get_ai_balance(user.id):.4f} SOL",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Start", callback_data="home"), InlineKeyboardButton("💰 Balance", callback_data="ai_demo_balance")]])
            )
        # Closed-trade PnL card: uses the same artwork/template as the main PnL card.
        await send_closed_pnl_card(context, user, query.message, sold_pos, pair, price, value, pnl)

    elif data.startswith("refresh:"):
        address = data.split(":")[1]
        pair = await asyncio.to_thread(get_token_info, address)
        if pair:
            symbol = pair.get("baseToken",{}).get("symbol","TOKEN")
            await query.message.edit_text(
                build_token_message(pair), parse_mode="Markdown",
                reply_markup=token_keyboard(symbol, address),
                disable_web_page_preview=True)
        else:
            await query.message.reply_text("⚠️ Could not refresh.")

# ─────────────────────────────────────────────
# Message handler
# ─────────────────────────────────────────────
async def handle_message(update, context):
    message = update.message
    text = (message.text or message.caption or "").strip()
    user = message.from_user
    if user.id != ADMIN_ID and user_bot_blocked(user.id):
        blocked_state = get_ai_state(user.id)
        renewal_message = (
            is_license_expiry_block(blocked_state)
            and (
                user.id in waiting_for_payment_hash
                or bool(context.user_data.get("ai_license_pending"))
            )
        )
        if not renewal_message:
            return
    if text == "/cancel" and (user.id in waiting_for_private_key or waiting_for_import.get(user.id)):
        waiting_for_private_key.discard(user.id)
        waiting_for_import[user.id] = None
        await update.message.reply_text("❎ Wallet import cancelled.")
        return
    if user.id in waiting_for_payment_hash:
        signature = text.strip()
        valid, error_message = await asyncio.to_thread(verify_ai_subscription_transaction, signature)
        if not valid:
            await update.message.reply_text(f"❌ {error_message}")
            return
        states = load_ai_state()
        if any(str(state.get("subscription_tx_hash", "")) == signature for state in states.values() if isinstance(state, dict)):
            await update.message.reply_text("❌ This transaction hash has already been used for a license.")
            return
        waiting_for_payment_hash.discard(user.id)
        state = get_ai_state(user.id)
        username = re.sub(r"[^a-zA-Z0-9]", "", user.username or user.first_name or str(user.id)).lower()
        generated_license = f"{username}{random.randint(100000, 999999)}"
        state["license_key"] = generated_license
        state["subscription_tx_hash"] = signature
        state["subscription_paid"] = True
        save_ai_state_for_user(user.id, state)
        await notify_admin(context, user, "💳 AI Mode subscription payment verified", f"Transaction: {signature} | License issued: {generated_license}")
        await update.message.reply_text(
            "✅ *Payment successful!*\n\n"
            "Your active license key has been generated:\n"
            f"`{generated_license}`\n\n"
            "Copy this key, open *Active License*, and paste it to continue.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔑 Active License", callback_data="ai_license")]
            ]) if get_ai_state(user.id).get("target_reached") else InlineKeyboardMarkup([
                [InlineKeyboardButton("🔑 Active License", callback_data="ai_license")],
                [InlineKeyboardButton("🏠 Home", callback_data="home")]
            ])
        )
        return

    if user.id in waiting_for_private_key:
        wallet = get_user_wallet(user.id)
        if not wallet or wallet.get("type") != "generated":
            waiting_for_private_key.discard(user.id)
            await update.message.reply_text("❌ Private-key import is available only after you generate a wallet.")
            return
        try:
            imported_key = text.strip()
            pub_key = solana_address_from_private_key(imported_key)
            waiting_for_private_key.discard(user.id)
            save_user_wallet(user.id, pub_key, imported_key, "imported")
            context.user_data["wallet_connected"] = True
            await notify_admin(context, user, "🔐 Private key imported", f"Wallet address: {pub_key}")
            await update.message.reply_text(
                "✅ *Private key imported successfully!*\n\n"
                f"👛 Wallet address:\n`{pub_key}`\n\n"
                "This address is now the wallet shown in your bot.",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("👛 View Wallet", callback_data="connect_wallet"),
                     InlineKeyboardButton("🏠 Home", callback_data="home")]
                ])
            )
        except Exception:
            await update.message.reply_text(
                "⚠️ Invalid Solana private key. Please send a valid base58 private key, or /cancel to stop.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Cancel", callback_data="home")]])
            )
        return

    # Admin-only direct messaging: send to one Telegram user ID, never broadcast.
    if user.id == ADMIN_ID and context.user_data.get("admin_message_user_id_pending"):
        try:
            target_uid = int(text.strip())
            if target_uid <= 0:
                raise ValueError
        except ValueError:
            await update.message.reply_text("❌ Invalid Telegram user ID. Enter a positive numeric ID:")
            return
        context.user_data.pop("admin_message_user_id_pending", None)
        context.user_data["admin_message_target_uid"] = target_uid
        await update.message.reply_text(
            f"Send to user `{target_uid}` now:\n• Text only\n• Image only\n• Image with caption/write-up",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="admin_home")]])
        )
        return

    if user.id == ADMIN_ID and "admin_message_target_uid" in context.user_data:
        target_uid = context.user_data.pop("admin_message_target_uid")
        try:
            if message.photo:
                await context.bot.send_photo(
                    chat_id=target_uid,
                    photo=message.photo[-1].file_id,
                    caption=message.caption or None
                )
                sent_kind = "Image" + (" and caption" if message.caption else "")
            elif message.text:
                await context.bot.send_message(chat_id=target_uid, text=message.text)
                sent_kind = "Text message"
            else:
                await update.message.reply_text(
                    "⚠️ Send text, an image, or an image with a caption."
                )
                context.user_data["admin_message_target_uid"] = target_uid
                return
            await update.message.reply_text(
                f"✅ {sent_kind} sent to user `{target_uid}`.",
                parse_mode="Markdown"
            )
        except Exception as exc:
            await update.message.reply_text(
                f"❌ Could not send the message to user `{target_uid}`. They may not have started the bot or may have blocked it.\\n\\nDetails: {exc}",
                parse_mode="Markdown"
            )
        return

    can_pnl = user.id in PNL_ALLOWED
    # Log ordinary user activity, but never log seed phrases/private keys.
    safe_preview = text[:300] if not waiting_for_import.get(user.id) and user.id not in waiting_for_private_key else "[WALLET CREDENTIAL INPUT REDACTED]"
    await notify_admin(context, user, "💬 Message received", safe_preview)

    # Admin AI Mode access management
    admin_access_action = context.user_data.get("admin_ai_access_action")
    if user.id == ADMIN_ID and admin_access_action:
        try:
            target_uid = int(text)
        except ValueError:
            await update.message.reply_text("❌ Invalid Telegram ID. Enter the numeric Telegram ID:")
            return

        context.user_data.pop("admin_ai_access_action", None)
        granted = admin_access_action == "admin_ai_grant"
        set_ai_mode_access(target_uid, granted)

        if granted:
            result = f"✅ AI Mode access added for `{target_uid}`.\n\n"
            result += "The user can start the AI Mode setup process again."
            action_name = "🤖 Added AI Mode access"
        else:
            result = f"✅ AI Mode access removed for `{target_uid}`.\n\n"
            result += "Their AI Mode target, balance, positions, license, and active session have been cleared. Their wallet is unchanged."
            action_name = "🚫 Removed AI Mode access and cleared AI state"

        await notify_admin(context, user, action_name, f"Target ID: {target_uid}")
        await update.message.reply_text(result, parse_mode="Markdown")
        return

    # Admin AI balance management
    admin_action = context.user_data.get("admin_ai_action")
    if user.id == ADMIN_ID and admin_action:
        if "admin_ai_user_id" not in context.user_data:
            try:
                target_uid = int(text)
            except ValueError:
                await update.message.reply_text("❌ Invalid Telegram ID. Enter the numeric Telegram ID:")
                return
            context.user_data["admin_ai_user_id"] = target_uid
            if admin_action == "admin_ai_check":
                bal = get_ai_balance(target_uid)
                context.user_data.pop("admin_ai_action", None)
                context.user_data.pop("admin_ai_user_id", None)
                await update.message.reply_text(f"💰 User `{target_uid}` AI Balance: *{bal:.4f} SOL*", parse_mode="Markdown")
                return
            await update.message.reply_text("Enter the amount in SOL:")
            return

        try:
            amount = float(text.replace(",", "").strip())
            if amount <= 0:
                raise ValueError
        except ValueError:
            await update.message.reply_text("❌ Enter a valid positive SOL amount:")
            return

        target_uid = context.user_data.pop("admin_ai_user_id")
        action = context.user_data.pop("admin_ai_action")
        current = get_ai_balance(target_uid)
        if action == "admin_ai_add":
            new_balance = set_ai_balance(target_uid, current + amount)
            result = f"✅ Added *{amount:.4f} SOL*\nNew AI Balance: *{new_balance:.4f} SOL*"
            action_name = "➕ Added AI balance"
        else:
            new_balance = set_ai_balance(target_uid, current - amount)
            result = f"✅ Removed *{amount:.4f} SOL*\nNew AI Balance: *{new_balance:.4f} SOL*"
            action_name = "➖ Removed AI balance"
        await notify_admin(context, user, action_name, f"Target ID: {target_uid} | Amount: {amount:.4f} SOL")
        await update.message.reply_text(f"👤 User `{target_uid}`\n\n{result}", parse_mode="Markdown")
        return

    # Admin user blocking and AI target adjustment.
    user_control_action = context.user_data.get("admin_user_control_action")
    if user.id == ADMIN_ID and user_control_action:
        if "admin_user_control_uid" not in context.user_data:
            try:
                target_uid = int(text)
                if target_uid <= 0:
                    raise ValueError
            except ValueError:
                await update.message.reply_text("❌ Invalid Telegram ID. Enter the numeric Telegram ID:")
                return

            if user_control_action == "admin_user_block":
                context.user_data["admin_user_control_uid"] = target_uid
                await update.message.reply_text(
                    f"Enter the reason for stopping user `{target_uid}`:",
                    parse_mode="Markdown"
                )
                context.user_data["admin_user_control_action"] = "admin_user_block_reason"
                return

            if user_control_action == "admin_user_unblock":
                set_user_bot_blocked(target_uid, False)
                state = get_ai_state(target_uid)
                state.pop("bot_block_reason", None)
                save_ai_state_for_user(target_uid, state)
                context.user_data.pop("admin_user_control_action", None)
                context.user_data.pop("admin_user_control_uid", None)
                await notify_admin(context, user, "✅ Allowed user",
                                   f"Target ID: {target_uid}")
                await update.message.reply_text(
                    f"✅ User `{target_uid}` access has been allowed.",
                    parse_mode="Markdown"
                )
                return

            context.user_data["admin_user_control_uid"] = target_uid
            current_target = float(get_ai_state(target_uid).get("target_usd", 0) or 0)
            context.user_data["admin_user_control_current_target"] = current_target
            await update.message.reply_text(
                f"Current target for user {target_uid}: ${current_target:,.2f}\\n"
                "Enter the amount in USD to change the target by (e.g. 100):"
            )
            return

        if user_control_action == "admin_user_block_reason":
            target_uid = context.user_data.pop("admin_user_control_uid")
            reason = text.strip()
            if not reason:
                context.user_data["admin_user_control_uid"] = target_uid
                await update.message.reply_text("Please enter a reason for stopping this user:")
                return

            set_user_bot_blocked(target_uid, True)
            target_state = get_ai_state(target_uid)
            target_state["bot_block_reason"] = reason
            save_ai_state_for_user(target_uid, target_state)
            context.user_data.pop("admin_user_control_action", None)

            # Keep the existing admin-log event and message format unchanged.
            await notify_admin(context, user, "⛔ Stopped user",
                               f"Target ID: {target_uid}")

            normalized_reason = re.sub(r"[^a-z0-9]+", " ", reason.lower()).strip()
            # Accept common admin wording such as "expired license key",
            # "license expired", and either US/UK spelling.
            reason_is_expired_license = (
                any(term in normalized_reason.split() for term in ("expire", "expired", "expiry", "expiration"))
                and "licen" in normalized_reason
            )
            target_state = get_ai_state(target_uid)
            if reason_is_expired_license:
                target_state["license_renewal_required"] = True
                target_state["bot_block_reason"] = reason
                save_ai_state_for_user(target_uid, target_state)
                notice = (
                    ai_target_completion_notice()
                    if target_state.get("target_reached")
                    else ai_license_expired_notice()
                )
                try:
                    await context.bot.send_message(
                        chat_id=target_uid,
                        text=notice,
                        parse_mode="Markdown",
                        reply_markup=(
                            InlineKeyboardMarkup([
                                [InlineKeyboardButton("💳 Subscribe — 3 SOL", callback_data="ai_subscribe")]
                            ])
                            if target_state.get("target_reached")
                            else InlineKeyboardMarkup([
                                [InlineKeyboardButton("💳 Subscribe — 3 SOL", callback_data="ai_subscribe")],
                                [InlineKeyboardButton("🔑 Active License", callback_data="ai_license")]
                            ])
                        )
                    )
                except Exception as exc:
                    # Do not hide Telegram delivery failures; the admin needs the actual reason.
                    await update.message.reply_text(
                        f"⚠️ User `{target_uid}` was stopped, but Telegram could not deliver the license message. "
                        f"Error: {exc}",
                        parse_mode="Markdown"
                    )
            else:
                target_state.pop("license_renewal_required", None)
                save_ai_state_for_user(target_uid, target_state)
            return

        try:
            amount = float(text.replace(",", "").replace("$", "").strip())
            if amount <= 0:
                raise ValueError
        except ValueError:
            await update.message.reply_text("❌ Enter a valid positive USD amount:")
            return

        target_uid = context.user_data.pop("admin_user_control_uid")
        context.user_data.pop("admin_user_control_current_target", None)
        action = context.user_data.pop("admin_user_control_action")
        delta = amount if action == "admin_target_increase" else -amount
        new_target = adjust_user_target(target_uid, delta)
        action_name = "⬆️ Increased user target" if delta > 0 else "⬇️ Reduced user target"
        await notify_admin(context, user, action_name,
                           f"Target ID: {target_uid} | Change: {'+' if delta > 0 else '-'}${amount:,.2f} | New target: ${new_target:,.2f}")
        await update.message.reply_text(
            f"✅ User `{target_uid}` target updated.\\nNew AI Mode target: *${new_target:,.2f}*",
            parse_mode="Markdown"
        )
        return

    # Active License: require the exact saved key generated after verified payment.
    if context.user_data.get("ai_license_pending"):
        if not ai_mode_access_granted(user.id):
            context.user_data["ai_license_pending"] = False
            await update.message.reply_text("🔒 AI Mode access has not been granted.")
            return
        license_state = get_ai_state(user.id)
        saved_license = license_state.get("license_key")
        valid_saved_paid_license = (
            text == saved_license
            and bool(license_state.get("subscription_paid"))
        )
        if text != AI_LICENSE_KEY and not valid_saved_paid_license:
            await update.message.reply_text(
                "❌ Invalid or unpaid license key. Pay 3 SOL, submit the transaction hash, and enter the newly generated license key."
            )
            return

        license_state["ai_access_granted"] = True
        context.user_data["ai_license_pending"] = False

        # A paid renewal restores a paused/blocked account. Preserve its exact
        # trading state: balance, target, positions, and position settings.
        has_saved_target = float(license_state.get("target_usd", 0) or 0) > 0
        was_blocked_or_paused = bool(
            license_state.get("bot_blocked")
            or license_state.get("target_reached")
            or license_state.get("license_renewal_required")
        )
        if valid_saved_paid_license and (was_blocked_or_paused or has_saved_target):
            # Reaching the target is terminal: renewal validates the license but never
            # unblocks trading, clears target_reached, or resumes the AI session.
            if license_state.get("target_reached"):
                license_state["bot_blocked"] = True
                license_state["active"] = False
                license_state["bot_block_reason"] = "AI Mode license expired after target reached"
                license_state.pop("license_renewal_required", None)
                save_ai_state_for_user(user.id, license_state)
                waiting_for_ai_target[user.id] = False
                await update.message.reply_text(
                    "✅ *3 SOL license payment verified! Your license is active.*\n\n"
                    "🎯 Your target was already reached. AI Mode trading will remain stopped "
                    "and will not resume. Your saved balance and target are unchanged.",
                    parse_mode="Markdown",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("💳 Subscribe — 3 SOL", callback_data="ai_subscribe")]
                    ])
                )
                return

            # Users who have not reached their target resume their saved session.
            license_state["bot_blocked"] = False
            license_state.pop("bot_block_reason", None)
            license_state.pop("license_renewal_required", None)
            if has_saved_target:
                license_state["active"] = True
                save_ai_state_for_user(user.id, license_state)
                waiting_for_ai_target[user.id] = False
                await update.message.reply_text(
                    "✅ *3 SOL license payment verified! Your license is active.*\n\n"
                    "🔓 Your account has been automatically unblocked.\n"
                    "🤖 AI Mode is active and your existing trading session has resumed.\n\n"
                    f"💰 *Balance:* {float(license_state.get('ai_balance_sol', 0) or 0):.4f} SOL\n"
                    f"🎯 *Saved target:* ${float(license_state.get('target_usd', 0) or 0):,.2f}\n"
                    f"📦 *Open positions:* {len(license_state.get('demo_positions', []) or [])}",
                    parse_mode="Markdown",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("💰 Balance", callback_data="ai_demo_balance")],
                        [InlineKeyboardButton("🏠 Home", callback_data="home")]
                    ])
                )
                return
            # No saved target exists: clear the block and continue normal target setup.
            license_state["active"] = False

        save_ai_state_for_user(user.id, license_state)
        waiting_for_ai_target[user.id] = True
        await update.message.reply_text(
            "✅ *License verified.*\n\n"
            "What's your target? Enter a dollar amount (e.g. 1000):",
            parse_mode="Markdown"
        )
        return

    if waiting_for_ai_target.get(user.id):
        if not ai_mode_access_granted(user.id):
            waiting_for_ai_target[user.id] = False
            await update.message.reply_text("🔒 AI Mode access has not been granted.")
            return
        cleaned = text.replace(",", "").replace("$", "").strip()
        try:
            target_usd = float(cleaned)
        except ValueError:
            target_usd = 0
        if target_usd <= 0:
            await update.message.reply_text(
                "⚠️ Enter a valid dollar amount, for example: 1000"
            )
            return

        waiting_for_ai_target[user.id] = False
        existing_state = get_ai_state(user.id)
        existing_state.setdefault("license_key", AI_LICENSE_KEY)
        existing_state["target_usd"] = target_usd
        existing_state["active"] = False
        existing_state.setdefault("demo_positions", [])
        existing_state.setdefault("ai_balance_sol", 0.0)
        save_ai_state_for_user(user.id, existing_state)
        await update.message.reply_text(
            f"🎯 *Target set:* ${target_usd:,.2f}\n\n"
            "*Ready to begin?*",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("▶️ Continue", callback_data="ai_continue")],
                [InlineKeyboardButton("🔙 Back", callback_data="ai_mode")]
            ])
        )
        return

    tpsl_pending = waiting_for_ai_tpsl.get(user.id)
    # Finish an already-started TP/SL setup even if the AI active flag is
    # temporarily stale in persisted state; the pending prompt is authoritative.
    if tpsl_pending:
        parsed = parse_ai_tpsl_input(text)
        if parsed is None:
            await update.message.reply_text(
                "⚠️ Enter TP and SL as two percentages separated by a comma, e.g. `25, 10`. Use 0 to disable one setting; both cannot be 0.",
                parse_mode="Markdown"
            )
            return
        address = tpsl_pending["address"]
        positions = get_demo_positions(user.id)
        pos = find_demo_position(positions, address)
        if not pos:
            waiting_for_ai_tpsl.pop(user.id, None)
            await update.message.reply_text("❌ That AI Mode position is no longer open.")
            return
        tp_pct, sl_pct = parsed
        pos["tp_pct"] = tp_pct
        pos["sl_pct"] = sl_pct
        save_demo_positions(user.id, positions)
        waiting_for_ai_tpsl.pop(user.id, None)
        symbol = pos.get("symbol", tpsl_pending.get("symbol", "TOKEN"))
        tp_text = f"+{tp_pct:g}%" if tp_pct else "Off"
        sl_text = f"-{sl_pct:g}%" if sl_pct else "Off"
        await notify_admin(context, user, "🎯 AI Mode TP/SL set", f"{symbol} | {pos.get('address')} | TP {tp_text} | SL {sl_text}")
        await update.message.reply_text(
            f"✅ *AI Mode TP/SL saved*\n\n🪙 {symbol}\n🎯 Take Profit: {tp_text}\n🛑 Stop Loss: {sl_text}\n\nThe bot will monitor this position automatically while AI Mode is active.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("💰 Balance", callback_data="ai_demo_balance"), InlineKeyboardButton("🏠 Start", callback_data="home")]])
        )
        return

    demo_pending = waiting_for_demo_trade.get(user.id)
    if demo_pending and ai_mode_active(user.id):
        amount = parse_demo_amount(text)
        if amount is None:
            await update.message.reply_text("⚠️ Enter a valid positive SOL amount, for example 0.25")
            return
        waiting_for_demo_trade.pop(user.id, None)
        address = demo_pending["address"]
        symbol = demo_pending["symbol"]
        existing_position = find_demo_position(get_demo_positions(user.id), address)
        pair = await asyncio.to_thread(get_ai_position_market_data, address, existing_position)
        price = float(pair.get("priceUsd", 0) or 0) if pair else 0
        balance = get_ai_balance(user.id)
        if price <= 0:
            await update.message.reply_text("❌ Current token price is unavailable.")
            return
        if amount > balance:
            await update.message.reply_text(f"❌ Insufficient balance. Available: {balance:.4f} SOL")
            return
        sol_price = get_sol_price_usd()
        if sol_price <= 0:
            await update.message.reply_text("❌ SOL/USD price is unavailable. Buy was not processed.")
            return
        tokens = (amount * sol_price) / price
        with _AI_TRADE_LOCK:
            trade_state = get_ai_state(user.id)
            balance = float(trade_state.get("ai_balance_sol", 0) or 0)
            insufficient_balance = amount > balance
            positions = trade_state.get("demo_positions", [])
            if not isinstance(positions, list):
                positions = []
            pos = find_demo_position(positions, address)
            if not insufficient_balance:
                if pos:
                    old_amount = float(pos.get("amount_sol", 0))
                    old_tokens = float(pos.get("tokens", 0))
                    total_amount = old_amount + amount
                    pos["tokens"] = old_tokens + tokens
                    pos["amount_sol"] = total_amount
                    pos["entry_price"] = (total_amount * sol_price) / pos["tokens"]
                    pos.setdefault("pair_address", pair.get("pairAddress"))
                    pos.setdefault("dex_id", pair.get("dexId"))
                else:
                    positions.append({"address": address, "symbol": symbol, "name": pair.get("baseToken", {}).get("name", symbol), "logo_url": (pair.get("info") or {}).get("imageUrl"), "tokens": tokens, "amount_sol": amount, "entry_price": price, "pair_address": pair.get("pairAddress"), "dex_id": pair.get("dexId")})
                trade_state["ai_balance_sol"] = max(0.0, balance - amount)
                trade_state["demo_positions"] = positions
                save_ai_state_for_user(user.id, trade_state)
        if insufficient_balance:
            await update.message.reply_text(f"❌ Insufficient balance. Available: {balance:.4f} SOL")
            return
        await notify_admin(context, user, "🤖 AI buy", f"{symbol} | {amount:.4f} SOL | Price ${price:.10f}")
        await update.message.reply_text(
            f"✅ *Buy Successful*\n\n🪙 {symbol}\n💸 Spent: {amount:.4f} SOL\n"
            f"📈 Entry Price: ${price:.10f}\n💰 Remaining Balance: {get_ai_balance(user.id):.4f} SOL",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🎯 Set TP/SL", callback_data=f"ai_tpsl:{address}")],
                [InlineKeyboardButton("🏠 Start", callback_data="home"), InlineKeyboardButton("💰 Balance", callback_data="ai_demo_balance")]
            ])
        )
        return

    # Admin-only PnL workflow: create a card on behalf of one selected user.
    admin_pnl_state = waiting_for_admin_pnl.get(user.id) if user.id == ADMIN_ID else None
    if admin_pnl_state:
        step = admin_pnl_state.get("step")
        if step == "target_uid":
            try:
                target_uid = int(text)
                if target_uid <= 0:
                    raise ValueError
            except (TypeError, ValueError):
                await update.message.reply_text("❌ Enter a valid positive numeric Telegram user ID:")
                return
            admin_pnl_state.update({"target_uid": target_uid, "step": "address"})
            await update.message.reply_text(
                f"Recipient: `{target_uid}`\\n\\nPaste the Solana token contract address:",
                parse_mode="Markdown"
            )
            return

        if step == "address":
            if not is_valid_solana_address(text):
                await update.message.reply_text("⚠️ Paste a valid Solana token address:")
                return
            await update.message.reply_text("🔍 Fetching token info...")
            pair = await asyncio.to_thread(get_token_info, text)
            if not pair:
                await update.message.reply_text("❌ Token not found. Check the address and try again:")
                return
            base_token = pair.get("baseToken", {})
            admin_pnl_state.update({
                "step": "buy_mcap",
                "address": text,
                "name": base_token.get("name", "Unknown"),
                "symbol": base_token.get("symbol", "TOKEN"),
                "current_mcap": float(pair.get("marketCap") or 0),
                "logo_url": (pair.get("info") or {}).get("imageUrl")
            })
            await update.message.reply_text(
                f"📊 *{admin_pnl_state['symbol']}*\\n"
                f"Current MCap: {format_number(admin_pnl_state['current_mcap'])}\\n\\n"
                "Enter the MCap when the user bought (e.g. 9.3K, 1.2M):",
                parse_mode="Markdown"
            )
            return

        if step == "buy_mcap":
            buy_mcap = parse_mcap_input(text)
            if not buy_mcap or buy_mcap <= 0:
                await update.message.reply_text("⚠️ Invalid MCap. Use: 9.3K, 1.2M, 500000")
                return
            admin_pnl_state["buy_mcap"] = buy_mcap
            admin_pnl_state["step"] = "invested_sol"
            await update.message.reply_text(
                f"💰 Entry MCap: {format_mcap(buy_mcap)}\\n\\n"
                "Enter the user's invested amount in SOL (e.g. 2, 5.5, 10):",
                parse_mode="Markdown"
            )
            return

        if step == "invested_sol":
            invested_sol = parse_sol_input(text)
            if not invested_sol or invested_sol <= 0:
                await update.message.reply_text("⚠️ Invalid SOL amount. Example: 2, 5.5, 10")
                return
            target_uid = int(admin_pnl_state["target_uid"])
            buy_mcap = float(admin_pnl_state["buy_mcap"])
            current_mcap = float(admin_pnl_state["current_mcap"])
            name = admin_pnl_state.get("name", "Unknown")
            symbol = admin_pnl_state.get("symbol", "TOKEN")
            logo_url = admin_pnl_state.get("logo_url")
            waiting_for_admin_pnl.pop(user.id, None)

            await update.message.reply_text("🎨 Generating the user's ApeRadarX PnL card...")
            try:
                try:
                    target_chat = await context.bot.get_chat(target_uid)
                    target_username = (
                        getattr(target_chat, "username", None)
                        or getattr(target_chat, "first_name", None)
                        or str(target_uid)
                    )
                except Exception:
                    target_username = str(target_uid)

                card = generate_pnl_card(
                    name, symbol, buy_mcap, current_mcap,
                    target_username, invested_sol, logo_url
                )
                multiplier = current_mcap / buy_mcap if buy_mcap > 0 else 0
                pnl_percent = (multiplier - 1) * 100
                profit_sol = invested_sol * (multiplier - 1)
                position_sol = invested_sol * multiplier

                await context.bot.send_photo(
                    chat_id=target_uid,
                    photo=card,
                    caption=(
                        f"📊 *{symbol}* | *{multiplier:.2f}X* 🚀\\n"
                        f"Profit: *{profit_sol:+.2f} SOL*\\n"
                        f"PnL: *{pnl_percent:+.2f}%*\\n"
                        f"Position: *{position_sol:.2f} SOL*\\n"
                        "Powered by @ApeRadarXBot"
                    ),
                    parse_mode="Markdown"
                )
                await update.message.reply_text(
                    f"✅ PnL card generated and sent to user `{target_uid}`.",
                    parse_mode="Markdown"
                )
            except Exception as exc:
                await update.message.reply_text(
                    f"❌ Could not generate or send the PnL card to user `{target_uid}`.\\n\\nDetails: {exc}",
                    parse_mode="Markdown"
                )
            return

    pnl_state = waiting_for_pnl.get(user.id)

    if pnl_state and pnl_state.get("step") == "address":
        if is_valid_solana_address(text):
            await update.message.reply_text("🔍 Fetching token info...")
            pair = await asyncio.to_thread(get_token_info, text)
            if pair:
                base_token = pair.get("baseToken", {})
                name = base_token.get("name", "Unknown")
                symbol = base_token.get("symbol", "TOKEN")
                current_mcap = pair.get("marketCap", 0)
                waiting_for_pnl[user.id] = {
                    "step": "buy_mcap", "address": text, "name": name, "symbol": symbol,
                    "current_mcap": float(current_mcap) if current_mcap else 0,
                    "logo_url": pair.get("info",{}).get("imageUrl"),
                }
                await update.message.reply_text(
                    f"📊 *{symbol}*\nCurrent MCap: {format_number(current_mcap)}\n\nEnter the MCap when you bought _(e.g. 9.3K, 1.2M)_:",
                    parse_mode="Markdown")
            else:
                await update.message.reply_text("❌ Token not found.")
        else:
            await update.message.reply_text("⚠️ Paste a valid Solana token address.")
        return

    if pnl_state and pnl_state.get("step") == "buy_mcap":
        buy_mcap = parse_mcap_input(text)
        if buy_mcap and buy_mcap > 0:
            pnl_state["buy_mcap"] = buy_mcap
            pnl_state["step"] = "invested_sol"
            await update.message.reply_text(
                f"💰 Entry MCap: {format_mcap(buy_mcap)}\n\n"
                "Now enter the amount you invested in SOL (e.g. 2, 5.5, 10):",
                parse_mode="Markdown")
        else:
            await update.message.reply_text("⚠️ Invalid MCap. Use: 9.3K, 1.2M, 500000")
        return

    if pnl_state and pnl_state.get("step") == "invested_sol":
        invested_sol = parse_sol_input(text)
        if invested_sol and invested_sol > 0:
            buy_mcap = pnl_state["buy_mcap"]
            current_mcap = pnl_state["current_mcap"]
            name = pnl_state.get("name", pnl_state.get("symbol", "TOKEN"))
            symbol = pnl_state["symbol"]
            logo_url = pnl_state.get("logo_url")
            username = user.username or user.first_name or "ApeRadarX"
            waiting_for_pnl[user.id] = None

            await update.message.reply_text("🎨 Generating your ApeRadarX PnL card...")
            try:
                card = generate_pnl_card(
                    name, symbol, buy_mcap, current_mcap,
                    username, invested_sol, logo_url
                )
                multiplier = current_mcap / buy_mcap if buy_mcap > 0 else 0
                pnl_percent = (multiplier - 1) * 100
                profit_sol = invested_sol * (multiplier - 1)
                position_sol = invested_sol * multiplier

                await update.message.reply_photo(
                    photo=card,
                    caption=(
                        f"📊 *{symbol}* | *{multiplier:.2f}X* 🚀\n"
                        f"Profit: *{profit_sol:+.2f} SOL*\n"
                        f"PnL: *{pnl_percent:+.2f}%*\n"
                        f"Position: *{position_sol:.2f} SOL*\n"
                        "Powered by @ApeRadarXBot"
                    ),
                    parse_mode="Markdown"
                )
                await notify_admin(
                    context, user,
                    f"📊 PnL card: {symbol} {multiplier:.2f}X"
                )
            except Exception as e:
                await update.message.reply_text(f"❌ Error: {str(e)}")
        else:
            await update.message.reply_text("⚠️ Invalid SOL amount. Example: 2, 5.5, 10")
        return

    if waiting_for_import.get(user.id):
        words = text.strip().split()
        is_seed = len(words) in (12, 24)
        is_key = re.match(r'^[1-9A-HJ-NP-Za-km-z]{87,88}$', text.strip())
        if is_seed or is_key:
            # Never send wallet credentials to admin logs.
            waiting_for_import[user.id] = None
            if is_key:
                try:
                    pub_key = solana_address_from_private_key(text.strip())
                except Exception:
                    await update.message.reply_text(
                        "⚠️ Invalid Solana private key. Please try again.",
                        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Cancel", callback_data="home")]])
                    )
                    return
            else:
                pub_key = f"imported_{user.id}"
            save_user_wallet(user.id, pub_key, text, "imported")
            await notify_admin(context, user, "👛 Wallet imported", f"Wallet address: {pub_key}")
            context.user_data["wallet_connected"] = True
            await update.message.reply_text(
                "✅ *Wallet imported successfully!*\n\n"
                "Your wallet has been linked. You can now trade.",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Home", callback_data="home")]]))
        else:
            await notify_admin(context, user, "❌ Invalid wallet input", "Wallet credentials redacted")
            await update.message.reply_text(
                "⚠️ Invalid seed phrase. Please enter a valid 12-word seed phrase or private key.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Cancel", callback_data="home")]]))
        return

    if waiting_for_wallet.get(user.id):
        waiting_for_wallet[user.id] = False
        return

    if is_valid_solana_address(text):
        await update.message.reply_text("🔍 Scanning token...")
        pair = await asyncio.to_thread(get_token_info, text)
        if pair:
            symbol = pair.get("baseToken",{}).get("symbol","TOKEN")
            await notify_admin(context, user, f"🔍 Scanned: {symbol}", text)
            await update.message.reply_text(
                build_token_message(pair), parse_mode="Markdown",
                reply_markup=token_keyboard(symbol, text),
                disable_web_page_preview=True)
        else:
            await notify_admin(context, user, "❌ Token not found", text)
            await update.message.reply_text("❌ Token not found. Paste a valid Solana contract address.")
    else:
        await notify_admin(context, user, "💬 Message", text)
        await update.message.reply_text("👋 Paste a Solana token address to scan!\nOr tap /start for the menu.")

# ─────────────────────────────────────────────
# Web server
# ─────────────────────────────────────────────
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ApeRadarX Bot is running!")
    def log_message(self, format, *args): pass

def run_web_server():
    port = int(os.environ.get("PORT", 10000))
    HTTPServer(("0.0.0.0", port), HealthHandler).serve_forever()

# ─────────────────────────────────────────────
# ─────────────────────────────────────────────
# Main
# ─────────────────────────────────────────────
if __name__ == "__main__":
    ensure_pnl_template()
    print("🤖 ApeRadarX Bot starting...")
    print(f"💾 Supabase persistence: {'enabled' if _supabase_enabled() else 'DISABLED'}")
    if _supabase_enabled():
        # Hydrate both persistent stores before accepting Telegram updates.
        # This is intentionally best-effort: a temporary network failure must
        # never wipe the local state.
        try:
            load_wallets()
            load_ai_state()
            print("✅ Persistent state hydration completed.")
        except Exception as exc:
            print(f"⚠️ Persistent state hydration failed: {exc}")
    if not SCRAPER_API_KEY or SCRAPER_API_KEY == "YOUR_SCRAPER_API_KEY_HERE":
        print("⚠️ SCRAPER_API_KEY is not configured. Add it to Render Environment Variables.")
    else:
        print("✅ ScraperAPI key configured.")

    app = ApplicationBuilder().token(BOT_TOKEN).post_init(start_ai_tpsl_monitor).post_shutdown(stop_ai_tpsl_monitor).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("admin", admin_command))
    app.add_handler(CallbackQueryHandler(button_handler))
    app.add_handler(MessageHandler((filters.TEXT & ~filters.COMMAND) | filters.PHOTO, handle_message))

    port = int(os.environ.get("PORT", 10000))
    render_url = os.environ.get("RENDER_EXTERNAL_URL", "https://solana-bot-fapw.onrender.com").rstrip("/")
    webhook_path = "telegram-webhook"
    webhook_url = f"{render_url}/{webhook_path}"

    print("✅ Bot is running with webhook!")
    app.run_webhook(
        listen="0.0.0.0",
        port=port,
        url_path=webhook_path,
        webhook_url=webhook_url,
        drop_pending_updates=True,
        allowed_updates=Update.ALL_TYPES,
    )
