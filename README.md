# AVIRANKORA Telegram Bot

VIP Secret Group access bot for the AVIRANKORA Class 10 SSC platform. The bot is the
**access-gate**: it sells VIP entry, auto-verifies payments through the web platform's
BharatPe relay, and auto-approves join requests for the private batch channels.

- **Money truth** lives on the web platform (Supabase `used_utrs` global lock, UPI/UTR).
- **Bot state** stays in SQLite (Telegram users, orders, strikes, coupons, QR pool).
- The bot never sees the BharatPe session token or the Supabase service key.

```
user ──▶ bot.py (Telegram) ──▶ web_sync.py ──▶ Vercel /api/bharatpe-relay (Mumbai egress)
                              ──▶ web_sync.py ──▶ Vercel /api/bot/* (claim/redeem/settings)
```

---

## User flow (v2)

1. **/start** — minimal menu:
   - 🟢 **JOIN SECRET GROUP** (green button, FOMO seats label when enabled)
   - 📦 **My VIP Status**
   - 💬 **Support**
   - Force-join gate runs first (same as before).
2. **Join Secret Group** → batch info page (benefits, price, promo code, sample)
   with a green **PAY NOW — ₹price** button and **⬅️ Cancel**.
3. **PAY NOW** → payment-options screen:
   - 🟢 **Pay Now — Open Mini App** — opens `WEB_SITE_URL/secret-entry` as a
     Telegram Mini App inside the bot (checkout on the web).
   - 🌐 **Open Payment Page in Browser** — fallback link.
   - 📸 **QR Payment (Manual Fallback)** — old scan-QR + screenshot flow.
   - ⬅️ **Cancel**
4. After paying on the web, the site shows a **Claim Access** deep link
   (`https://t.me/<bot>?start=vip_<token>`). The bot redeems the one-time claim
   token, creates the accepted order, generates a Request-to-Join invite link, and
   the **join request is auto-approved** on arrival.

### Auto vs Manual payment mode

- **AUTO (default)** — `auto_verify` on + web relay configured: the web mini app is
  primary; QR screenshots still auto-verify via `verify_utr_via_relay` then
  `claim_and_grant` (global UTR lock). Relay window is 10 minutes, amount ±₹0.005.
- **MANUAL** — `auto_verify` off (admin toggles **⚙️ Payments: AUTO/MANUAL**):
  QR flow is shown first and every order goes to the owner's log channel for
  **Fallback: Approve Orders** — kept for outages / relay expiry.

---

## Admin (/admin — owner only)

| Item | Callback |
|---|---|
| Edit Bot Messages (welcome / group details / pay options / QR caption / support / FOMO nums) | `adm_texts_menu` |
| Discounts & Coupons (promo codes + cross-sell) | `adm_disc_menu` |
| Maintenance ON/OFF | `adm_toggle_maint` |
| Payments AUTO/MANUAL | `adm_toggle_auto` |
| Proofs button + FOMO mode + **AI OCR** toggles | `adm_toggle_proofs/fomo/ocr` |
| Set Log Channel | `adm_set_log` |
| Broadcast to All | `adm_broadcast` |
| Web Sync Test | `adm_web_test` |
| Fallback: Approve Orders | `adm_show_pending` |
| Batches, Proofs gallery, Multi-QR pool, Fallback QR, Force-Join, Stats, Backup | `adm_add_paper` / `adm_list_papers` / `adm_proofs_menu` / `adm_qr_pool` / `adm_set_qr` / `adm_fj_menu` / `adm_stats` / `adm_backup_now` |

---

## Environment variables (Render)

| Var | Required | Notes |
|---|---|---|
| `BOT_TOKEN` | ✅ | BotFather token |
| `OWNER_ID` | ✅ | Admin Telegram numeric ID |
| `OWNER_USERNAME` | ✅ | e.g. `@Monsterlevi` |
| `BRAND_NAME` / `BRAND_URL` | optional | defaults exist |
| `BHARATPE_RELAY_URL` | ✅ | `https://avirankora-study.vercel.app/api/bharatpe-relay` |
| `BHARATPE_RELAY_SECRET` | ✅ | share with web `BHARATPE_RELAY_SECRET` |
| `WEB_API_BASE_URL` | ✅ | `https://avirankora-study.vercel.app` |
| `WEB_API_KEY` | ✅ | share with web `WEB_API_KEY` |
| `WEB_SITE_URL` | optional | mini-app / payment page base for USERS (default `https://avirankora.in`). Server-to-server API/relay hosts stay `avirankora-study.vercel.app` (`WEB_API_BASE_URL`, `BHARATPE_RELAY_URL`) |
| `LOG_CHANNEL_ID` | optional | fallback log channel |
| `FORCE_JOIN_HANDLE` | optional | force-join default |

**Web side must set** (Vercel env, then redeploy — NEXT_PUBLIC vars are build-time):
- `NEXT_PUBLIC_TELEGRAM_BOT_USERNAME` — the bot @username used in the Claim Access deep link
- `WEB_API_KEY` — same value as above
- `BHARATPE_MERCHANT_ID` / `BHARATPE_TOKEN` — panel-rotatable, relay merges app_settings over env

---

## Delivery guarantees (never a silent claim)

- Every `/start vip_<token>` path replies: success invite, already-member
  confirmation, invite-generation failure recovery, or a crash fallback that
  points to **My VIP Status** — no more dead-ends.
- Every minted invite link is persisted on the order, and **My VIP Status**
  regenerates + proactively re-sends a missing link for approved orders.
- Coloured buttons (Bot API 8.2 `style`): green = safe/positive actions
  (Join Secret Group, Pay Now, Request to Join, Open group, Verify), blue =
  neutral navigation.

---

## Deploy-proof setup (cloud config mirror)

Render's disk is ephemeral — every deploy used to reset the bot's setup (batches,
QRs, coupons, proofs, texts). Fixed with a **config mirror to the web**:

- Bot config (`papers`/secret groups, `qr_codes`, `coupons`, `cross_discounts`,
  `proofs`, `force_channels`, bot texts + settings allowlist) is snapshotted and
  pushed to `GET/POST /api/bot/config` (stored in Supabase `app_settings`, never
  a service role inside the bot — the bot still uses `WEB_API_KEY`).
- On boot, the bot pulls the latest snapshot and restores it if newer —
  **deploys never lose the setup**.
- Any change in the bot admin panel auto-pushes within ~60s (fingerprint-based
  drift detection, monotonic version, no infinite loops); the web then holds the
  exact same state.
- Web → bot: prices already follow the web (`sync_price_from_web` +
  `web_price_cache`, refreshed every 10 min); maintenance/features come from
  `/api/bot/settings`.
- Operational tables (orders/users/strikes) stay local + the log-channel `.db`
  backup remains as a second safety net.
- **Required migration**: run `supabase/patch-settings-rls-v2.sql` (web repo) in
  the Supabase SQL editor — it keeps `telegram_bot_config_*` hidden from the
  anon/authenticated RLS policy (without it, coupon codes + force-join invite
  URLs in the snapshot are publicly readable via the anon REST API).

## Notes / anti-fraud guarantees

- Global UTR lock: `used_utrs.utr` PK; `bot_mark_verified`, `bot_redeem_claim` are
  service-role-only SQL functions; duplicate → `AVK_DUPLICATE_UTR`.
- Claim tokens are `vip_<base64url>`, charset-guarded before URL interpolation,
  idempotent redemption, per-user claim throttle.
- Relay budget 10/min + 45s cache in-process; web rate-limits + constant-time auth.
- No secrets in the repo; `.gitignore` covers `.env*`, `*.db`, `token.txt`.