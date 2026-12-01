"""
web_sync.py — AVIRANKORA Telegram bot ↔ web platform payment sync.

The bot keeps SQLite as its Telegram-state / access-gate store, and treats the
web platform as the money-truth authority through two narrow HTTP surfaces:
  1. BHARATPE_RELAY_URL  — settlement check ("is this UTR a real settled tx
                           of ₹X?"), Vercel Mumbai egress (BharatPe geo-blocked
                           from Render's non-Indian IPs).
  2. WEB_API_BASE_URL    — /api/bot/* routes: global UTR claim, claim-token
                           lookup + redemption, settings snapshot.

Only safe secrets live here: BHARATPE_RELAY_SECRET (proxy-only) and
WEB_API_KEY (scoped per-app key). The BharatPe session token and the Supabase
service key NEVER enter the bot.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time

import httpx

logger = logging.getLogger(__name__)

RELAY_URL = os.environ.get("BHARATPE_RELAY_URL", "").strip()
RELAY_SECRET = os.environ.get("BHARATPE_RELAY_SECRET", "").strip()
WEB_BASE = os.environ.get("WEB_API_BASE_URL", "").rstrip("/").strip()
WEB_KEY = os.environ.get("WEB_API_KEY", "").strip()

SUCCESS_STATUSES = {"SUCCESS", "COMPLETED", "PAID"}

# In-process relay budget: Render egress == one IP; the relay rate-limits by
# IP (60/min) and each call burns the shared BharatPe session's budget. Keep
# this bot well under that: ~10 relay calls/min + a 45s cache of the result.
_RELAY_BUDGET = 10
_RELAY_WINDOW = 60.0
_RELAY_CACHE_TTL = 45.0

_relay_hits: list[float] = []
_relay_cache: dict[str, tuple[float, dict]] = {}

# One shared httpx client (connection reuse) + a lock so concurrent bot
# updates await a single in-flight relay fetch instead of stampeding it.
_client: httpx.AsyncClient | None = None
_client_lock = asyncio.Lock()
_inflight_tx: asyncio.Future | None = None


async def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(
            timeout=httpx.Timeout(25.0),
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )
    return _client


def is_configured() -> bool:
    """True when the relay + web API are wired (auto-verify active)."""
    return bool(RELAY_URL and RELAY_SECRET) and bool(WEB_BASE and WEB_KEY)


# ---------------------------------------------------------------------------
# Relay (settlement check)
# ---------------------------------------------------------------------------
def _throttle_relay() -> bool:
    now = time.monotonic()
    # Drop hits outside the window.
    _relay_hits[:] = [t for t in _relay_hits if now - t < _RELAY_WINDOW]
    if len(_relay_hits) >= _RELAY_BUDGET:
        return False
    _relay_hits.append(now)
    return True


async def _relay_transactions(force: bool = False) -> dict:
    """Fresh transaction list from the relay, cached 45s."""
    if not force:
        hit = _relay_cache.get("tx")
        if hit and time.monotonic() - hit[0] < _RELAY_CACHE_TTL:
            return hit[1]

    if not _throttle_relay():
        return {"ok": False, "transactions": [], "tokenExpired": False,
                "error": "relay_budget"}

    global _inflight_tx
    try:
        # Dedupe concurrent misses: whoever is already fetching is awaited.
        if _inflight_tx is not None and not _inflight_tx.done():
            return await asyncio.shield(_inflight_tx)
        _inflight_tx = asyncio.ensure_future(_relay_post())
        try:
            data = await _inflight_tx
        finally:
            _inflight_tx = None
        if data.get("ok"):
            _relay_cache["tx"] = (time.monotonic(), data)
        return data
    except Exception as e:  # noqa: BLE001 — capture any network failure
        logger.warning("relay call failed: %s", type(e).__name__)
        return {"ok": False, "transactions": [], "tokenExpired": False,
                "error": "relay_unreachable"}


async def _relay_post() -> dict:
    client = await _get_client()
    resp = await client.post(
        RELAY_URL,
        headers={"Authorization": f"Bearer {RELAY_SECRET}"},
        json={},
    )
    try:
        return resp.json()
    except Exception:  # noqa: BLE001
        return {"ok": False, "transactions": [], "tokenExpired": False,
                "error": "bad_relay_response"}


def _extract_utr(tx: dict) -> str:
    return str(tx.get("bankReferenceNo") or tx.get("utr") or tx.get("transactionId") or "").strip()


def _is_success(tx: dict) -> bool:
    return str(tx.get("status") or "").upper() in SUCCESS_STATUSES


def _tx_ms(value) -> int | None:
    if value in (None, ""):
        return None
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    if n <= 0:
        return None
    return n * 1000 if n < 1e12 else n  # seconds vs ms


# A real buyer pays at T, then takes + sends the screenshot at T+30s..T+5min.
# Requiring ts >= created-15s would reject nearly every legit payment. Use a
# generous 10-minute lower bound (anti-replay against OLD screenshots) plus a
# 60s future-skew cap. The relay emits epoch ms.
RELAY_WINDOW_MS = 600_000  # 10 minutes


def _is_within_window(tx: dict, created_ms: int) -> bool:
    ts = _tx_ms(tx.get("paymentTimestamp") or tx.get("createdAt"))
    if ts is None:
        return False  # fail closed
    return ts >= (created_ms - RELAY_WINDOW_MS) and ts <= (int(time.time() * 1000) + 60_000)


def _find_transaction(transactions: list, utr: str, expected_amount: int) -> dict | None:
    """Port of web bharatpe.ts findTransactionByUtr (Rule B): exact UTR + exact
    amount ±0.005. Keeps matching semantics byte-identical to the web."""
    for item in transactions:
        tx = item if isinstance(item, dict) else {}
        if _extract_utr(tx) != utr:
            continue
        if not _is_success(tx):
            continue
        try:
            settled = float(tx.get("amount") or 0)
        except (TypeError, ValueError):
            continue
        if abs(settled - float(expected_amount)) < 0.005:
            return tx
    return None


async def verify_utr_via_relay(utr: str, expected_amount: int, order_created_ms: int) -> dict:
    """Return {verified, settled_amount, reason, token_expired} for a UTR."""
    if not RELAY_URL or not RELAY_SECRET:
        return {"verified": False, "settled_amount": None,
                "reason": "relay_not_configured", "token_expired": False}

    result = await _relay_transactions()
    if not result.get("ok"):
        if result.get("tokenExpired"):
            return {"verified": False, "settled_amount": None,
                    "reason": "relay_token_expired", "token_expired": True}
        if result.get("error") == "relay_budget":
            return {"verified": False, "settled_amount": None,
                    "reason": "relay_budget", "token_expired": False}
        return {"verified": False, "settled_amount": None,
                "reason": "relay_unavailable", "token_expired": False}

    tx = _find_transaction(result.get("transactions") or [], utr, expected_amount)
    if not tx:
        return {"verified": False, "settled_amount": None,
                "reason": "no_settled_match", "token_expired": False}
    if not _is_within_window(tx, order_created_ms):
        return {"verified": False, "settled_amount": float(tx.get("amount") or 0),
                "reason": "stale_transaction", "token_expired": False}
    return {"verified": True,
            "settled_amount": float(tx.get("amount") or 0),
            "reason": "ok", "token_expired": False}


# ---------------------------------------------------------------------------
# Web API (global UTR claim + claim-token redemption + settings)
# ---------------------------------------------------------------------------
async def _web_headers() -> dict:
    return {"Authorization": f"Bearer {WEB_KEY}", "Content-Type": "application/json"}


async def claim_global_utr(utr: str, amount_paid: int, telegram_user_id: int,
                           telegram_username: str | None = None,
                           order_ref: str | None = None,
                           coupon_code: str | None = None) -> tuple[bool, str, str]:
    """Atomically claim a UTR in the GLOBAL used_utrs lock. Returns
    (ok, error_or_claim_token, claim_token). error may be 'duplicate_utr'."""
    if not WEB_BASE or not WEB_KEY:
        return False, "web_not_configured", ""
    try:
        client = await _get_client()
        resp = await client.post(
            f"{WEB_BASE}/api/bot/payments/claim",
            headers=await _web_headers(),
            json={
                "utr": utr,
                "amount_paid": amount_paid,
                "telegram_user_id": telegram_user_id,
                "telegram_username": telegram_username,
                "order_ref": order_ref,
                "coupon_code": coupon_code,
            },
        )
        data = resp.json()
        if resp.status_code == 409:
            return False, "duplicate_utr", ""
        if resp.status_code == 200 and data.get("ok"):
            return True, "", str(data.get("claim_token") or "")
        logger.warning("claim failed: status=%s body=%s", resp.status_code,
                       str(data)[:200])
        return False, "claim_failed", ""
    except Exception as e:  # noqa: BLE001
        logger.warning("claim error: %s", type(e).__name__)
        return False, "claim_error", ""


import re as _re

_CLAIM_RE = _re.compile(r"^[A-Za-z0-9_\-]{1,160}$")


async def fetch_claim(claim_token: str) -> dict:
    """Resolve a web claim_token for /start vip_<token> redemption."""
    if not WEB_BASE or not WEB_KEY:
        return {"ok": False, "error": "web_not_configured"}
    # Charset guard: attacker-influenced input cannot shift the request onto
    # other same-origin /api/bot/* paths (SEC-F3).
    if not _CLAIM_RE.match(claim_token or ""):
        return {"ok": False, "error": "invalid_token"}
    try:
        client = await _get_client()
        resp = await client.get(
            f"{WEB_BASE}/api/bot/claims/{claim_token}",
            headers=await _web_headers(),
        )
        return resp.json()
    except Exception as e:  # noqa: BLE001
        logger.warning("fetch_claim error: %s", type(e).__name__)
        return {"ok": False, "error": "claim_lookup_error"}


async def redeem_claim(claim_token: str, telegram_user_id: int,
                       telegram_username: str | None = None) -> dict:
    """Bind a claim_token to this Telegram user. 409 = already claimed."""
    if not WEB_BASE or not WEB_KEY:
        return {"ok": False, "error": "web_not_configured"}
    try:
        client = await _get_client()
        resp = await client.post(
            f"{WEB_BASE}/api/bot/claims/redeem",
            headers=await _web_headers(),
            json={
                "claim_token": claim_token,
                "telegram_user_id": telegram_user_id,
                "telegram_username": telegram_username,
            },
        )
        data = resp.json()
        if resp.status_code == 409:
            return {"ok": False, "error": "already_claimed_by_another_user"}
        return data
    except Exception as e:  # noqa: BLE001
        logger.warning("redeem error: %s", type(e).__name__)
        return {"ok": False, "error": "redeem_error"}


async def push_config(version: int, payload: dict) -> dict:
    """Push a monotonic config snapshot to the web cloud mirror."""
    if not WEB_BASE or not WEB_KEY:
        return {"ok": False, "error": "web_not_configured"}
    try:
        client = await _get_client()
        resp = await client.post(
            f"{WEB_BASE}/api/bot/config",
            headers=await _web_headers(),
            json={"version": int(version), "payload": payload},
        )
        data = resp.json()
        if resp.status_code == 200 and data.get("ok"):
            return data
        logger.warning("push_config failed: status=%s body=%s", resp.status_code, str(data)[:160])
        return {"ok": False, "error": str(data.get("error") or "push_failed")}
    except Exception as e:  # noqa: BLE001
        logger.warning("push_config error: %s", type(e).__name__)
        return {"ok": False, "error": "push_error"}


async def fetch_config() -> dict:
    """Fetch the latest config snapshot + version from the web cloud mirror."""
    if not WEB_BASE or not WEB_KEY:
        return {"ok": False, "error": "web_not_configured"}
    try:
        client = await _get_client()
        resp = await client.get(
            f"{WEB_BASE}/api/bot/config",
            headers={"Authorization": f"Bearer {WEB_KEY}"},
            timeout=min(client.timeout.read, 8.0) if getattr(client, "timeout", None) else 8.0,
        )
        data = resp.json()
        if resp.status_code == 200 and data.get("ok"):
            return data
        logger.warning("fetch_config failed: status=%s body=%s", resp.status_code, str(data)[:160])
        return {"ok": False, "error": str(data.get("error") or "fetch_failed")}
    except Exception as e:  # noqa: BLE001
        logger.warning("fetch_config error: %s", type(e).__name__)
        return {"ok": False, "error": "fetch_error"}


async def create_manual_claim(telegram_user_id: int, amount: int | None = None) -> dict:
    """Owner-assisted MANUAL claim token (troubleshooting). Mints ONE new
    verified_payments row on the web; never touches existing payment rows."""
    if not WEB_BASE or not WEB_KEY:
        return {"ok": False, "error": "web_not_configured"}
    try:
        client = await _get_client()
        resp = await client.post(
            f"{WEB_BASE}/api/bot/manual-claim",
            headers=await _web_headers(),
            json={"telegram_user_id": int(telegram_user_id), "amount": amount},
        )
        data = resp.json()
        if resp.status_code == 200 and data.get("ok"):
            return data
        logger.warning("manual claim mint failed: status=%s body=%s", resp.status_code, str(data)[:160])
        return {"ok": False, "error": str(data.get("error") or "mint_failed")}
    except Exception as e:  # noqa: BLE001
        logger.warning("manual claim mint error: %s", type(e).__name__)
        return {"ok": False, "error": "mint_error"}


async def fetch_support_tickets(since_id: int = 0) -> dict:
    """Open support queries (from the website payment page) for the owner."""
    if not WEB_BASE or not WEB_KEY:
        return {"ok": False, "error": "web_not_configured", "tickets": []}
    try:
        client = await _get_client()
        resp = await client.get(
            f"{WEB_BASE}/api/bot/support-tickets?since={int(since_id)}",
            headers={"Authorization": f"Bearer {WEB_KEY}"},
            timeout=15.0,
        )
        data = resp.json()
        if resp.status_code == 200 and data.get("ok"):
            return data
        logger.warning("fetch_support_tickets failed: status=%s body=%s", resp.status_code, str(data)[:160])
        return {"ok": False, "error": "fetch_failed", "tickets": []}
    except Exception as e:  # noqa: BLE001
        logger.warning("fetch_support_tickets error: %s", type(e).__name__)
        return {"ok": False, "error": "fetch_error", "tickets": []}


async def mark_support_ticket(ticket_id: int, status: str = "notified") -> bool:
    """Mark a support ticket notified/resolved after forwarding it."""
    if not WEB_BASE or not WEB_KEY:
        return False
    try:
        client = await _get_client()
        resp = await client.post(
            f"{WEB_BASE}/api/bot/support-tickets",
            headers=await _web_headers(),
            json={"id": int(ticket_id), "status": status},
        )
        data = resp.json()
        return resp.status_code == 200 and bool(data.get("ok"))
    except Exception as e:  # noqa: BLE001
        logger.warning("mark_support_ticket error: %s", type(e).__name__)
        return False


async def fetch_app_settings() -> dict:
    """Public display settings from the web (price/features/seats). Cached 5m."""
    if not WEB_BASE or not WEB_KEY:
        return {"ok": False, "error": "web_not_configured"}
    hit = _relay_cache.get("settings")
    if hit and time.monotonic() - hit[0] < 300:
        return hit[1]
    try:
        client = await _get_client()
        resp = await client.get(
            f"{WEB_BASE}/api/bot/settings",
            headers={"Authorization": f"Bearer {WEB_KEY}"},
        )
        data = resp.json()
        _relay_cache["settings"] = (time.monotonic(), data)
        return data
    except Exception as e:  # noqa: BLE001
        logger.warning("settings fetch error: %s", type(e).__name__)
        return {"ok": False, "error": "settings_error"}


def mask(value: str | None) -> str:
    """Redact a UTR / token for logs: keep first 4 and last 4 chars."""
    if not value:
        return ""
    if len(value) <= 8:
        return "****"
    return f"{value[:4]}…{value[-4:]}"