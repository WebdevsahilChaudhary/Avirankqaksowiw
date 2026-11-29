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

    try:
        timeout = httpx.Timeout(25.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(
                RELAY_URL,
                headers={"Authorization": f"Bearer {RELAY_SECRET}"},
                json={},
            )
            data = resp.json()
        _relay_cache["tx"] = (time.monotonic(), data)
        return data
    except Exception as e:  # noqa: BLE001 — capture any network failure
        logger.warning("relay call failed: %s", type(e).__name__)
        return {"ok": False, "transactions": [], "tokenExpired": False,
                "error": "relay_unreachable"}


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


def _is_within_window(tx: dict, created_ms: int) -> bool:
    ts = _tx_ms(tx.get("paymentTimestamp") or tx.get("createdAt"))
    if ts is None:
        return False  # fail closed
    # tx happened at-or-after order creation − 15s; allow small clock skew.
    return ts >= (created_ms - 15_000) and ts <= (int(time.time() * 1000) + 60_000)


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
        timeout = httpx.Timeout(20.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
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


async def fetch_claim(claim_token: str) -> dict:
    """Resolve a web claim_token for /start vip_<token> redemption."""
    if not WEB_BASE or not WEB_KEY:
        return {"ok": False, "error": "web_not_configured"}
    try:
        timeout = httpx.Timeout(20.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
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
        timeout = httpx.Timeout(20.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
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


async def fetch_app_settings() -> dict:
    """Public display settings from the web (price/features/seats). Cached 5m."""
    if not WEB_BASE or not WEB_KEY:
        return {"ok": False, "error": "web_not_configured"}
    hit = _relay_cache.get("settings")
    if hit and time.monotonic() - hit[0] < 300:
        return hit[1]
    try:
        timeout = httpx.Timeout(15.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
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