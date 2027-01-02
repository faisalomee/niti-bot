import os, time, hmac, hashlib, json, requests, math
from flask import Flask
from threading import Thread
from datetime import datetime, timezone, timedelta
from collections import deque   # 2026-09-07: rolling volatility sample for T5/S1

app = Flask(__name__)

# ==================== ENV VARS ====================
API_KEY           = os.environ.get("BINGX_API_KEY")
SECRET_KEY        = os.environ.get("BINGX_SECRET_KEY")
TG_TOKEN          = os.environ.get("TG_BOT_TOKEN_TIGHT")
TG_CHAT_ID        = os.environ.get("TG_CHAT_ID_TIGHT")
TG_JOURNAL_ID     = os.environ.get("TG_JOURNAL_CHAT_ID")
FAST_TRADE_AMOUNT = float(os.environ.get("FAST_TRADE_AMOUNT", 20))

BASE_URL = "https://open-api.bingx.com"

# ==================== SUPABASE / OI COLLECTOR CONFIG (2026-08-10) ====================
SUPABASE_URL             = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_SERVICE_KEY     = os.environ.get("SUPABASE_SERVICE_KEY", "")
OI_SCAN_INTERVAL_SECONDS = int(os.environ.get("OI_SCAN_INTERVAL_SECONDS", 900))   # log every 15 min
OI_REQUEST_PAUSE         = float(os.environ.get("OI_REQUEST_PAUSE", 0.15))
OI_BATCH_INSERT          = int(os.environ.get("OI_BATCH_INSERT", 50))

# ==================== SHARED / INFRA CONFIG ====================
# Kept for the infrastructure helpers below (backoff, price cache, MTF/BTC helpers).
API_BACKOFF_SECONDS = int(os.environ.get("API_BACKOFF_SECONDS", 1200))   # 20 min full silence on a rate-limit hit (self-renewing penalty)
PRICE_CACHE_SECONDS = int(os.environ.get("PRICE_CACHE_SECONDS", 30))
AUTO_RESUME_ON_START = os.environ.get("AUTO_RESUME_ON_START", "false").lower() == "true"
MIN_PRICE           = 0.001
# get_mtf_trend / get_btc_direction are retained infra helpers - keep their constants defined.
MTF_INTERVAL        = os.environ.get("MTF_INTERVAL", "1h")
EMA200_LEN          = 200
BTC_FILTER_CANDLES  = int(os.environ.get("BTC_FILTER_CANDLES", 4))

# Tokenized-equity / commodity pairs (NCS* = xStocks, NCCO* = tokenized oil/metals).
# Thin books, gap around equity sessions - poison for crypto mean-reversion. ALWAYS
# excluded from both engines (fixes the 2026-07-24 NCCO leak: WTI fired 3x in a day).
def is_tokenized(sym):
    return sym.startswith("NCS") or sym.startswith("NCCO")

# ==================== GLOBAL STATE ====================
#   /t1_start /t1_stop   -> Tight 1 (Dormant Awakening)
symbol_precision   = {}
symbol_max_lev     = {}
symbol_min_qty     = {}   # 2026-12-09: BingX tradeMinQuantity per contract
symbol_launch_time = {}   # {symbol: launchTime_ms} from contracts endpoint (2026-08-12 coin-age filter)

# 2026-08-12 COIN-AGE FILTER: skip coins younger than this many days. Root cause: VELVET/HOME
# (listed after the backtest window) passed the 2M liquidity floor on current volume but are
# thin-book NEW coins that slip (VELVET slipped 1.03% live) and were never backtested. The
# liquidity floor sees VOLUME not AGE. launchTime comes free from the contracts endpoint.
MIN_COIN_AGE_DAYS  = int(os.environ.get("MIN_COIN_AGE_DAYS", 30))

# 2026-08-16 COIN WHITELIST (Faisal's fix for the new-coin problem — VELVET/HOME/ON/AIO/CYS
# repeatedly drained the account and slipped past coin_too_young() because launchTime is
# unknown for brand-new coins => that filter fails OPEN. This is an ABSOLUTE allow-list:
# ONLY these backtested coins can ever be scanned/traded. New/unlisted coins can never enter.
# Bound to the dataset: REGENERATE from the new symbol list whenever fresh candle data is uploaded.
BACKTESTED_COINS = {
    "1000000BABYDOGE-USDT", "1000000MOG-USDT", "10000SATS-USDT", "1000BONK-USDT", "1000CAT-USDT", "1000CHEEMS-USDT",
    "1000PEPE-USDT", "1INCH-USDT", "AAVE-USDT", "ACE-USDT", "ACH-USDT", "ACT-USDT",
    "ADA-USDT", "AERO-USDT", "AEVO-USDT", "AGLD-USDT", "AIXBT-USDT", "AKT-USDT",
    "ALGO-USDT", "ALICE-USDT", "ALT-USDT", "ANKR-USDT", "APE-USDT", "API3-USDT",
    "APT-USDT", "AR-USDT", "ARB-USDT", "ARK-USDT", "ARKM-USDT", "ARPA-USDT",
    "ASTR-USDT", "ATH-USDT", "ATOM-USDT", "AUCTION-USDT", "AVA-USDT", "AVAX-USDT",
    "AXL-USDT", "AXS-USDT", "BANANA-USDT", "BAT-USDT", "BB-USDT", "BCH-USDT",
    "BEAM-USDT", "BICO-USDT", "BIGTIME-USDT", "BLUR-USDT", "BNB-USDT", "BOME-USDT",
    "BRETT-USDT", "BSV-USDT", "BTC-USDT", "CAKE-USDT", "CARV-USDT", "CATI-USDT",
    "CELO-USDT", "CETUS-USDT", "CFX-USDT", "CGPT-USDT", "CHILLGUY-USDT", "CHR-USDT",
    "CHZ-USDT", "CKB-USDT", "COMP-USDT", "COTI-USDT", "COW-USDT", "CRO-USDT",
    "CRV-USDT", "CTK-USDT", "CYBER-USDT", "DASH-USDT", "DIA-USDT", "DOGE-USDT",
    "DOGS-USDT", "DOT-USDT", "DRIFT-USDT", "DUSK-USDT", "DYDX-USDT", "DYM-USDT",
    "EDU-USDT", "EGLD-USDT", "EIGEN-USDT", "ENA-USDT", "ENJ-USDT", "ENS-USDT",
    "ETC-USDT", "ETH-USDT", "ETHFI-USDT", "FARTCOIN-USDT", "FET-USDT", "FIDA-USDT",
    "FIL-USDT", "FLOKI-USDT", "FLOW-USDT", "FLUX-USDT", "G-USDT", "GALA-USDT",
    "GAS-USDT", "GLM-USDT", "GMT-USDT", "GMX-USDT", "GOAT-USDT", "GRASS-USDT",
    "GRT-USDT", "HBAR-USDT", "HIVE-USDT", "HMSTR-USDT", "HYPE-USDT", "ICP-USDT",
    "ID-USDT", "ILV-USDT", "IMX-USDT", "INJ-USDT", "IO-USDT", "IOST-USDT",
    "IOTA-USDT", "JASMY-USDT", "JST-USDT", "JTO-USDT", "JUP-USDT", "KAIA-USDT",
    "KAS-USDT", "KAVA-USDT", "KMNO-USDT", "KNC-USDT", "KSM-USDT", "LDO-USDT",
    "LINK-USDT", "LISTA-USDT", "LPT-USDT", "LQTY-USDT", "LSK-USDT", "LTC-USDT",
    "LUMIA-USDT", "LUNA-USDT", "LUNC-USDT", "MAGIC-USDT", "MANA-USDT", "MANTA-USDT",
    "MASK-USDT", "MAV-USDT", "MAVIA-USDT", "ME-USDT", "MEME-USDT", "MERL-USDT",
    "METIS-USDT", "MEW-USDT", "MINA-USDT", "MOODENG-USDT", "MORPHO-USDT", "MOVE-USDT",
    "MOVR-USDT", "MTL-USDT", "NEAR-USDT", "NEIROCTO-USDT", "NEO-USDT", "NMR-USDT",
    "NOT-USDT", "OKB-USDT", "ONDO-USDT", "ONE-USDT", "ONG-USDT", "ONT-USDT",
    "OP-USDT", "ORDER-USDT", "ORDI-USDT", "PENDLE-USDT", "PENGU-USDT", "PEOPLE-USDT",
    "PHA-USDT", "PIXEL-USDT", "PNUT-USDT", "POL-USDT", "POLYX-USDT", "POPCAT-USDT",
    "PORTAL-USDT", "PYTH-USDT", "QNT-USDT", "QTUM-USDT", "RARE-USDT", "RATS-USDT",
    "RAY-USDT", "RENDER-USDT", "REZ-USDT", "RIF-USDT", "RLC-USDT", "RON-USDT",
    "ROSE-USDT", "RPL-USDT", "RSR-USDT", "RUNE-USDT", "RVN-USDT", "SAFE-USDT",
    "SAGA-USDT", "SAND-USDT", "SANTOS-USDT", "SCRT-USDT", "SEI-USDT", "SFP-USDT",
    "SKL-USDT", "SLP-USDT", "SNX-USDT", "SOL-USDT", "SPX-USDT", "SSV-USDT",
    "STG-USDT", "STORJ-USDT", "STRK-USDT", "STX-USDT", "SUI-USDT", "SUN-USDT",
    "SUPER-USDT", "SUSHI-USDT", "SYN-USDT", "TAO-USDT", "THE-USDT", "THETA-USDT",
    "TIA-USDT", "TLM-USDT", "TNSR-USDT", "TRB-USDT", "TRX-USDT", "TURBO-USDT",
    "TWT-USDT", "UMA-USDT", "UNI-USDT", "USUAL-USDT", "VANA-USDT", "VANRY-USDT",
    "VELODROME-USDT", "VET-USDT", "VIRTUAL-USDT", "W-USDT", "WAVES-USDT", "WIF-USDT",
    "WLD-USDT", "WOO-USDT", "XAI-USDT", "XCN-USDT", "XLM-USDT", "XMR-USDT",
    "XRP-USDT", "YFI-USDT", "YGG-USDT", "ZEC-USDT", "ZEN-USDT", "ZETA-USDT",
    "ZK-USDT", "ZRO-USDT", "ZRX-USDT",
}
WHITELIST_ONLY = os.environ.get("WHITELIST_ONLY", "1") == "1"   # 1 = trade only BACKTESTED_COINS


# 2026-08-12 ORDER-BOOK DEPTH CHECK: before entry, fetch the live book and require that the
# liquidity sitting between entry and the SL price is at least this multiple of our position
# qty. If not, the SL market-order would eat too deep into a thin book and slip badly (this is
# exactly what gave PROM -$13.1 and VELVET -$8.6 when $5-risk SLs filled far past trigger).
# The coin that would slip is caught at ENTRY regardless of its age or 24h volume.
DEPTH_LIQUIDITY_MULT = float(os.environ.get("DEPTH_LIQUIDITY_MULT", 3.0))
DEPTH_CHECK_ENABLED  = os.environ.get("DEPTH_CHECK_ENABLED", "1") == "1"

# 2026-08-16 THIN/NEW-COIN GUARDS (shared by Tight 1 LONG + Tight 2 SHORT):
# - MIN_ENTRY_PRICE: skip micro-price coins (thin, high tick-slippage). Backtest-verified thin-coin
#   blocker + PnL booster (price>=0.001 recent-bear best). Note: alone it does NOT catch AIO/HOME-type
#   new coins (they pass) - the real new-coin catch is SL_DIST_CAP + coin-age + depth together.
# - SL_DIST_CAP: skip a trade whose SL sits >5% from entry. 10x isolated liquidates ~9.1% adverse,
#   so a wider SL liquidates BEFORE the SL (this is exactly how AIO liquidated: entry 0.0544, ~9.5% away).
#   Wide-SL trades are also the volatile/downtrend losers; skipping raises meanR +0.28->+0.32, liq=0.
MIN_ENTRY_PRICE      = float(os.environ.get("MIN_ENTRY_PRICE", 0.001))
SL_DIST_CAP          = float(os.environ.get("SL_DIST_CAP", 0.05))

daily_trades       = []
last_summary_date  = None

# ---- API backoff state (must be defined before the infra helpers below use it) ----
_api_backoff_until  = 0.0
_api_backoff_logged = 0.0

mtf_cache = {}   # symbol -> cached MTF trend (used by the retained get_mtf_trend helper)

def api_backoff_active():
    return time.time() < _api_backoff_until


def trigger_api_backoff(reason=""):
    global _api_backoff_until
    was_active = api_backoff_active()
    _api_backoff_until = time.time() + API_BACKOFF_SECONDS
    print(f"[API BACKOFF] pausing all market-data scanning for {API_BACKOFF_SECONDS}s - {reason}")
    if not was_active:
        # Alert once per backoff episode (2026-07-17): the Jul 16 backoff loop ran all
        # day with zero signals and the user only found out from the Render logs.
        try:
            send_tg(f"⚠️ BingX rate limit hit - all scanning paused ~{API_BACKOFF_SECONDS // 60} min. If this repeats, check Render logs for [API BACKOFF]. Reason: {str(reason)[:120]}")
        except Exception:
            pass


def _looks_like_rate_limit(resp):
    if not isinstance(resp, dict):
        return False
    msg = str(resp.get("msg", "")).lower()
    return resp.get("code") == 109429 or "over" in msg or "too many" in msg or "too frequent" in msg


# ==================== CORE API HELPERS ====================
def build_signed_params(params: dict) -> dict:
    params["timestamp"] = int(time.time() * 1000)
    qs = "&".join(f"{k}={v}" for k, v in params.items())
    params["signature"] = hmac.new(
        SECRET_KEY.encode(), qs.encode(), hashlib.sha256
    ).hexdigest()
    return params


def is_tokenized_stock(sym):
    """BingX lists tokenized STOCK perps (SanDisk, SK Hynix, SOXL, etc) that also end
    in -USDT, so a plain 'USDT in symbol' check lets them through. They share a clear
    naming pattern: an 'NCSK' prefix and/or a '2USD-USDT' quote tail (e.g.
    NCSKSNDK2USD-USDT, NCSKSKHYNIX2USD-USDT, ...SOXL2USD-USDT). All strategies are
    validated on CRYPTO only, so these must be excluded from the universe entirely."""
    s = sym.upper()
    return s.startswith("NCSK") or "2USD-USDT" in s or "2USD_USDT" in s

def get_futures_symbols():
    url = BASE_URL + "/openApi/swap/v2/quote/contracts"
    r = requests.get(url, timeout=10).json()
    symbols = []
    for c in r.get("data", []):
        if c.get("status") == 1 and "USDT" in c["symbol"]:
            sym = c["symbol"]
            if is_tokenized_stock(sym):        # skip tokenized stock perps - crypto only
                continue
            symbols.append(sym)
            symbol_precision[sym] = int(c.get("quantityPrecision", 4))
            try:
                symbol_min_qty[sym] = float(c.get("tradeMinQuantity", 0) or 0)
            except Exception:
                pass
            try:
                symbol_max_lev[sym] = int(float(c.get("maxLongLeverage", 20)))
            except Exception:
                symbol_max_lev[sym] = 20
            try:
                lt = int(c.get("launchTime", 0) or 0)
                if lt > 0:
                    symbol_launch_time[sym] = lt
            except Exception:
                pass
    return symbols


def _ticker_gain_raw(t):
    """Today's move from a BingX ticker entry, as (value, is_definitely_percent).

    The value is returned RAW - this function deliberately does NOT decide whether
    the exchange means 30.0 or 0.30 for "+30%". That call cannot be made safely from
    a single row (0.5 is a plausible +0.5% AND a plausible +50%), and guessing per
    row is exactly what broke on 2026-07-23. _resolve_gain_scale() decides once, from
    the whole dataset. The open/last fallback IS a true percent by construction, so
    it is flagged as such and exempted from scaling.
    """
    for key in ("priceChangePercent", "priceChangePercentage", "changePercent"):
        raw = t.get(key)
        if raw not in (None, ""):
            try:
                return (float(str(raw).replace("%", "")), False)
            except Exception:
                pass
    try:
        op = float(t.get("openPrice", 0) or 0)
        last = float(t.get("lastPrice", 0) or t.get("close", 0) or 0)
        if op > 0 and last > 0:
            return ((last - op) / op * 100.0, True)
    except Exception:
        pass
    return None


def _resolve_gain_scale(entries):
    """Decide the multiplier for unknown-unit values, ONCE, from the full ticker set.

    Logic: across several hundred crypto perpetuals, on any given day at least one
    coin moves more than 2%. So if the largest absolute value in the whole dataset is
    still below 2, the field cannot be expressed in percent - it must be a fraction
    (0.30 = +30%) and needs x100. This is what the 2026-07-23 bug got wrong: an
    8.0 percent floor was compared against fraction values that can never reach it,
    so the Fast universe was empty on every single pass for 24h ("Scanning 0 pairs").
    """
    unknown = [abs(v) for v, is_pct in entries if not is_pct]
    if not unknown:
        return 1.0
    peak = max(unknown)
    if peak < 2.0:
        print(f"[GAINER UNITS] largest raw daily move across the ticker set = {peak:.4f} "
              f"-> field is FRACTIONAL, scaling by 100")
        return 100.0
    print(f"[GAINER UNITS] largest raw daily move across the ticker set = {peak:.2f} "
          f"-> field is already PERCENT, no scaling")
    return 1.0


_gain_field_logged = False


def coin_too_young(sym):
    """True if the coin was listed less than MIN_COIN_AGE_DAYS ago. If launchTime is
    unknown (not in the contracts response) we DO NOT block it - unknown-age coins are
    usually long-established pairs whose launchTime the API omits, and blocking on
    missing data would silently starve the universe. Only a KNOWN-recent launchTime blocks."""
    if MIN_COIN_AGE_DAYS <= 0:
        return False
    lt = symbol_launch_time.get(sym, 0)
    if lt <= 0:
        return False
    age_days = (time.time() * 1000 - lt) / 86400000.0
    return age_days < MIN_COIN_AGE_DAYS


def get_order_book(symbol, limit=100):
    """Fetch live order book. Returns dict with 'bids' and 'asks' as [[price, qty], ...]
    lists, or None on any failure."""
    try:
        url = BASE_URL + "/openApi/swap/v2/quote/depth"
        r = requests.get(url, params={"symbol": symbol, "limit": limit}, timeout=8).json()
        data = r.get("data", {})
        bids = data.get("bids", [])
        asks = data.get("asks", [])
        if not bids or not asks:
            return None
        return {"bids": bids, "asks": asks}
    except Exception as e:
        print(f"[DEPTH FETCH {symbol}] error: {e}")
        return None


def depth_ok(symbol, entry, sl, qty, side):
    """True if the book has enough liquidity between entry and SL to absorb our position's
    SL market-order without excessive slippage. For a SHORT the SL is ABOVE entry, so the
    stop closes by BUYING -> it walks the ASKS from entry up to SL; sum ask-qty in that band.
    For a LONG the SL is BELOW entry, stop closes by SELLING -> walk the BIDS from entry down
    to SL; sum bid-qty. Require summed liquidity >= qty * DEPTH_LIQUIDITY_MULT. If depth can't
    be fetched we DO NOT block (fail-open) - a missing book shouldn't silently kill all trading,
    and the coin-age + liquidity floors are still guarding. Only a KNOWN-thin book blocks."""
    if not DEPTH_CHECK_ENABLED:
        return True
    ob = get_order_book(symbol)
    if ob is None:
        return True   # fail-open: don't block on a fetch failure
    try:
        # An SL market-close sweeps the book from the BEST price outward until qty is filled;
        # it is NOT confined to the entry->SL band. The old code summed only the thin slice
        # between entry and SL, which is almost always < qty*3 -> it silently killed ~every
        # trade (the "no trades in 24h across all 3 engines" bug). Correct check: is there
        # at least qty*DEPTH_LIQUIDITY_MULT resting on the side we'd sweep, within a sane
        # slippage cap (2x the entry->SL distance) of entry.
        risk_dist = abs(sl - entry)
        cap = entry + (2 * risk_dist if side == "SELL" else -2 * risk_dist)
        if side == "SELL":
            lo_p, hi_p = entry, max(entry, cap)          # buy back -> walk asks up
            avail = sum(float(q) for p, q in ob["asks"] if lo_p <= float(p) <= hi_p)
        else:
            lo_p, hi_p = min(entry, cap), entry          # sell out -> walk bids down
            avail = sum(float(q) for p, q in ob["bids"] if lo_p <= float(p) <= hi_p)
        need = qty * DEPTH_LIQUIDITY_MULT
        if avail < need:
            print(f"[DEPTH SKIP] {symbol} {side} thin book: {avail:.2f} within 2xSL of entry < need {need:.2f} (qty {qty} x{DEPTH_LIQUIDITY_MULT})")
            return False
        return True
    except Exception as e:
        print(f"[DEPTH CHECK {symbol}] error: {e}")
        return True   # fail-open on parse error


def get_liquid_symbols(symbols, min_quote_vol, max_n=None, exclude_top_n=0,
                       rank_by_gain=0, gain_min=None, gain_max=None):
    """rank_by_gain (added 2026-07-23, default 0 = OFF): when > 0, the surviving
    symbols are filtered to the [gain_min, gain_max] daily-move band and then
    re-sorted by today's % gain and cut to that many. Tight and Tight 1 do not pass
    any of these, so their universe selection is byte-for-byte unchanged."""
    global _gain_field_logged
    # 2026-08-16 WHITELIST GATE: restrict the entire universe to backtested coins only.
    # This is the single choke point feeding block-build + both engines, so new/unlisted
    # coins (VELVET/HOME/ON-type) can never be scanned or traded.
    if WHITELIST_ONLY:
        symbols = [s for s in symbols if s in BACKTESTED_COINS]
    try:
        url = BASE_URL + "/openApi/swap/v2/quote/ticker"
        r = requests.get(url, timeout=10).json()
        tickers = r.get("data", [])
        if not isinstance(tickers, list):
            fb = [s for s in symbols if not coin_too_young(s)]
            return fb[:max_n] if max_n else fb
        sym_set = set(symbols)
        liquid = []
        for t in tickers:
            sym = t.get("symbol", "")
            if sym not in sym_set:
                continue
            try:
                qvol = float(t.get("quoteVolume", 0))
            except Exception:
                qvol = 0
            if qvol >= min_quote_vol and not coin_too_young(sym):
                liquid.append((sym, qvol, _ticker_gain_raw(t)))
        liquid.sort(key=lambda x: x[1], reverse=True)
        if exclude_top_n > 0:
            liquid = liquid[exclude_top_n:]

        if rank_by_gain > 0:
            if not _gain_field_logged and tickers:
                # one-time dump so the real field names can be confirmed from the
                # Render logs instead of trusted blindly
                print(f"[TICKER FIELDS] sample entry keys: {sorted(tickers[0].keys())}")
                _gain_field_logged = True

            raw_pairs = [x for x in liquid if x[2] is not None]
            if raw_pairs:
                # Decide the unit ONCE from the whole ticker set, then normalise
                # everything to real percent before any comparison happens.
                scale = _resolve_gain_scale([x[2] for x in raw_pairs])
                scored = [(s, q, (val if is_pct else val * scale))
                          for s, q, (val, is_pct) in raw_pairs]
                scored.sort(key=lambda x: x[2], reverse=True)
                total = len(scored)

                top5 = ", ".join(f"{s}({g:+.1f}%)" for s, _q, g in scored[:5])
                print(f"[GAINER TOP] {total} coins with gain data | biggest movers: {top5}")

                banded = scored
                if gain_min is not None:
                    banded = [x for x in banded if x[2] >= gain_min]
                if gain_max is not None:
                    too_hot = [x for x in banded if x[2] > gain_max]
                    banded = [x for x in banded if x[2] <= gain_max]
                    if too_hot:
                        names = ", ".join(f"{s}({g:.0f}%)" for s, _q, g in too_hot[:5])
                        print(f"[GAINER BAND] {len(too_hot)} coin(s) above +{gain_max}% skipped as late-stage: {names}")

                if banded:
                    liquid = banded[:rank_by_gain]
                else:
                    # NEVER go silently empty (the 2026-07-24 failure: 24h of
                    # "Scanning 0 pairs" with no explanation). Gain data exists, so
                    # the band is simply out of step with today's market - ignore it
                    # for this pass, take the top movers anyway, and say so loudly.
                    liquid = scored[:rank_by_gain]
                    print(f"[GAINER BAND] NOTHING in the +{gain_min}%..+{gain_max}% band "
                          f"(of {total} coins with gain data) - band ignored this pass, "
                          f"scanning the top {len(liquid)} movers instead. If this repeats, "
                          f"widen FAST_GAINER_MIN_PCT / FAST_GAINER_MAX_PCT.")
            else:
                # No usable gain field -> keep the old volume ordering rather than
                # silently returning nothing. Loud, because it means the gainer
                # focus is NOT active.
                print("[GAINER RANK] no usable price-change field in ticker payload - falling back to volume ordering (check [TICKER FIELDS] above)")
                liquid = [(s, q, None) for s, q, _g in liquid]

        if max_n is not None:
            liquid = liquid[:max_n]
        return [x[0] for x in liquid]
    except Exception as e:
        print(f"[LIQUID SYMBOLS ERROR] {e}")
        fb = [s for s in symbols if not coin_too_young(s)]
        return fb[:max_n] if max_n else fb


def get_candles(symbol, limit=350, interval="15m", end_time=None):
    global _api_backoff_logged
    if api_backoff_active():
        now = time.time()
        if now - _api_backoff_logged > 60:   # don't spam the log every single call while backed off
            remaining = int(_api_backoff_until - now)
            print(f"[API BACKOFF] still active - skipping candle requests for {remaining}s more")
            _api_backoff_logged = now
        return []
    params = {"symbol": symbol, "interval": interval, "limit": limit}
    if end_time is not None:
        params["endTime"] = int(end_time)
    params = build_signed_params(params)
    url = BASE_URL + "/openApi/swap/v3/quote/klines"
    r = requests.get(url, params=params,
                     headers={"X-BX-APIKEY": API_KEY}, timeout=10).json()
    # 2026-12-13: BingX answers code 100410 ("retry later") with an EMPTY data list, which used to pass as
    # "no bars" and silently dropped signals (UMA N3 12-10 09:00 UTC, +45% spike, never seen). Retry twice.
    for _try in range(2):
        if not (isinstance(r, dict) and r.get("code") == 100410 and not r.get("data")):
            break
        time.sleep(1.0 + 1.5 * _try)
        r = requests.get(url, params=build_signed_params({k: v_ for k, v_ in params.items()
                                                          if k not in ("timestamp", "signature")}),
                         headers={"X-BX-APIKEY": API_KEY}, timeout=10).json()
    candles = r.get("data", [])
    # ---- Diagnostic logging (added 2026-07-11) ----
    # get_candles() used to fail silently: any non-list/empty "data" (rate-limit
    # response, error payload, API cap on `limit`, etc.) just became [] with zero
    # visibility. This logs the raw response whenever the result looks off, so a
    # genuine API-side problem shows up in the Render logs instead of just quietly
    # starving both strategies of data.
    if not isinstance(candles, list):
        if _looks_like_rate_limit(r):
            trigger_api_backoff(f"{symbol} {interval}: {str(r)[:200]}")
        else:
            print(f"[CANDLES ERROR] {symbol} {interval} limit={limit} - non-list response: {str(r)[:300]}")
        return []
    # 2026-08-28: the threshold used to be `min(limit, 50)`, which meant a caller asking
    # for 115 and getting 114 - or even getting 51 - never logged anything. That blind
    # spot is what let the rev-engine candle bug run unnoticed. Now it reports any
    # shortfall worth acting on, while tolerating the routine off-by-a-couple that
    # happens when the newest bar has not closed yet.
    if len(candles) < limit - 2:
        print(f"[CANDLES SHORT] {symbol} {interval} requested={limit} got={len(candles)} - raw: {str(r)[:300]}")
    candles.sort(key=lambda x: x["time"])
    return candles


_price_cache = {}   # symbol -> (price, fetched_at)

btc_direction_cache = {"dir": None, "ts": 0}

def get_btc_direction():
    """BTC market direction for the Tight filter, cached 5 min (one BTC fetch per
    scan cycle at most - zero extra per-symbol API load).
    Returns "UP" / "DOWN" only when BOTH agree:
      - last BTC_FILTER_CANDLES closed 15m candles moved net in that direction, AND
      - price is on that side of the 1h EMA200 (reuses get_mtf_trend on BTC-USDT).
    Anything mixed returns None = no opinion, both trade sides allowed - otherwise
    the filter would choke signal flow entirely in sideways markets."""
    now = time.time()
    if btc_direction_cache["ts"] and now - btc_direction_cache["ts"] < 300:
        return btc_direction_cache["dir"]
    direction = None
    try:
        candles = get_candles("BTC-USDT", limit=BTC_FILTER_CANDLES + 3, interval="15m")
        if len(candles) >= BTC_FILTER_CANDLES + 1:
            recent = candles[:-1][-BTC_FILTER_CANDLES:]   # closed candles only
            net = cl(recent[-1]) - o(recent[0])
            mom = "UP" if net > 0 else "DOWN"
            mtf = get_mtf_trend("BTC-USDT")
            if mtf is not None and mtf == mom:
                direction = mom
    except Exception as e:
        print(f"[BTC FILTER] error: {e}")
    btc_direction_cache["dir"] = direction
    btc_direction_cache["ts"]  = now
    return direction


def get_current_price(symbol):
    hit = _price_cache.get(symbol)
    if hit and time.time() - hit[1] < PRICE_CACHE_SECONDS:
        return hit[0]
    try:
        url = BASE_URL + "/openApi/swap/v2/quote/price"
        r = requests.get(url, params={"symbol": symbol}, timeout=5).json()
        price = float(r.get("data", {}).get("price", 0))
        if price > 0:
            _price_cache[symbol] = (price, time.time())
        return price
    except Exception:
        return 0


# ==================== INDICATORS ====================
def ema_series(closes, period):
    k = 2 / (period + 1)
    ema = closes[0]
    result = []
    for c in closes:
        ema = c * k + ema * (1 - k)
        result.append(ema)
    return result


def atr_series(highs, lows, closes, period=14):
    n = len(closes)
    if n < period + 1:
        return [max(h - l, 0.0001) for h, l in zip(highs, lows)]
    tr_list = [highs[0] - lows[0]]
    for i in range(1, n):
        tr = max(highs[i] - lows[i], abs(highs[i] - closes[i-1]), abs(lows[i] - closes[i-1]))
        tr_list.append(tr)
    atr_vals = [sum(tr_list[:period]) / period]
    for i in range(period, n):
        atr_vals.append((atr_vals[-1] * (period - 1) + tr_list[i]) / period)
    padding = n - len(atr_vals)
    return [atr_vals[0]] * padding + atr_vals


def get_mtf_trend(symbol):
    """Cached (5 min) higher-timeframe (MTF_INTERVAL) EMA200 trend direction. Used by
    Fast Signal as a direction-only filter - no timing delay, checked instantly
    against the already-closed 1h candle at the same moment as the breakout candle."""
    now = time.time()
    cached = mtf_cache.get(symbol)
    if cached and now - cached["ts"] < 300:
        return cached["trend"]
    try:
        candles = get_candles(symbol, limit=250, interval=MTF_INTERVAL)
        if len(candles) < 210:
            return cached["trend"] if cached else None
        closes = [cl(c) for c in candles]
        ema200 = ema_series(closes, EMA200_LEN)
        trend = "UP" if closes[-1] > ema200[-1] else "DOWN"
        mtf_cache[symbol] = {"trend": trend, "ts": now}
        return trend
    except Exception as e:
        print(f"[MTF ERROR] {symbol}: {e}")
        return cached["trend"] if cached else None


def h(c):  return float(c["high"])
def l(c):  return float(c["low"])
def cl(c): return float(c["close"])
def o(c):  return float(c["open"])
def v(c):  return float(c["volume"])


def _bar_ms(c):
    """Open-time of a candle in ms, or 0 if the field is missing/unparseable.
    Callers use `ts % interval_ms == 0` to tell a CLOSED bar from a still-forming
    one: a real kline open_time is always a multiple of the interval, while BingX
    stamps the live bar with the current server time (observed 2026-08-28:
    ...914000000, i.e. 100s past a 15m boundary). Returning 0 on failure makes the
    caller treat the bar as closed, i.e. change nothing - fail safe, not fail open."""
    try:
        return int(c.get("time") or c.get("T") or 0)
    except (TypeError, ValueError):
        return 0


# ==================== TELEGRAM ====================
def send_tg(msg, chat_id=None):
    cid = chat_id or TG_CHAT_ID
    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    # NOTE: no parse_mode. With parse_mode="HTML" a bare "<" in the text (e.g. the RSI
    # message "RSI(14) < 20") is read as a broken HTML tag and Telegram rejects the
    # ENTIRE sendMessage - which is why RSI entries fired silently while the order had
    # already been placed. Plain text needs no escaping.
    requests.post(url, json={"chat_id": cid, "text": msg}, timeout=10)


def send_journal(msg):
    if TG_JOURNAL_ID:
        send_tg(msg, chat_id=TG_JOURNAL_ID)


def resolve_exit(trade, side, entry_fill):
    """2026-08-25 JOURNAL FIX. The old code guessed the outcome by comparing the CURRENT
    price (fetched minutes after the position vanished) against tp/sl, then reported a
    THEORETICAL pnl (risk x tp_r on a TP, -risk on an SL). Three consequences:
      - an SL that the price later retraced past was logged as 'closed'
      - every TP logged the same idealised figure regardless of the real fill
      - unrecognised exits logged pnl 0, so real losses vanished from the totals
    Now we ask the exchange for the actual average fill of the SL and TP orders and
    compute pnl from that. Returns (result, pnl, exit_r, exit_px).
    """
    sl_px = tp_px = 0.0
    try:
        if trade.get("sl_id") and trade["sl_id"] != "N/A":
            sl_px = get_fill_price(trade["sl_id"], trade["symbol"], 0.0)
    except Exception:
        pass
    try:
        if trade.get("tp_id") and trade["tp_id"] != "N/A":
            tp_px = get_fill_price(trade["tp_id"], trade["symbol"], 0.0)
    except Exception:
        pass

    result, exit_px = "closed", 0.0
    if tp_px > 0 and sl_px > 0:
        # both report a fill: trust whichever is closer to the recorded target
        d_tp = abs(tp_px - float(trade.get("tp") or tp_px))   # "tp" is None for no-TP engines
        d_sl = abs(sl_px - float(trade.get("sl", sl_px)))
        result, exit_px = ("TP", tp_px) if d_tp <= d_sl else ("SL", sl_px)
    elif tp_px > 0:
        result, exit_px = "TP", tp_px
    elif sl_px > 0:
        result, exit_px = "SL", sl_px

    if exit_px <= 0:
        # exchange gave us nothing (manual close, liquidation, API hiccup) - fall back to
        # the last traded price, but keep the label honest instead of pretending it is 0.
        try:
            exit_px = get_current_price(trade["symbol"]) or 0.0
        except Exception:
            exit_px = 0.0
        result = "closed"

    qty = 0.0
    try:
        qty = float(trade.get("qty", 0) or 0)
    except Exception:
        qty = 0.0

    pnl, exit_r = 0.0, 0.0
    if exit_px > 0 and entry_fill and entry_fill > 0:
        move = (exit_px - entry_fill) if side == "BUY" else (entry_fill - exit_px)
        if qty > 0:
            pnl = move * qty
        rd = abs(entry_fill - float(trade.get("sl", 0) or 0))
        if rd > 0:
            exit_r = round(move / rd, 2)
            if qty <= 0:
                pnl = exit_r * float(trade.get("risk_usdt", 0) or 0)
    return result, round(pnl, 2), exit_r, exit_px


_journalled_keys = {}      # (symbol, entry, open_ts) -> ts, so one position is journalled ONCE
_JOURNAL_DEDUP_SECONDS = int(os.environ.get("JOURNAL_DEDUP_SECONDS", 6 * 3600))


def _journal_key(trade):
    return (str(trade.get("symbol")), round(float(trade.get("entry") or 0), 10),
            int(float(trade.get("open_ts") or 0)))


# ==================== POSITION OWNER MAP (2026-09-09) ====================
# Why this exists: adopt_positions_on_start() cannot tell from the exchange which engine
# opened a position, so it put EVERY orphan into the Tight 1 tracker and journalled it as
# "TIGHT 1". Seen live: a trade opened as "TIGHT 2 DASH-USDT LONG" closed as "TIGHT 1
# DASH-USDT LONG", and a T4 short did the same. No PnL impact, but per-engine live
# performance cannot be attributed - which now matters, since five slots run at once.
# Fix: every scan cycle each engine writes {symbol: label/tag} to a small JSON file, and
# the adopt path reads it back. If the file is missing (fresh container) the label falls
# back to "ADOPTED" rather than falsely claiming Tight 1.
_OWNER_MAP_PATH = os.environ.get("OWNER_MAP_PATH", "/tmp/niti_owner_map.json")
_owner_map = {}
_owner_map_last_write = {"ts": 0.0}


def _owner_map_note(eng):
    """Record which engine owns each open symbol. Called once per tracker cycle."""
    try:
        tag = eng.get("tag", "?")
        label = eng.get("name", "?")
        for t in list(eng.get("open", {}).values()):
            sym = t.get("symbol")
            if sym:
                _owner_map[sym] = {"tag": tag, "label": label}
        now = time.time()
        if now - _owner_map_last_write["ts"] < 60:
            return
        _owner_map_last_write["ts"] = now
        with open(_OWNER_MAP_PATH, "w") as fh:
            json.dump(_owner_map, fh)
    except Exception as e:
        print(f"[OWNER MAP WRITE] {e}")


def _owner_map_load():
    try:
        with open(_OWNER_MAP_PATH) as fh:
            return json.load(fh)
    except Exception:
        return {}


def journal_closed_trade(trade):
    """Single consolidated journal entry per closed trade - kept deliberately simple,
    no intermediate messages (no TP1-banked / cooldown-triggered spam).

    2026-09-01 DAILY-SUMMARY FIX. The daily summary was reporting Trades: 0 /
    Total PnL: 0 every single day. Cause: only the OLD Tight 1 and Tight 2
    trackers called daily_trades.append(); T3, T4, T5 (and now T6) journalled
    their closes but never appended, so `daily_trades` was almost always empty -
    and since T1/T2 rarely fire nowadays it read 0 essentially every day.
    The append now lives HERE, inside the one function every engine already
    calls, so any engine added later is counted automatically with no extra
    wiring. The six legacy append sites in the T1/T2 trackers are removed so
    those trades are not double-counted."""
    # ---- 2026-09-09 DUPLICATE-CLOSE GUARD ----
    # Seen live: FET-USDT was journalled TWICE from ONE position - 9:12 PM "closed"
    # +0.57R and 11:11 PM "signal-exit" +0.79R, with a startup re-adopt at 9:21 PM in
    # between. The first close removed the trade from the book and journalled it, but the
    # position was still open on the exchange, so the next restart re-adopted it and it
    # was journalled a second time. Both entries land in daily_trades, so the daily PnL
    # and every per-engine tally are inflated.
    # The guard keys on (symbol, entry, open_ts): a re-adopted position gets a NEW open_ts,
    # so a genuine second trade on the same coin is still journalled - only a repeat of the
    # SAME position within the window is dropped.
    try:
        _k = _journal_key(trade)
        _now = time.time()
        for _old in [k for k, v in _journalled_keys.items() if _now - v > _JOURNAL_DEDUP_SECONDS]:
            _journalled_keys.pop(_old, None)
        if _k in _journalled_keys:
            print(f"[JOURNAL DEDUP] {trade.get('symbol')} already journalled - skipping duplicate")
            return
        _journalled_keys[_k] = _now
    except Exception as e:
        print(f"[JOURNAL DEDUP ERROR] {e}")
    try:
        daily_trades.append(trade)
    except Exception as e:
        print(f"[DAILY SUMMARY APPEND ERROR] {e}")
    sign = "+" if trade.get("pnl", 0) > 0 else ""
    r_line = ""
    if "exit_r" in trade:
        rs = "+" if trade.get("exit_r", 0) > 0 else ""
        r_line = "Closed: " + rs + str(trade.get("exit_r", 0)) + "R\n"
    send_journal(
        "Trade Closed [" + trade.get("label", "?") + "] - " + trade["symbol"] + "\n"
        "------------------------------\n"
        "Side  : " + trade["side"] + "\nEntry : " + str(trade["entry"]) + "\n"
        "Result: " + trade.get("result", "?") + "\n"
        + ("Exit  : " + str(trade["exit_px"]) + "\n" if trade.get("exit_px") else "")
        + r_line +
        "PnL   : " + sign + str(trade.get("pnl", 0)) + " USDT\n"
        "------------------------------\nNiti Journal"
    )


# ==================== LEVERAGE ====================
LIQ_SAFETY = float(os.environ.get("LIQ_SAFETY", 0.80))   # stop may use at most 80% of the distance to liquidation


def safe_leverage(symbol, want, stop_pct):
    """2026-10-04: highest leverage <= `want` whose liquidation distance (~1/lev) stays
    clear of the stop: lev <= LIQ_SAFETY / stop_pct. Never below 1x, never above the
    symbol's exchange maximum."""
    try:
        cap = int(LIQ_SAFETY / stop_pct) if stop_pct > 0 else int(want)
    except Exception:
        cap = int(want)
    lev = max(1, min(int(want), cap, int(symbol_max_lev.get(symbol, want) or want)))
    return lev


def get_fast_leverage(symbol):
    max_lev = symbol_max_lev.get(symbol, 20)
    calc = int(max_lev * 0.20)
    lev = max(calc, 10)
    return min(lev, max_lev)


_ISO_DONE = set()


def set_isolated_margin(symbol):
    """2026-12-07: USELESS / WLFI were opened in CROSS margin, so the isolated-margin top-up after the
    leverage fix failed ("not in Isolated Margin Mode") and one bad coin could pull the whole account.
    Every symbol is switched to ISOLATED once before its first leverage change (BingX refuses the switch
    while a position or order is open on that coin - harmless, retried next time)."""
    if symbol in _ISO_DONE:
        return
    try:
        r = requests.post(BASE_URL + "/openApi/swap/v2/trade/marginType",
                          params=build_signed_params({"symbol": symbol, "marginType": "ISOLATED"}),
                          headers={"X-BX-APIKEY": API_KEY}, timeout=10).json()
        if r.get("code") == 0 or "isolated" in str(r.get("msg", "")).lower() or "no need" in str(r.get("msg", "")).lower():
            _ISO_DONE.add(symbol)
        else:
            print(f"[MARGIN TYPE] {symbol}: {r}")
    except Exception as e:
        print(f"[MARGIN TYPE] {symbol}: {e}")


def set_leverage_api(symbol, lev):
    set_isolated_margin(symbol)
    try:
        url = BASE_URL + "/openApi/swap/v2/trade/leverage"
        for side in ["LONG", "SHORT"]:
            params = build_signed_params({"symbol": symbol, "side": side, "leverage": lev})
            requests.post(url, params=params, headers={"X-BX-APIKEY": API_KEY}, timeout=10)
    except Exception as e:
        print(f"[LEVERAGE ERROR] {symbol}: {e}")


# ==================== ORDER PLACEMENT ====================
def place_market_order(symbol, side, qty, pos_side):
    url = BASE_URL + "/openApi/swap/v2/trade/order"
    params = build_signed_params({
        "symbol": symbol, "side": side,
        "positionSide": pos_side, "type": "MARKET", "quantity": qty,
    })
    r = requests.post(url, params=params, headers={"X-BX-APIKEY": API_KEY}, timeout=10).json()
    oid = r.get("data", {}).get("order", {}).get("orderId", "N/A")
    if oid == "N/A":
        print(f"[ORDER FAIL] {symbol} {side} qty={qty} positionSide={pos_side} - BingX: {r}")
    return oid


def place_sl_order(symbol, close_side, pos_side, sl_price, qty):
    url = BASE_URL + "/openApi/swap/v2/trade/order"
    params = build_signed_params({
        "symbol": symbol, "side": close_side, "positionSide": pos_side,
        "type": "STOP_MARKET", "stopPrice": px_round(symbol, sl_price), "quantity": qty,
        "workingType": "CONTRACT_PRICE",   # 2026-10-25: was MARK_PRICE - mark lags last price on thin pumping coins, stop fired late -> loss far beyond 1R
    })
    r = requests.post(url, params=params, headers={"X-BX-APIKEY": API_KEY}, timeout=10).json()
    print(f"[SL] {symbol}: {r}")
    return r.get("data", {}).get("order", {}).get("orderId", "N/A")


def place_tp_order(symbol, close_side, pos_side, tp_price, qty):
    url = BASE_URL + "/openApi/swap/v2/trade/order"
    params = build_signed_params({
        "symbol": symbol, "side": close_side, "positionSide": pos_side,
        "type": "TAKE_PROFIT_MARKET", "stopPrice": px_round(symbol, tp_price), "quantity": qty,
        "workingType": "CONTRACT_PRICE",
    })
    r = requests.post(url, params=params, headers={"X-BX-APIKEY": API_KEY}, timeout=10).json()
    oid = r.get("data", {}).get("order", {}).get("orderId", "N/A")
    if oid == "N/A":
        # Log the FULL response - this failure used to be swallowed silently, which is
        # how positions ended up live with no TP on the exchange (US-USDT 2026-07-16:
        # price blew past 2R and nothing filled, no BE move, profit round-tripped).
        print(f"[TP FAIL] {symbol} {close_side} qty={qty} stop={tp_price} - BingX: {r}")
    return oid


def place_tp_limit_order(symbol, close_side, pos_side, tp_price, qty):
    """2026-09-29: TP as a resting LIMIT on the close side (maker, no slippage).
    Hedge mode: close_side + positionSide can only reduce the position."""
    url = BASE_URL + "/openApi/swap/v2/trade/order"
    params = build_signed_params({
        "symbol": symbol, "side": close_side, "positionSide": pos_side,
        "type": "LIMIT", "price": px_round(symbol, tp_price), "quantity": qty,
        "timeInForce": "GTC",
    })
    r = requests.post(url, params=params, headers={"X-BX-APIKEY": API_KEY}, timeout=10).json()
    oid = r.get("data", {}).get("order", {}).get("orderId", "N/A")
    if oid == "N/A":
        print(f"[TP-LIMIT FAIL] {symbol} {close_side} qty={qty} price={tp_price} - BingX: {r}")
    return oid


def place_tp_limit_guarded(symbol, close_side, pos_side, tp_price, qty, label=""):
    """LIMIT TP with one retry; falls back to the TAKE_PROFIT_MARKET path if both fail."""
    tp_id = place_tp_limit_order(symbol, close_side, pos_side, tp_price, qty)
    if tp_id and tp_id != "N/A":
        return tp_id
    time.sleep(1)
    tp_id = place_tp_limit_order(symbol, close_side, pos_side, tp_price, qty)
    if tp_id and tp_id != "N/A":
        return tp_id
    print(f"[TP-LIMIT] {symbol} {label} limit TP failed twice - falling back to TP-market")
    return place_tp_guarded(symbol, close_side, pos_side, tp_price, qty, label=label)


def place_tp_guarded(symbol, close_side, pos_side, tp_price, qty, label=""):
    """Place a TP order with one retry (mirrors place_sl_guarded). Returns tp_id,
    or "N/A" if BOTH attempts failed - caller keeps the position (SL still protects
    it) but the user MUST be alerted so they can set the TP manually."""
    tp_id = place_tp_order(symbol, close_side, pos_side, tp_price, qty)
    if tp_id and tp_id != "N/A":
        return tp_id
    time.sleep(1)
    tp_id = place_tp_order(symbol, close_side, pos_side, tp_price, qty)
    if tp_id and tp_id != "N/A":
        print(f"[TP RETRY OK] {symbol} {label} placed on 2nd attempt")
        return tp_id
    send_tg(f"⚠️ {symbol}: {label} TP order FAILED twice (target {tp_price}) - position is SL-protected but has NO take-profit on the exchange. Set it manually NOW.")
    return "N/A"


def cancel_order(symbol, order_id):
    """NOTE: verify this endpoint/method against current BingX docs before relying
    on it live - it has not been tested against the real API in this conversation."""
    try:
        url = BASE_URL + "/openApi/swap/v2/trade/order"
        params = build_signed_params({"symbol": symbol, "orderId": order_id})
        r = requests.delete(url, params=params, headers={"X-BX-APIKEY": API_KEY}, timeout=10).json()
        return r
    except Exception as e:
        print(f"[CANCEL ERROR] {symbol} {order_id}: {e}")
        return None


def check_order_status(order_id, symbol):
    try:
        params = build_signed_params({"symbol": symbol, "orderId": order_id})
        url = BASE_URL + "/openApi/swap/v2/trade/order"
        r = requests.get(url, params=params, headers={"X-BX-APIKEY": API_KEY}, timeout=10).json()
        return r.get("data", {}).get("order", {}).get("status", "")
    except Exception:
        return ""


def get_fill_price(order_id, symbol, fallback=0.0):
    """Actual average fill price for an order, for accurate PnL - falls back to the
    nominal signal-time price if the exchange hasn't got it yet or the call fails."""
    try:
        params = build_signed_params({"symbol": symbol, "orderId": order_id})
        url = BASE_URL + "/openApi/swap/v2/trade/order"
        r = requests.get(url, params=params, headers={"X-BX-APIKEY": API_KEY}, timeout=10).json()
        avg = float(r.get("data", {}).get("order", {}).get("avgPrice", 0) or 0)
        return avg if avg > 0 else fallback
    except Exception:
        return fallback


def get_available_margin():
    """Available USDT margin from BingX. Returns None if the call fails -
    callers must treat None as 'unknown, proceed' so a flaky balance endpoint
    can never freeze all trading."""
    try:
        params = build_signed_params({})
        url = BASE_URL + "/openApi/swap/v2/user/balance"
        r = requests.get(url, params=params, headers={"X-BX-APIKEY": API_KEY}, timeout=10).json()
        bal = r.get("data", {}).get("balance", {})
        if isinstance(bal, list):
            bal = next((b for b in bal if b.get("asset") == "USDT"), bal[0] if bal else {})
        # 2026-10-07: a real 0 used to come back as None ("unknown, proceed"), so the
        # order went to BingX and was rejected silently. Now 0 is 0; only a missing
        # field / failed call is None.
        if not isinstance(bal, dict) or "availableMargin" not in bal:
            return None
        return max(0.0, float(bal.get("availableMargin") or 0))
    except Exception:
        return None


def get_balance():
    """Total USDT equity (available + margin already committed). Used for the shared
    margin budget so the cap does not shrink as trades open. None on failure."""
    try:
        params = build_signed_params({})
        url = BASE_URL + "/openApi/swap/v2/user/balance"
        r = requests.get(url, params=params, headers={"X-BX-APIKEY": API_KEY}, timeout=10).json()
        bal = r.get("data", {}).get("balance", {})
        if isinstance(bal, list):
            bal = next((b for b in bal if b.get("asset") == "USDT"), bal[0] if bal else {})
        eq = float(bal.get("equity", 0) or bal.get("balance", 0) or 0)
        return eq if eq > 0 else None
    except Exception:
        return None


def get_open_positions(strict=False):
    """All non-zero open positions from BingX. Returns a list of
    {symbol, pos_side, amt(>0), avg}. Empty list on failure (never raises); strict=True: None on failure."""
    try:
        params = build_signed_params({})
        url = BASE_URL + "/openApi/swap/v2/user/positions"
        r = requests.get(url, params=params, headers={"X-BX-APIKEY": API_KEY}, timeout=10).json()
        if strict and not isinstance(r.get("data"), list):
            return None
        out = []
        for p in r.get("data", []) or []:
            try:
                amt = abs(float(p.get("positionAmt", 0) or 0))
            except Exception:
                amt = 0
            if amt <= 0:
                continue
            out.append({
                "symbol":   p.get("symbol", ""),
                "pos_side": (p.get("positionSide", "") or "").upper(),
                "amt":      amt,
                "avg":      float(p.get("avgPrice", 0) or 0),
                "lev":      float(p.get("leverage", 0) or 0),
                "margin":   float(p.get("initialMargin", 0) or p.get("margin", 0) or 0),
                # 2026-12-26: crossed margin = opened by NS4 (B10 on the VM); this bot opens isolated only
                "cross":    str(p.get("isolated")).lower() == "false",
                "upl":      float(p.get("unrealizedProfit", 0) or 0),
            })
        return out
    except Exception as e:
        print(f"[POSITIONS ERROR] {e}")
        return None if strict else []


def confirm_liquidated(symbol, trade):
    """A tracker saw `symbol` missing from the per-cycle open-position set and neither
    TP nor SL is filled -> it LOOKS liquidated. But an empty/short positions response
    can also be a transient BingX API hiccup, so before we journal a real liquidation we
    double-check the exchange's OPEN ORDERS for this symbol. If the position were truly
    liquidated, BingX auto-cancels its resting SL/TP, so NO stop/target order remains.
    If our SL (or TP) order is still sitting there, the position is still open and the
    positions call simply lied -> NOT liquidated, skip this cycle. This removes the old
    single-open-trade blind spot without ever false-flagging on an API glitch."""
    try:
        sl_id, _sl_px, tp_id, _tp_px = get_open_orders_for(symbol)
        # Any of our brackets still alive on the exchange => position still open.
        if sl_id or tp_id:
            return False
        return True
    except Exception as e:
        # Could not verify -> be safe, do NOT liquidate this cycle.
        print(f"[LIQ CONFIRM ERROR] {symbol}: {e}")
        return False


def journal_liquidation(trade, label):
    """A tracked position vanished from the exchange without our TP or SL filling ->
    BingX liquidated it (isolated margin hit 100%). Journal the REAL outcome instead
    of the fake 'TimeExit' the old code produced at the 4h mark with a stale in-memory
    entry price. Realized loss on a liquidation is the whole margin at risk, i.e. the
    trade's risk_usdt (the SL sat at -1R; a liquidation is at least that bad). We report
    -risk_usdt as a faithful, non-optimistic figure rather than guessing the exact
    liquidation fill.  Cancels any leftover SL/TP so no orphan orders remain."""
    try:
        symbol = trade.get("symbol", "?")
        for oid_key in ("sl_id", "tp_id"):
            if trade.get(oid_key):
                try:
                    cancel_order(symbol, trade[oid_key])
                except Exception:
                    pass
        risk_usdt = trade.get("risk_usdt")
        if risk_usdt is None:
            # fall back to strategy default via risk_dist * qty if present
            rd = trade.get("risk_dist", 0)
            qty = trade.get("total_qty", trade.get("remaining_qty", 0))
            risk_usdt = round(rd * qty, 2) if (rd and qty) else 0.0
        trade["pnl"]    = -abs(round(risk_usdt, 2))
        trade["result"] = "Liquidated"
        trade["exit_r"] = round(trade["pnl"] / risk_usdt, 2) if risk_usdt else -1.0
        trade["label"]  = label
        journal_closed_trade(trade)
        t2_loss_until[symbol] = time.time() + T2_LOSS_COOLDOWN_DAYS * 86400  # liquidation = a loss: ban this coin for N days (applies to any engine; harmless for non-T2)
        send_tg(f"⚠️ {label} {symbol}: position LIQUIDATED on exchange (no TP/SL fill). "
                f"Logged as Liquidated, realized ~{trade['pnl']} USDT. Check margin.")
        print(f"[LIQUIDATION] {label} {symbol} pnl={trade['pnl']}")
    except Exception as e:
        print(f"[LIQUIDATION JOURNAL ERROR] {e}")


def get_open_orders_for(symbol):
    """Open orders for one symbol, split into the first STOP_MARKET and the first
    TAKE_PROFIT_MARKET found -> (sl_id, sl_price, tp_id, tp_price). Any may be None."""
    sl_id = sl_price = tp_id = tp_price = None
    try:
        params = build_signed_params({"symbol": symbol})
        url = BASE_URL + "/openApi/swap/v2/trade/openOrders"
        r = requests.get(url, params=params, headers={"X-BX-APIKEY": API_KEY}, timeout=10).json()
        orders = r.get("data", {}).get("orders", []) or []
        for od in orders:
            otype = str(od.get("type", "")).upper()
            oid   = od.get("orderId")
            try:
                stop = float(od.get("stopPrice", 0) or 0)
            except Exception:
                stop = 0
            if otype == "STOP_MARKET" and sl_id is None:
                sl_id, sl_price = oid, stop
            elif otype == "TAKE_PROFIT_MARKET" and tp_id is None:
                tp_id, tp_price = oid, stop
            elif otype == "LIMIT" and tp_id is None:
                # 2026-09-29: LIMIT TPs (tp_limit engines). Close side only: SELL on a
                # LONG position or BUY on a SHORT position. Entry limits are the opposite.
                _sd = str(od.get("side", "")).upper(); _ps = str(od.get("positionSide", "")).upper()
                if (_sd == "SELL" and _ps == "LONG") or (_sd == "BUY" and _ps == "SHORT"):
                    try:
                        tp_id, tp_price = oid, float(od.get("price", 0) or 0)
                    except Exception:
                        pass
    except Exception as e:
        print(f"[OPEN ORDERS ERROR] {symbol}: {e}")
    return sl_id, sl_price, tp_id, tp_price


def adopt_positions_on_start():
    """Run ONCE at startup. All engine state is in-memory, so a Render restart/redeploy
    forgets every open position.

    2026-08-24 REWRITE. The old version adopted ONLY LONG positions and handed them to the
    retired block-based Tight 2 tracker. Every engine now running (T1, T2, T3) is
    predominantly SHORT, so in practice a restart orphaned essentially every live trade:
    its SL/TP survived on the exchange (no liquidation risk), but the bot no longer knew
    about it, which meant NO time-stop (margin locked indefinitely) and NO slot accounting
    (the engine could re-fill all its slots on top of the forgotten position). Observed live
    on 2026-08-24: T1 held one position from 10:47, the service restarted at 12:28, and the
    position kept running untracked.

    Now: BOTH sides are adopted, into the rev (Tight 1) tracker, which handles long and short
    and applies the time-stop. Notes on the deliberate simplifications:
      - Engine attribution is not recoverable from the exchange (a T1/T2/T3 short looks
        identical), so everything lands in Tight 1. That is fine: the tracker only needs
        entry/SL/TP/qty to manage and journal the trade, and all_open_symbols() then keeps
        every other engine off that coin.
      - open_ts is set to NOW, not to the real entry time (which is unknown after a restart).
        The time-stop therefore restarts from adoption - conservative, never premature.
      - risk_usdt is computed from the REAL distance to the stop x qty, so PnL reporting on
        the adopted trade is honest rather than assuming the flat $5.
    """
    try:
        positions = get_open_positions()
    except Exception as e:
        print(f"[ADOPT ERROR] {e}")
        return
    if not positions:
        print("[ADOPT] no open positions on BingX to re-adopt")
        return
    tracked = all_open_symbols()
    _own = _owner_map_load()      # 2026-09-09: real engine attribution across a restart
    adopted = 0
    lines = []
    now = time.time()
    for p in positions:
        sym, amt, avg = p["symbol"], p["amt"], p["avg"]
        if not sym or amt <= 0 or avg <= 0:
            continue
        if sym in tracked:
            continue
        if ns4_is_vm(p, tracked):           # 2026-12-26: NS4 (B10 on the VM) manages it; no adoption, no stop on its BTC hedge
            NS4V["pos"][sym] = p
            print(f"[ADOPT] {sym} {p['pos_side']} belongs to NS4 on the VM - left alone")
            continue
        is_long = (p["pos_side"] == "LONG")
        side       = "BUY"  if is_long else "SELL"
        pos_side   = "LONG" if is_long else "SHORT"
        close_side = "SELL" if is_long else "BUY"

        sl_id, sl_price, tp_id, tp_price = get_open_orders_for(sym)

        # No stop on the exchange -> place a protective one immediately. A position with no
        # stop is the one situation that can actually blow up the account.
        if sl_id is None:
            fallback_sl = round(avg * (0.95 if is_long else 1.05), 6)
            sl_id = place_sl_guarded(sym, close_side, pos_side, fallback_sl, amt)
            sl_price = fallback_sl
            if sl_id is None:
                send_tg("\u26a0\ufe0f ADOPT WARNING - " + sym + " " + pos_side +
                        " has NO stop-loss on the exchange and one could NOT be placed. "
                        "Set an SL manually NOW.")
            else:
                send_tg("ADOPT - " + sym + " " + pos_side + " had no SL - placed a protective 5% stop at "
                        + str(fallback_sl))

        if not sl_price or sl_price <= 0:
            sl_price = round(avg * (0.95 if is_long else 1.05), 6)
        risk_dist = abs(avg - sl_price)
        if risk_dist <= 0:
            risk_dist = avg * 0.05
        risk_usdt = round(risk_dist * amt, 2) or REV_RISK_USDT

        # If there is no TP on the exchange, leave tp as None - rev_track_trades reconciles
        # on the position disappearing and on the time-stop either way.
        rev_open_trades["adopt-" + sym] = {
            "symbol": sym, "side": side, "pos_side": pos_side, "close_side": close_side,
            "entry": avg, "entry_fill": avg,
            "sl": sl_price, "tp": tp_price if tp_price else None,
            "sl_id": sl_id, "tp_id": tp_id,
            "total_qty": amt, "risk_usdt": risk_usdt,
            "open_ts": now, "gone_strikes": 0,
            "label": _own.get(sym, {}).get("label", "ADOPTED") + " (adopted)",
            "eng_tag": _own.get(sym, {}).get("tag", "adopt"), "adopted": True,
            "time": datetime.now(timezone.utc).strftime("%H:%M UTC"),
        }
        # 2026-10-07: real margin from BingX (budget used to see 0 for adopted trades) and
        # route the trade back to the engine that owns it, so it keeps that engine's exit
        # rules (T1 LONG 90d trail etc.) instead of the old Tight 1 48h tracker.
        _rec = rev_open_trades.pop("adopt-" + sym)
        _mg = p.get("margin") or 0
        if not _mg:
            _lv = p.get("lev") or 3
            _mg = amt * avg / max(_lv, 1)
        _rec["margin_used"] = round(float(_mg), 2)
        _rec["qty"] = amt
        _rec["no_tp"] = not tp_price
        try:
            _ae = _adopt_engine(_own.get(sym, {}).get("tag"), is_long, avg, sl_price)
        except Exception as _e:
            print(f"[ADOPT ROUTE] {sym} {_e}")
            _ae = None
        if _ae is not None:
            _rec["label"] = _ae["name"] + " (adopted)"
            _rec["eng_tag"] = _ae["tag"]
            _ae["open"]["adopt-" + sym] = _rec
        else:
            rev_open_trades["adopt-" + sym] = _rec
        adopted += 1
        lines.append(sym + " " + pos_side + " qty " + str(amt) + " | SL " + str(sl_price) +
                     (" | TP " + str(tp_price) if tp_price else " | no TP on exchange") +
                     " -> " + _rec["label"] + " | margin $" + str(_rec["margin_used"]))

    print(f"[ADOPT] re-adopted {adopted} position(s) into their engine books")
    if lines:
        send_tg("STARTUP RE-ADOPT\n------------------------------\n" + "\n".join(lines) +
                "\n------------------------------\nConcurrency caps and the time-stop now account for these.")


def place_sl_guarded(symbol, close_side, pos_side, sl_price, qty):
    """Place an SL order with one retry. Returns sl_id, or None if BOTH attempts
    failed - caller MUST then emergency-close the position rather than leave it
    naked (root cause suspected in the CRV-USDT TimeExit-instead-of-SL incident)."""
    sl_id = place_sl_order(symbol, close_side, pos_side, sl_price, qty)
    if sl_id and sl_id != "N/A":
        return sl_id
    time.sleep(1)
    sl_id = place_sl_order(symbol, close_side, pos_side, sl_price, qty)
    if sl_id and sl_id != "N/A":
        return sl_id
    return None


# ==================== EXTRA INDICATOR: WILDER RSI ====================


# ==================== TIGHT 1: DORMANT AWAKENING (added 2026-07-19) ====================
# Catches BANK-USDT-class multi-day runners at the START of the move, which Tight 2
# structurally cannot: Tight 2's 3-day average baseline gets inflated by the pump
# itself, so by day 2-3 of a run the 20x spike test is unhittable. Tight 1 instead
# asks the Stock-Niti question directly: "was this coin ASLEEP, and did it just
# WAKE UP?" Three layers:
#   1. Dormancy scan (every 4h, daily candles): coin traded in a +/-15% close band
#      for T3_DORMANCY_DAYS days with NO volume day above 3x the MEDIAN -> watchlist.
#      Median (not mean) is the whole point - one weird day cannot poison it.
#   2. Awakening check (every 5 min on the watchlist): today's live daily volume
#      >= 7x the dormant median AND a closed 1h candle outside the dormant range.
#   3. Entry (15m): NO chasing the awakening candle. Wait for the first pullback
#      (>=3 candles without a new extreme, or a >=1x ATR retrace), then enter on
#      the break of that mini-consolidation. SL beyond the pullback extreme.
# Exit is where the 2k+ trades live: NO fixed TP. BE at 2R, then from 4R onward the
# SL trails peak-minus-2R (peak tracked LIVE every 30s pass, not on candle closes -
# a wick to 7R must ratchet the trail even if the candle closes lower).
# Expectations (agreed with Faisal 2026-07-19): 0-3 signals/week, some fake
# awakenings will hit SL, one real runner pays for the month. Runs fully alongside
# Tight 2 + Fast; nothing above this section changed for T3.

T3_MIN_QUOTE_VOL          = float(os.environ.get("T3_MIN_QUOTE_VOL", 1_000_000)) # 2026-08-11: 300k->1M. Structure SL has small risk-dist so slippage hurts proportionally MORE; 1M floor cuts thin-coin slippage while keeping 9.9 trades/wk (3M would halve to 6.4). Slippage protection for the tight structure stop.
T3_MAX_SYMBOLS            = int(os.environ.get("T3_MAX_SYMBOLS", 600))
T3_MAX_WATCHLIST          = int(os.environ.get("T3_MAX_WATCHLIST", 150))         # keep the TIGHTEST bands if more qualify - the most compressed springs
T3_DORMANCY_DAYS          = int(os.environ.get("T3_DORMANCY_DAYS", 5))
T3_DORMANCY_RANGE_PCT     = float(os.environ.get("T3_DORMANCY_RANGE_PCT", 25.0)) # total close band width = +/-15% around mid
T3_DORMANCY_VOL_SPIKE_MAX = float(os.environ.get("T3_DORMANCY_VOL_SPIKE_MAX", 3.0))   # any day >3x median inside the window = already awakened earlier, not dormant
T3_AWAKE_VOL_MULT         = 1.5      # 2026-08-10 PnL: 2x->1.5x nearly doubles trades (7.7->13.4/wk), meanR unchanged +1.5, holdout strong
T3_DORMANCY_SCAN_SECONDS  = int(os.environ.get("T3_DORMANCY_SCAN_SECONDS", 14400))   # rebuild watchlist every 4h (1 daily-candle request per symbol)
T3_AWAKE_CHECK_SECONDS    = int(os.environ.get("T3_AWAKE_CHECK_SECONDS", 300))
T3_SETUP_EXPIRY_SECONDS   = int(os.environ.get("T3_SETUP_EXPIRY_SECONDS", 172800))   # 48h to form a pullback entry after the awakening, else skip
T3_PULLBACK_MIN_CANDLES   = int(os.environ.get("T3_PULLBACK_MIN_CANDLES", 3))
T3_PULLBACK_ATR_MULT      = float(os.environ.get("T3_PULLBACK_ATR_MULT", 1.0))   # OR a retrace this deep counts as a pullback even before 3 candles
T3_MAX_SL_ATR_MULT        = float(os.environ.get("T3_MAX_SL_ATR_MULT", 3.0))     # entry-to-SL wider than this x ATR(15m) = awakening already too extended, skip
T3_BE_TRIGGER_R           = float(os.environ.get("T3_BE_TRIGGER_R", 2.0))
T3_TRAIL_START_R          = float(os.environ.get("T3_TRAIL_START_R", 4.0))       # 2R-4R: BE only, deliberately NO trail - the runner gets room to breathe
T3_TRAIL_GAP_R            = float(os.environ.get("T3_TRAIL_GAP_R", 2.0))         # trail SL = live peak R minus this
T3_TRAIL_STEP_R           = float(os.environ.get("T3_TRAIL_STEP_R", 0.5))        # only re-place the exchange SL when it improves by >=0.5R - not every 30s tick
T3_COOLDOWN_SECONDS       = int(os.environ.get("T3_COOLDOWN_SECONDS", 604800))   # 7 days per coin after a signal fires, win or lose
T3_MAX_CONCURRENT_TRADES  = 2      # hardcoded for $100 account (2026-07-18 sizing policy)
T3_RISK_USDT              = 5.0    # 2026-08-05: 2->5 per Faisal. $100 acct, ~5% risk/trade. margin follows ~$6-10 (SL at structure, NOT moved in to inflate margin).
T3_LEVERAGE               = int(os.environ.get("T3_LEVERAGE", 10))   # 10x not 20x - $300k-liquidity pairs, wider structural SLs
T3_MAX_MARGIN_USDT        = 60.0   # 2026-08-05: 25->60 so a $5-risk trade with a wide (structure) SL is never shrunk by the margin cap below its intended risk
T3_ATR_LEN                = 14
T3_SL_ATR_BUFFER_MULT     = 0.3
T3_CHASE_SL_ATR_MULT      = float(os.environ.get("T3_CHASE_SL_ATR_MULT", 1.5))   # 2026-07-30 chase: SL = entry -/+ 1.5xATR(15m). Tune-swept best (1.0/2.0/2.5 all worse), holdout-OK.
# ---- 2026-08-10 DELAYED-ENTRY + CONFLUENCE ----
T3_DELAY_MAX_DAYS         = int(os.environ.get("T3_DELAY_MAX_DAYS", 10))          # wait up to 10 days after awakening for a confirmation day
T3_DELAY_SL_ATR_MULT      = float(os.environ.get("T3_DELAY_SL_ATR_MULT", 2.0))    # (legacy ATR stop; superseded by structure SL below, kept as the min-floor multiplier)
T3_STRUCT_SL_MIN_ATR      = float(os.environ.get("T3_STRUCT_SL_MIN_ATR", 1.0))    # 2026-08-11 STRUCTURE SL: stop at confirmation-day low, but at least this x ATR15 away (avoids too-tight noise stops). Backtest: win 48->77%, meanR +1.69->+3.34, holdout A+3.28/B+3.40. THE big Tight-1 fix.
T3_CONF_RISK_USDT         = float(os.environ.get("T3_CONF_RISK_USDT", 10.0))      # confluence trade (T1+T2 agree same coin/dir within 5d) risk = $10
T3_CONF_WINDOW_SEC        = int(os.environ.get("T3_CONF_WINDOW_SEC", 432000))     # 5 days
recent_signals = {}   # symbol -> {"side","ts"} : shared T1/T2 signal log for confluence
def record_signal(symbol, side):
    recent_signals[symbol] = {"side": side, "ts": time.time()}
def is_confluence(symbol, side):
    s = recent_signals.get(symbol)
    return bool(s) and s["side"] == side and (time.time() - s["ts"]) <= T3_CONF_WINDOW_SEC

# 2026-08-11 TIME-STOP: no Tight-1/Tight-2 trade holds margin longer than this. Backtest: 100% of
# T1 & T2 wins hit TP within 3 days (most within 1-2); a trade still open at 2 days won't reach TP
# and just locks margin (e.g. ETHFI). Closing at 2d keeps win/PnL intact (verified: 2d-stop = same
# sumR as no-stop) while freeing the slot. Longs/shorts both.
TIGHT_MAX_HOLD_SECONDS   = int(os.environ.get("TIGHT_MAX_HOLD_SECONDS", 172800))   # 2 days
T3_FIXED_TP_R             = float(os.environ.get("T3_FIXED_TP_R", 8.0))          # 2026-08-11: 6R->8R with STRUCTURE SL. Tight structure stop = small risk-dist = more R per win; backtest win 75% meanR +3.9 sumR1820 (vs TP6 win77%/+3.34). Visible reduce-only TP.
T3_SLIP_ALERT_PCT         = float(os.environ.get("T3_SLIP_ALERT_PCT", 0.3))      # 2026-07-30: log+alert only (NO auto-skip yet) if entry fill is >this% from signal px. Collect 2-3wk live slip, then decide a skip threshold.

# ==================== TIGHT 2 (Trapped-Block Fade, SHORT) ====================
# /start /stop controls this engine (Tight 2). 2026-08-12: Crash Fade + RSI fully removed.
# Concept (only survivor of 4 discretionary docs): SHORT a prior high-volume
# "trapped block" resistance when price returns up into it on declining volume
# (demand exhaustion). Backtest (15m 8mo, band5/dump18, TP4/buf1.0/exh0.8):
# max2 win 52% $144 DD -$8; holdout A+1.51/B+1.09; random -0.445; 8/9 months+.
T2_RET_BAND_PCT           = 6.0    # HARDCODED. wider retest zone raises win 50->54%
T2_DUMP_PCT               = 14.0   # 2026-08-17: 18->14 (holdout-verified, test>=train, 9/9mo). 18% dump is rare in calm markets = block feedstock dried up. 14% forms more blocks, edge nearly intact (2.05R->1.85R base), ~more trades. Do NOT go below 12 (weakens).
T2_DUMP_LOOKAHEAD_DAYS    = 3      # 2026-08-17: 5->3. BIGGEST find - raises BOTH meanR AND win (LA3 lifts base ~2.25R->2.78R, win ->81%, holdout-verified) AND shrinks the always-blind confirm window from 5d to 3d (helps "no recent trades" too). Do NOT combine with TP5 (81% win does not survive that combo).
T2_VOL_SPIKE              = 1.5    # 2026-08-17: 1.3->1.5 (small clean gain, holdout-verified). Cleaner blocks; slightly fewer but stronger. Combined LA3+vol1.5+TP4 cap3 = 2.27R test2.31/win75-76% 9/9mo.  [was 1.3 with 3M floor+DD filter]
T2_MAX_DRAWDOWN_PCT       = float(os.environ.get("T2_MAX_DRAWDOWN_PCT", 0.35))   # 2026-08-16: 0.15->0.35 (bear-trap fix). DD15 killed ~100% of longs in a downtrend (every coin >15% below 60d high) -> short-only -> account $80->$40. DD35 restores long/short balance; holdout A+0.20/B+0.16, recent-bear positive.  [was 0.30->0.15.] Demand-LONG only works on STRONG coins near their 60d high. Feature analysis: coin 5-15% below high = win 74%, but 15-30% below = win 45% (support breaks on downtrend coins). Tightening to 15% raises LONG win 47->62% and overall win 52->62%, PnL $669->$1054, 9/9 months+, holdout A67%/B66%. Keeps both-sides (bull-run safe). SHORT unaffected.
T2_VOL_EXHAUSTION         = 0      # HARDCODED. DISABLED (0=off) - exh0.8 killed 87% of signals
T2_SL_ATR_BUF             = 0.5    # HARDCODED. SL nearer level = more R per move
T2_TP_R                   = 4.0    # 2026-08-17: 3->4 (holdout: TP3=1.89R/w77, TP4=2.25R/w74, TP5=2.65R/w74; TP4 chosen over TP5 - TP5 far target=longer holds, low patience). RR = 4:1.
T2_BLOCK_MAX_AGE_DAYS     = 14     # 2026-08-17: 7->14 (holdout-verified, edge intact, keeps more blocks alive in calm markets so fewer zero-trade stretches). Age barely affects meanR; DUMP% is the real trade lever.  [was 30->7]
T2_LONG_SIDE              = False  # 2026-08-20: OFF. The LONG demand-block leg WAS the old "T1"; under strict
                                   # no-lookahead timing it measured -0.211R (worse than random), so the T1 slot is
                                   # now the 24h-reversion engine below and T2 stays SHORT-only. Old note said both-sides (short resistance + long demand): 26.7 trades/wk $1049 vs short-only 10.4/wk $594, fully validated.
T2_ATR_LEN                = 14
T2_DORMANCY_DAYS          = 5      # trailing window for the block's baseline median volume
T2_BLOCK_SCAN_SECONDS     = 14400  # HARDCODED. rebuild block map every 4h
T2_ENTRY_CHECK_SECONDS    = 300    # HARDCODED. check entries every 5min
T2_COOLDOWN_SECONDS       = int(os.environ.get("T2_COOLDOWN_SECONDS", 14400))  # 2026-08-16: 6h->4h (ceiling push). fresh<7d+losscd5+cd4h = meanR+1.225 win50% vs cd6h +1.19/49%. Good coins recycle faster. Do NOT go below 4h (untested).  [was 24h->6h at 21600] 24h was over-strict - a coin returning to its block band 6h later is another valid fade being skipped. Backtest (TP2,DD15,cap2): 24h=10.9/wk $1088 -> 6h=15.6/wk $1666 (+43% trades, +53% PnL, win 63->60% ~unchanged, holdout A67%/B66% robust, 8/9 months+). Margin-safe (shared cap-2+conf still caps at 3 open). Do NOT go below 6h (untested).
T2_LOSS_COOLDOWN_DAYS     = int(os.environ.get("T2_LOSS_COOLDOWN_DAYS", 5))  # 2026-08-13: after a coin closes SL/Liquidated, ban THAT coin this many days (winners keep the 6h cooldown). Fixes the "same 2-3 losing coins on repeat" loop (PROM kept getting re-shorted every 6h and losing). Backtest same-pool: 6h-only win58%/$1477 -> +5d-loss-cd win71%/$2029, holdout A+0.742/B+0.727. A losing coin returns in 6h and loses again; a 5d ban forces the bot onto other coins.
T2_RISK_USDT              = 5.0    # 2026-08-05: 2->5 per Faisal (~5% risk on $100). SL stays at block level; size scales up, margin follows (~$6-10 typical).
T2_LEVERAGE               = 10     # HARDCODED
T2_MAX_MARGIN_USDT        = 60.0   # 2026-08-05: 25->60 so $5-risk + wide structure SL is never capped below intended risk
T2_MAX_SYMBOLS            = 250    # HARDCODED
T2_EXCLUDE_TOP_N          = 20     # 2026-08-17: 0->20. Top-20 $vol coins DO form/retest blocks but fewer & weaker (~1.82R vs ~2.05R for mid-liquid). Best bucket = 2M+ EXCLUDING top-20. get_liquid_symbols already sorts by $vol desc and slices [exclude_top_n:].
T2_MIN_QUOTE_VOL          = 2_000_000  # 2026-08-12: 3M->2M. Backtest: 2M recovers ~$120 vs 3M ($825 vs $704 cap2) with holdout still robust (A+1.09/B+0.89) and still excludes RIF-tier thin coins that slipped SL live. 3M was over-conservative; 2M is the sweet spot between live-slippage safety and PnL.

# Shared T1+T2 concurrency cap: on a $100 account both engines TOGETHER = 2 open.
# (Backtest: shared-max2 $534 DD-$33 is the best risk-adj; raise once balance grows.)
SHARED_MAX_CONCURRENT     = 3      # 2026-08-17: 4->3 (drawdown control on $200 acct). Backtest cap4 keeps edge (2.27R) but maxDD 4.1R->6.2R & worst-24h -6.2R & up to 4 concurrent losers; cap3 = maxDD 5.4R, ~43 trades/mo, edge intact. T1+T2 (swing) share these slots. T3 scalp has its OWN separate cap.  [was 2->4]
CONFLUENCE_EXTRA_SLOTS    = 1      # 2026-08-12: a CONFLUENCE trade (T1+T2 agree same coin+dir within 5d)
                                   # may open ONE dedicated slot BEYOND the 2 normal slots, so the bot's
                                   # highest-conviction trades are never dropped by the cap. Backtest cap2+1conf:
                                   # $966->$2285, win 42->46%, holdout A+$1030/B+$1320. Keep conf risk $10 (not higher)
                                   # on a small account - 3 open positions is the max margin exposure.

t2_auto_trade_enabled = False   # 2026-08-20: old block-based Tight 2 RETIRED (replaced by rev2). Hard-off.
t2_blocks       = {}    # symbol -> list of (resistance_level, formed_day_ms)
t2_open_trades  = {}    # order_id -> open Tight 2 fade trade
t2_last_fire    = {}    # symbol -> ts of last fired fade (normal 6h cooldown)
t2_loss_until   = {}    # symbol -> ts until which the coin is banned after an SL/Liquidation (loss cooldown)

t3_auto_trade_enabled = AUTO_RESUME_ON_START
t3_watchlist   = {}   # symbol -> dormancy info (dormant range + median vol), rebuilt every 4h
t3_watch       = {}   # symbol -> AWAKENED state machine (pullback tracking -> entry)
t3_open_trades = {}   # order_id -> trade dict (managed by track_t3_trades in the 30s loop)
# 2026-09-09: the T3 SLOT is refilled. The old HTF clean-break retest engine that used to
# live here is still disabled at build level (T3_ENGINE_ENABLED=0); the slot now runs a
# 10-day-low breakdown short, bear-gated. Its own books, kept separate from t3_open_trades
# so the retired engine can still be switched back on without a collision.
rev3_open_trades = {}
rev3_pending = {}
rev3_last_fire = {}
t3_cooldown    = {}   # symbol -> unix ts until which no new T3 signal may fire


def _median(vals):
    s = sorted(vals)
    n = len(s)
    if n == 0:
        return 0.0
    m = n // 2
    return s[m] if n % 2 else (s[m - 1] + s[m]) / 2


def t3_in_cooldown(symbol):
    until = t3_cooldown.get(symbol, 0)
    if until and time.time() < until:
        return True
    if until:
        t3_cooldown.pop(symbol, None)
    return False


def t3_symbol_has_open_trade(symbol):
    # cross-engine: block if ANY engine (T1/T2/CF) holds this symbol
    return symbol in all_open_symbols()


def t3_build_watchlist(all_symbols):
    """Dormancy scan: 1 daily-candle request per candidate symbol, every 4h.
    Replaces t3_watchlist wholesale. Symbols currently awakened, in trade or in
    cooldown are excluded up front. NCS tokenized stocks are ALWAYS excluded -
    equities are 'dormant' every single weekend, which would flood the list with
    guaranteed false setups."""
    global t3_watchlist
    symbols = get_liquid_symbols(all_symbols, min_quote_vol=T3_MIN_QUOTE_VOL, max_n=T3_MAX_SYMBOLS)
    symbols = [s for s in symbols if not s.startswith("NCS")]
    found = {}
    scanned = 0
    for sym in symbols:
        if api_backoff_active():
            print("[T3 DORMANCY] aborting scan - API backoff active")
            break
        if sym in t3_watch or t3_symbol_has_open_trade(sym) or t3_in_cooldown(sym):
            continue
        try:
            daily = get_candles(sym, limit=T3_DORMANCY_DAYS + 2, interval="1d")
            scanned += 1
            if len(daily) < T3_DORMANCY_DAYS + 1:
                continue   # too young a listing to have a dormancy history
            window = daily[:-1][-T3_DORMANCY_DAYS:]   # closed days only, live day excluded
            closes = [cl(c) for c in window]
            vols   = [v(c)  for c in window]
            if min(closes) < MIN_PRICE:
                continue
            med = _median(vols)
            if med <= 0:
                continue
            band_pct = (max(closes) - min(closes)) / min(closes) * 100
            if band_pct > T3_DORMANCY_RANGE_PCT:
                continue
            if max(vols) > med * T3_DORMANCY_VOL_SPIKE_MAX:
                continue
            found[sym] = {
                "dormant_high": max(h(c) for c in window),
                "dormant_low":  min(l(c) for c in window),
                "median_vol":   med,
                "band_pct":     band_pct,
                "ts":           time.time(),
            }
        except Exception as e:
            print(f"[T3 DORMANCY] {sym} error: {e}")
        time.sleep(0.25)
    if len(found) > T3_MAX_WATCHLIST:
        keep = sorted(found.items(), key=lambda kv: kv[1]["band_pct"])[:T3_MAX_WATCHLIST]
        found = dict(keep)
    t3_watchlist = found
    print(f"[T3 DORMANCY] scan done - {scanned} candidates checked, {len(found)} dormant coins on watchlist")


def t3_check_awakening(symbol, info):
    """Awakening test for one dormant watchlist symbol: today's LIVE daily volume
    >= T3_AWAKE_VOL_MULT x the dormant MEDIAN, and the last CLOSED 1h candle
    finished outside the dormant range. Both must hold in the same check."""
    try:
        daily = get_candles(symbol, limit=2, interval="1d")
        if not daily:
            return
        today_vol = v(daily[-1])
        ratio = today_vol / info["median_vol"] if info["median_vol"] > 0 else 0
        if ratio < T3_AWAKE_VOL_MULT:
            return
        h1 = get_candles(symbol, limit=3, interval="1h")
        if len(h1) < 2:
            return
        h1_close = cl(h1[-2])   # last CLOSED 1h candle
        side = None
        if h1_close > info["dormant_high"]:
            side = "BUY"
        elif h1_close < info["dormant_low"]:
            side = "SELL"
        if side is None:
            return
        t3_watch[symbol] = {
            "side": side, "awake_ts": time.time(),
            "expiry_ts": time.time() + T3_SETUP_EXPIRY_SECONDS,
            # CHASE (2026-07-30): no pullback wait. Enter at the CLOSE of the first
            # 15m candle that closes after the awakening, SL = T3_CHASE_SL_ATR_MULT x
            # ATR(15m). Backtest: chase +0.796R vs pullback +0.283R, holdout-verified.
            # Only 15m candles that CLOSE after this moment count.
            "last_processed_time": int(time.time() * 1000),
            "vol_ratio": ratio,
            "dormant_high": info["dormant_high"], "dormant_low": info["dormant_low"],
        }
        t3_watchlist.pop(symbol, None)
        print(f"[T3 AWAKENING] {symbol} {side} vol={ratio:.1f}x dormant median | 1h close {h1_close} outside range ({info['dormant_low']}-{info['dormant_high']})")
        send_tg(
            "TIGHT 1 AWAKENING - " + side + " - " + symbol + "\n------------------------------\n"
            "Dormant " + str(T3_DORMANCY_DAYS) + "d range: " + str(info["dormant_low"]) + " - " + str(info["dormant_high"]) + "\n"
            "Today vol: " + str(round(ratio, 1)) + "x dormant median (need " + str(T3_AWAKE_VOL_MULT) + "x) | 1h close: " + str(h1_close) + "\n"
            "Watching 15m for a pullback entry (window " + str(T3_SETUP_EXPIRY_SECONDS // 3600) + "h)"
            "\n------------------------------\nNiti Tight 1"
        )
    except Exception as e:
        print(f"[T3 AWAKE {symbol}] error: {e}")


def t3_fire_entry(symbol, st, entry_px, atr_now):
    """Entry signal for an awakened symbol. Fires the 7-day cooldown regardless of
    outcome (win, lose, skip - agreed 2026-07-19), applies the extension guard,
    then trades if allowed."""
    t3_watch.pop(symbol, None)
    t3_cooldown[symbol] = time.time() + T3_COOLDOWN_SECONDS
    side = st["side"]
    sl   = st["setup_sl"]
    risk = abs(entry_px - sl)
    if risk <= 0:
        return
    # NOTE: chase SL is a fixed 1.5xATR, so the old "entry-to-SL too extended" guard
    # can never trip and is removed. Oversized-candle skip was backtest-REJECTED
    # (every candle>NxATR filter cut PnL - big breakout candles ARE the runners).
    sl = round(sl, 6)
    record_signal(symbol, side)                       # log for confluence (T2 can see this)
    conf = is_confluence(symbol, side)                # True if T2 signalled same coin/dir within 5d
    risk_usdt = T3_CONF_RISK_USDT if conf else T3_RISK_USDT
    trade_status = ""
    if t3_auto_trade_enabled and not slot_available_for(conf):
        trade_status = "\nSkipped - shared T1+T2 cap (" + str(SHARED_MAX_CONCURRENT) + ") reached"
    elif t3_auto_trade_enabled:
        oid = place_t3_order(symbol, side, entry_px, sl, risk_usdt, conf)
        if oid == "MARGIN_SKIP":
            trade_status = "\nSkipped - insufficient margin"
        elif oid == "DEPTH_SKIP":
            trade_status = "\nSkipped - order book too thin (slippage guard)"
        elif oid and oid != "N/A":
            trade_status = "\nOrder: " + str(oid)
        else:
            trade_status = "\nOrder failed"
    else:
        trade_status = "\nAuto-trade OFF"
    conf_tag = " [CONFLUENCE $" + str(int(T3_CONF_RISK_USDT)) + "]" if conf else ""
    print(f"[T3 ENTRY]{conf_tag} {symbol} {side} @ {entry_px} SL {sl} risk=${risk_usdt} vol_ratio={st.get('vol_ratio', 0):.1f}x{trade_status}")
    send_tg(
        "TIGHT 1 ENTRY" + conf_tag + " - " + side + " - " + symbol + "\n------------------------------\n"
        "Entry: " + str(round(entry_px, 6)) + " | SL: " + str(sl) + " | Risk: $" + str(risk_usdt) + " | Lev: " + str(T3_LEVERAGE) + "x\n"
        "Delayed entry (higher-low+green day) | TP " + str(T3_FIXED_TP_R) + "R visible | BE " + str(T3_BE_TRIGGER_R) + "R, trail from " + str(T3_TRAIL_START_R) + "R at peak-" + str(T3_TRAIL_GAP_R) + "R\n"
        "Awakening vol: " + str(round(st.get("vol_ratio", 0), 1)) + "x dormant median" +
        trade_status + "\n------------------------------\nNiti Tight 1"
    )


def t3_check_awakened(symbol):
    """DELAYED daily-confirmation entry for one awakened symbol (2026-08-10). After
    awakening, waits up to T3_DELAY_MAX_DAYS for a confirmation DAY (green + higher
    low for longs; red + lower high for shorts), then enters at that day's close."""
    st = t3_watch.get(symbol)
    if not st:
        return
    if time.time() >= st["expiry_ts"]:
        t3_watch.pop(symbol, None)
        print(f"[T3 EXPIRED] {symbol} - no pullback entry within the window")
        send_tg("TIGHT 1 EXPIRED - " + symbol + "\nNo clean pullback entry within " + str(T3_SETUP_EXPIRY_SECONDS // 3600) + "h of the awakening - trade skipped")
        return
    try:
        # DELAYED ENTRY (2026-08-10, replaces chase): after the awakening, watch DAILY
        # candles. Enter on the first CLOSED day (within T3_DELAY_MAX_DAYS) that is
        # GREEN (close>open) AND makes a higher low than the prior day (mirror for
        # shorts: red + lower high). SL = T3_DELAY_SL_ATR_MULT x ATR(15m). This is the
        # backtested upgrade: day-1 breakout chase -> confirmed continuation day.
        daily = get_candles(symbol, limit=T3_DELAY_MAX_DAYS + 5, interval="1d")
        if len(daily) < 3:
            return
        confirmed = daily[:-1]                     # closed days only (drop the live day)
        prev  = confirmed[-2]
        today = confirmed[-1]
        if int(today["time"]) <= int(st.get("last_processed_time") or 0):
            return                                 # this day already processed
        st["last_processed_time"] = int(today["time"])
        side = st["side"]
        is_green   = cl(today) > o(today)
        higher_low = l(today) > l(prev)
        lower_high = h(today) < h(prev)
        # 2026-08-10 win-rate lever: confirmation day must also carry volume >= median of the
        # prior days in the fetched window (filters weak confirmations; win 48->51%, holdout stronger).
        try:
            prior_vols = sorted(v(d) for d in confirmed[:-1] if v(d) > 0)
            conf_vol_median = prior_vols[len(prior_vols)//2] if prior_vols else 0.0
            has_volume = v(today) >= conf_vol_median if conf_vol_median > 0 else True
        except Exception:
            has_volume = True
        # ATR on 15m for the stop distance
        c15 = get_candles(symbol, limit=T3_ATR_LEN + 40, interval="15m")
        c15c = c15[:-1] if len(c15) > 1 else c15
        if len(c15c) < T3_ATR_LEN + 1:
            return
        atr_now = atr_series([h(c) for c in c15c], [l(c) for c in c15c], [cl(c) for c in c15c], T3_ATR_LEN)[-1]
        if atr_now <= 0:
            return
        entry_px = cl(today)
        # 2026-08-11 STRUCTURE SL: stop at the confirmation day's low (longs) / high (shorts) -
        # the level that, if broken, invalidates the setup. Clamped to >= T3_STRUCT_SL_MIN_ATR x ATR15
        # so a too-tight structure doesn't create a noise stop. Backtest win 48->77%, meanR +3.34.
        min_dist = atr_now * T3_STRUCT_SL_MIN_ATR
        if side == "BUY" and is_green and higher_low and has_volume:
            struct_sl = l(today) * 0.999
            if entry_px - struct_sl < min_dist:
                struct_sl = entry_px - min_dist
            st["setup_sl"] = struct_sl
            t3_fire_entry(symbol, st, entry_px, atr_now)
        elif side == "SELL" and (not is_green) and lower_high and has_volume:
            struct_sl = h(today) * 1.001
            if struct_sl - entry_px < min_dist:
                struct_sl = entry_px + min_dist
            st["setup_sl"] = struct_sl
            t3_fire_entry(symbol, st, entry_px, atr_now)
        # else: no confirmation this day - keep waiting until expiry
    except Exception as e:
        print(f"[T3 AWAKENED {symbol}] error: {e}")


def place_t3_order(symbol, side, entry, sl, risk_usdt=None, conf=False):
    """Market entry + guarded SL only - deliberately NO exchange TP orders (the exit
    is the trail). Same risk-based sizing, margin pre-check and naked-position
    emergency-close discipline as Tight/Fast. risk_usdt defaults to T3_RISK_USDT;
    confluence trades pass T3_CONF_RISK_USDT."""
    try:
        if risk_usdt is None:
            risk_usdt = T3_RISK_USDT
        set_leverage_api(symbol, T3_LEVERAGE)
        precision = symbol_precision.get(symbol, 4)
        risk_dist = abs(entry - sl)
        if risk_dist <= 0:
            return None
        risk_qty       = risk_usdt / risk_dist
        margin_cap_qty = (T3_MAX_MARGIN_USDT * T3_LEVERAGE) / entry
        total_qty = round(min(risk_qty, margin_cap_qty), precision)
        if total_qty <= 0:
            return None
        # 2026-08-12 DEPTH CHECK: skip if the book is too thin between entry and SL (would slip badly)
        if not depth_ok(symbol, entry, sl, total_qty, side):
            send_tg("TIGHT 1 " + symbol + " " + side + " skipped - order book too thin (slippage guard)")
            return "DEPTH_SKIP"
        pos_side   = "LONG" if side == "BUY" else "SHORT"
        close_side = "SELL" if side == "BUY" else "BUY"

        required_margin = total_qty * entry / T3_LEVERAGE
        avail = get_available_margin()
        if avail is not None and avail < required_margin * 1.05:
            print(f"[T3 MARGIN SKIP] {symbol} need ~${required_margin:.2f}, available ${avail:.2f} - skipping")
            return "MARGIN_SKIP"

        order_id = place_market_order(symbol, side, total_qty, pos_side)
        print(f"[T3 ORDER] {symbol} {side} qty={total_qty} risk=${risk_usdt}: {order_id}")
        if order_id != "N/A":
            time.sleep(0.5)
            entry_fill = get_fill_price(order_id, symbol, fallback=entry)

            # ---- Slippage LOG + ALERT (no auto-skip yet - collecting live slip data) ----
            slip_pct = abs(entry_fill - entry) / entry * 100 if entry > 0 else 0.0
            print(f"[T3 SLIP] {symbol} signal={entry} fill={entry_fill} slip={slip_pct:.3f}%")
            if slip_pct > T3_SLIP_ALERT_PCT:
                send_tg(f"⚠️ TIGHT 1 {symbol}: chase fill slipped {slip_pct:.2f}% (signal {entry} -> fill {entry_fill}). Trade kept - logging for slip review.")

            risk_dist = abs(entry_fill - sl)
            if risk_dist <= 0:
                risk_dist = abs(entry - sl)
            sl_id = place_sl_guarded(symbol, close_side, pos_side, sl, total_qty)
            if sl_id is None:
                print(f"[T3 SL GUARD] {symbol} SL placement failed twice - emergency closing position")
                place_market_order(symbol, close_side, total_qty, pos_side)
                send_tg(f"⚠️ TIGHT 1 {symbol}: SL placement failed - position emergency-closed for safety")
                return None

            # ---- Visible 8R reduce-only TP (far ceiling; trail is the primary exit) ----
            if side == "BUY":
                tp_price = round(entry_fill + risk_dist * T3_FIXED_TP_R, 6)
            else:
                tp_price = round(entry_fill - risk_dist * T3_FIXED_TP_R, 6)
            tp_id = place_tp_guarded(symbol, close_side, pos_side, tp_price, total_qty, label="TP-" + str(T3_FIXED_TP_R) + "R")

            t3_open_trades[str(order_id)] = {
                "symbol": symbol, "side": side, "entry": entry, "entry_fill": entry_fill,
                "sl": sl, "sl_id": sl_id, "tp": tp_price, "tp_id": tp_id,
                "total_qty": total_qty, "close_side": close_side, "pos_side": pos_side,
                "risk_dist": risk_dist, "be_done": False, "be_price": None,
                "trailed": False, "peak_r": 0.0, "risk_usdt": risk_usdt, "confluence": conf,
                "time": datetime.now(timezone.utc).strftime("%H:%M UTC"),
                "open_ts": time.time(),
            }
        return order_id
    except Exception as e:
        print(f"[T3 ORDER ERROR] {symbol}: {e}")
        return None


def track_t3_trades(open_syms=None):
    """Runs in the 30s trailing loop. Peak R is tracked from LIVE price every pass
    (a 30s wick to 7R must ratchet the trail even if no candle ever closes there).
    Exit ladder: BE at 2R -> nothing between 2R and 4R (room to run) -> from 4R the
    SL trails peak-minus-2R, re-placed on the exchange only when it improves by
    >=T3_TRAIL_STEP_R (order-spam guard). New-first SL replacement throughout."""
    for oid in list(t3_open_trades.keys()):
        trade = t3_open_trades.get(oid)
        if not trade:
            continue
        try:
            symbol    = trade["symbol"]
            risk_dist = trade.get("risk_dist", 0)
            entry_ref = trade.get("entry_fill", trade["entry"])

            # ---- 8R TP fill = trade over ----
            tp_status = check_order_status(trade["tp_id"], symbol) if trade.get("tp_id") and trade["tp_id"] != "N/A" else ""
            if tp_status == "FILLED":
                tp_fill = get_fill_price(trade["tp_id"], symbol, fallback=trade["tp"])
                if trade["side"] == "BUY":
                    leg_pnl = (tp_fill - entry_ref) * trade["total_qty"]
                else:
                    leg_pnl = (entry_ref - tp_fill) * trade["total_qty"]
                if trade.get("sl_id"):
                    cancel_order(symbol, trade["sl_id"])   # cancel orphan SL
                trade["pnl"]    = round(leg_pnl, 2)
                trade["result"] = "TP"
                trade["exit_r"] = round(leg_pnl / trade.get("risk_usdt", T3_RISK_USDT), 2) if trade.get("risk_usdt") else round(T3_FIXED_TP_R, 2)
                trade["label"]  = "Tight 1"
                journal_closed_trade(trade)
                t3_open_trades.pop(oid, None)
                print(f"[T3 CLOSE] {symbol} TP pnl={trade['pnl']}")
                continue

            # ---- SL fill = trade over (SL / BE / Trail all end here) ----
            sl_status = check_order_status(trade["sl_id"], symbol) if trade.get("sl_id") else ""
            if sl_status == "FILLED":
                sl_fill = get_fill_price(trade["sl_id"], symbol, fallback=trade["sl"])
                if trade["side"] == "BUY":
                    leg_pnl = (sl_fill - entry_ref) * trade["total_qty"]
                else:
                    leg_pnl = (entry_ref - sl_fill) * trade["total_qty"]
                if trade.get("trailed"):
                    result = "Trail"
                elif trade.get("be_done"):
                    result = "BE"
                else:
                    result = "SL"
                if trade.get("tp_id") and trade["tp_id"] != "N/A":
                    cancel_order(symbol, trade["tp_id"])   # cancel orphan TP
                trade["pnl"]    = round(leg_pnl, 2)
                trade["result"] = result
                trade["exit_r"] = round(leg_pnl / trade.get("risk_usdt", T3_RISK_USDT), 2) if trade.get("risk_usdt") else 0.0
                trade["label"]  = "Tight 1"
                journal_closed_trade(trade)
                t3_open_trades.pop(oid, None)
                print(f"[T3 CLOSE] {symbol} {result} pnl={trade['pnl']} R={trade['exit_r']}")
                continue

            # ---- Liquidation detect: position gone from exchange, SL didn't fill ----
            if open_syms is not None and symbol not in open_syms:
                if confirm_liquidated(symbol, trade):
                    journal_liquidation(trade, "Tight 1")
                    t3_open_trades.pop(oid, None)
                    continue
                # SL still on exchange -> positions call lied, position is open.

            # ---- 2026-08-11 TIME-STOP: close at market if held > 2 days (won't reach TP, frees margin) ----
            held = time.time() - trade.get("open_ts", time.time())
            if held >= TIGHT_MAX_HOLD_SECONDS:
                exit_price = get_current_price(symbol)
                if trade.get("total_qty", 0) > 0:
                    close_oid = place_market_order(symbol, trade["close_side"], trade["total_qty"], trade["pos_side"])
                    if close_oid and close_oid != "N/A":
                        time.sleep(0.5)
                        exit_price = get_fill_price(close_oid, symbol, fallback=exit_price)
                if trade.get("sl_id"):
                    cancel_order(symbol, trade["sl_id"])
                if trade.get("tp_id") and trade["tp_id"] != "N/A":
                    cancel_order(symbol, trade["tp_id"])
                if trade["side"] == "BUY":
                    leg_pnl = (exit_price - entry_ref) * trade["total_qty"]
                else:
                    leg_pnl = (entry_ref - exit_price) * trade["total_qty"]
                trade["pnl"]    = round(leg_pnl, 2)
                trade["result"] = "TimeExit"
                trade["exit_r"] = round(leg_pnl / trade.get("risk_usdt", T3_RISK_USDT), 2) if trade.get("risk_usdt") else 0.0
                trade["label"]  = "Tight 1"
                journal_closed_trade(trade)
                t3_open_trades.pop(oid, None)
                print(f"[T3 TIME-STOP] {symbol} closed after {held/86400:.1f}d pnl={trade['pnl']}")
                continue

            if risk_dist <= 0:
                continue
            current = get_current_price(symbol)
            if current <= 0:
                continue
            if trade["side"] == "BUY":
                fav_r = (current - entry_ref) / risk_dist
            else:
                fav_r = (entry_ref - current) / risk_dist
            if fav_r > trade.get("peak_r", 0.0):
                trade["peak_r"] = fav_r

            # ---- BE at 2R ----
            if not trade.get("be_done") and trade["peak_r"] >= T3_BE_TRIGGER_R:
                new_sl_id = place_sl_guarded(symbol, trade["close_side"], trade["pos_side"], entry_ref, trade["total_qty"])
                if new_sl_id:
                    if trade.get("sl_id"):
                        cancel_order(symbol, trade["sl_id"])
                    trade["sl_id"]    = new_sl_id
                    trade["sl"]       = entry_ref
                    trade["be_price"] = entry_ref
                    trade["be_done"]  = True
                    print(f"[T3 BE] {symbol} SL moved to breakeven ({entry_ref}) at {trade['peak_r']:.1f}R")
                    send_tg("TIGHT 1 " + symbol + " - " + str(round(trade['peak_r'], 1)) + "R reached, SL moved to breakeven (" + str(entry_ref) + "). Free trade - trail starts at " + str(T3_TRAIL_START_R) + "R.")
                else:
                    print(f"[T3 BE FAIL] {symbol} BE SL re-placement failed twice - keeping original SL {trade['sl']}")
                    if not trade.get("sl_move_alerted"):
                        trade["sl_move_alerted"] = True
                        send_tg(f"⚠️ TIGHT 1 {symbol}: could not move SL to breakeven ({entry_ref}) - original SL {trade['sl']} still active. Consider moving it manually.")

            # ---- Peak-minus-2R trail from 4R ----
            if trade.get("be_done") and trade["peak_r"] >= T3_TRAIL_START_R:
                target_r = trade["peak_r"] - T3_TRAIL_GAP_R
                if trade["side"] == "BUY":
                    desired = round(entry_ref + risk_dist * target_r, 6)
                    improve_r = (desired - trade["sl"]) / risk_dist
                else:
                    desired = round(entry_ref - risk_dist * target_r, 6)
                    improve_r = (trade["sl"] - desired) / risk_dist
                if improve_r >= T3_TRAIL_STEP_R:
                    new_id = place_sl_guarded(symbol, trade["close_side"], trade["pos_side"], desired, trade["total_qty"])
                    if new_id:
                        if trade.get("sl_id"):
                            cancel_order(symbol, trade["sl_id"])
                        trade["sl_id"]   = new_id
                        trade["sl"]      = desired
                        trade["trailed"] = True
                        print(f"[T3 TRAIL] {symbol} peak {trade['peak_r']:.1f}R -> SL locked at {target_r:.1f}R ({desired})")
                    else:
                        print(f"[T3 TRAIL FAIL] {symbol} trail SL re-placement failed - keeping SL {trade['sl']}")
        except Exception as e:
            print(f"[T3 TRACK ERROR] {oid}: {e}")


def t3_loop():
    """RETIRED 2026-08-16. The old dormancy->awakening Tight 1 was backtested DEAD
    (116 sig/8mo, ALL TP variants NEGATIVE meanR -0.37..-0.75). Tight 1 is now the
    LONG side of the fresh demand-block fade (meanR +0.9, holdout A+1.02/B+0.75,
    9/9 months) and is generated INSIDE t2_loop / t2_check_entry, gated by
    t3_auto_trade_enabled. This thread stays alive only so /t1_start /t1_stop still
    have something to toggle and so the process shape is unchanged; it does no
    scanning of its own. All the dormancy funcs below are dead code kept for history."""
    print("Tight 1 = LONG fresh-demand-block (runs inside the Tight 2 loop). Dormancy engine retired.")
    while True:
        time.sleep(3600)
# ==================== END TIGHT 1 ====================


# ==================== TIGHT 2 (Trapped-Block Fade) ====================
def all_open_symbols():
    """Every symbol currently held by ANY engine (T1 + T2 + CrashFade). Used so no
    engine opens a coin another engine already holds — this is the guard that was
    missing when CF + Tight 2 both opened 1000BONK at once and one got liquidated.

    2026-08-20 BUGFIX: t3s_open_trades (OI-short scalp) and rev_open_trades were
    MISSING from this set. track_t3_scalp_trades() calls this to decide whether its
    own position is gone; because its own trades were never in the set, EVERY T3
    scalp was declared "closed" on the first tracking pass (~16 min), the bot popped
    it from its dict and sent a "closed" Telegram - while the position stayed OPEN
    and unmanaged on BingX (COMP-USDT 2026-08-19). Every engine's dict belongs here."""
    syms = set()
    for d in (t3_open_trades, t2_open_trades, t3s_open_trades, rev_open_trades,
              rev2_open_trades, rev4_open_trades, rev5_open_trades, rev6_open_trades,
              rev3_open_trades, rev7l_open_trades, rev7s_open_trades,
              rev3l_open_trades, rev4l_open_trades, rev5l_open_trades, rev6l_open_trades):
        for t in d.values():
            s = t.get("symbol")
            if s:
                syms.add(s)
    return syms


def exchange_has_position(symbol):
    """Ground truth from BingX, not from an in-memory dict. Returns True/False, or
    None when the API call fails (caller must treat None as 'unknown, do nothing' -
    never as 'position gone', which is what caused the phantom-close bug)."""
    try:
        positions = get_open_positions()
    except Exception as e:
        print(f"[POS CHECK] {symbol}: {e}")
        return None
    if positions is None:
        return None
    for p in positions:
        try:
            if p.get("symbol") != symbol:
                continue
            # get_open_positions() returns the size under "amt" (already abs, >0 filtered),
            # NOT "positionAmt". The old key was always 0 -> exchange_has_position always
            # returned False -> EVERY rev trade phantom-closed within ~2 cycles (~5 min),
            # leaving the real position naked on BingX. This is that fix.
            amt = p.get("amt", p.get("positionAmt", 0))
            if abs(float(amt or 0)) > 0:
                return True
        except Exception:
            continue
    return False

def t2_total_open():
    """Shared open count across T1 + T2 for the shared concurrency cap.
    CONFLUENCE trades are counted here too (they hold a slot), but a confluence trade
    is ALLOWED to open a dedicated extra slot beyond SHARED_MAX_CONCURRENT — see
    slot_available_for() below."""
    return len(t3_open_trades) + len(t2_open_trades)

def confluence_open_count():
    """How many currently-open trades (T1+T2) were opened as CONFLUENCE trades."""
    n = 0
    for d in (t3_open_trades, t2_open_trades):
        for t in d.values():
            if t.get("confluence"):
                n += 1
    return n

def slot_available_for(is_conf):
    """Shared-slot gate with a CONFLUENCE dedicated slot (2026-08-12).
    - Normal trades: allowed only while total_open < SHARED_MAX_CONCURRENT.
    - Confluence trades: allowed while total_open < SHARED_MAX_CONCURRENT, OR (when the
      normal slots are full) while fewer than CONFLUENCE_EXTRA_SLOTS confluence trades
      are already open. This means a high-conviction T1+T2-agreement trade is never
      dropped just because the 2 normal slots are busy. Backtest-verified best lever."""
    total = t2_total_open()
    if total < SHARED_MAX_CONCURRENT:
        return True
    if is_conf and confluence_open_count() < CONFLUENCE_EXTRA_SLOTS:
        return True
    return False

def t2_in_cooldown(symbol):
    now = time.time()
    if now < t2_loss_until.get(symbol, 0):      # coin is loss-banned (recent SL/Liquidation)
        return True
    last = t2_last_fire.get(symbol, 0)
    return (now - last) < T2_COOLDOWN_SECONDS

def t2_symbol_has_open_trade(symbol):
    # cross-engine: block if ANY engine holds this symbol, not just Tight 2
    return symbol in all_open_symbols()

def t2_build_blocks(all_symbols):
    """For each symbol, build BOTH block types from DAILY candles:
    - RESISTANCE block (short): day vol >= T2_VOL_SPIKE x trailing-5d median whose close
      then FELL >= T2_DUMP_PCT within lookahead. Day HIGH = resistance (trapped longs).
    - DEMAND block (long): same volume spike but whose price then ROSE >= T2_DUMP_PCT.
      Day LOW = support (trapped shorts). Mirror edge, validated 2026-08-05.
    Each block stored as (level, formed_ms, side) with side 'S' or 'L'. Rebuilt every 4h."""
    syms = get_liquid_symbols(all_symbols, min_quote_vol=T2_MIN_QUOTE_VOL, max_n=T2_MAX_SYMBOLS, exclude_top_n=T2_EXCLUDE_TOP_N)
    new_blocks = {}
    for sym in syms:
        if api_backoff_active():
            break
        try:
            daily = get_candles(sym, limit=60, interval="1d")
            if not daily or len(daily) < T2_DORMANCY_DAYS + T2_DUMP_LOOKAHEAD_DAYS + 2:
                continue
            highs  = [h(c)  for c in daily]
            lows   = [l(c)  for c in daily]
            closes = [cl(c) for c in daily]
            vols   = [v(c)  for c in daily]
            times  = [int(c["time"]) for c in daily]
            blocks = []
            for i in range(T2_DORMANCY_DAYS, len(daily) - T2_DUMP_LOOKAHEAD_DAYS):
                window = vols[i - T2_DORMANCY_DAYS:i]
                med = sorted(window)[len(window) // 2] if window else 0
                if med <= 0 or vols[i] < T2_VOL_SPIKE * med:
                    continue
                if closes[i] <= 0:
                    continue
                fut_low  = min(lows[i + 1:i + 1 + T2_DUMP_LOOKAHEAD_DAYS])
                fut_high = max(highs[i + 1:i + 1 + T2_DUMP_LOOKAHEAD_DAYS])
                # resistance block -> short (price fell after the spike)
                if (closes[i] - fut_low) / closes[i] * 100 >= T2_DUMP_PCT:
                    blocks.append((highs[i], times[i], "S"))
                # demand block -> long (price rose after the spike)
                if T2_LONG_SIDE and (fut_high - closes[i]) / closes[i] * 100 >= T2_DUMP_PCT:
                    blocks.append((lows[i], times[i], "L"))
            if blocks:
                new_blocks[sym] = blocks
            time.sleep(0.2)
        except Exception as e:
            print(f"[T2 BLOCK {sym}] error: {e}")
    t2_blocks.clear()
    t2_blocks.update(new_blocks)
    n_s = sum(1 for bl in t2_blocks.values() for b in bl if b[2] == "S")
    n_l = sum(1 for bl in t2_blocks.values() for b in bl if b[2] == "L")
    print(f"[T2 BLOCKS] built for {len(t2_blocks)} symbols (short-blocks={n_s} long-blocks={n_l})")

def t2_check_entry(symbol, blocks):
    """On 15m: SHORT when price returns UP into a resistance block; LONG when price
    returns DOWN into a demand block. Both within band, fresh block only."""
    try:
        candles = get_candles(symbol, limit=40, interval="15m")
        if len(candles) < 22:
            return
        confirmed = candles[:-1]
        c_last = confirmed[-1]
        price  = cl(c_last)
        hi     = h(c_last)
        lo     = l(c_last)
        cur_vol = v(c_last)
        highs  = [h(x)  for x in confirmed]
        lows   = [l(x)  for x in confirmed]
        closes = [cl(x) for x in confirmed]
        vols   = [v(x)  for x in confirmed]
        atr_now = atr_series(highs, lows, closes, T2_ATR_LEN)[-1]
        if atr_now <= 0:
            return
        if price < MIN_ENTRY_PRICE:   # 2026-08-16: block micro-price coins (thin, high tick-slippage)
            return
        vol_window = vols[-21:-1] if len(vols) >= 21 else vols[:-1]
        vmed = sorted(vol_window)[len(vol_window) // 2] if vol_window else cur_vol
        if T2_VOL_EXHAUSTION > 0 and cur_vol > T2_VOL_EXHAUSTION * vmed:   # 0 = filter disabled
            return
        now_ms = int(c_last["time"])
        max_age_ms = T2_BLOCK_MAX_AGE_DAYS * 86400000
        # 2026-08-16: TWO engines share ONE fresh-block edge, opposite sides:
        #   Tight 2 (t2_auto_trade_enabled) = SHORT resistance-block retest
        #   Tight 1 (t3_auto_trade_enabled) = LONG  demand-block  retest
        for blk in blocks:
            lvl, formed_ms = blk[0], blk[1]
            side = blk[2] if len(blk) > 2 else "S"
            if formed_ms >= now_ms:
                continue
            if T2_BLOCK_MAX_AGE_DAYS > 0 and (now_ms - formed_ms) > max_age_ms:
                continue   # stale block - trapped holders already exited, level dead
            if side == "S" and t2_auto_trade_enabled:
                # price returning UP into resistance from below (band), close still below → SHORT
                if price < lvl and hi >= lvl * (1 - T2_RET_BAND_PCT / 100) and hi <= lvl * (1 + T2_RET_BAND_PCT / 100):
                    globals()["_t2_band_hits"] = globals().get("_t2_band_hits", 0) + 1
                    sl = round(lvl + atr_now * T2_SL_ATR_BUF, 6)
                    if sl <= price:
                        continue
                    if (sl - price) / price > SL_DIST_CAP:   # SLcap - skip wide-SL that would liquidate before SL
                        globals()["_t2_slcap_skips"] = globals().get("_t2_slcap_skips", 0) + 1
                        continue
                    t2_fire_entry(symbol, price, sl, "SELL")
                    return
            elif side == "L" and t3_auto_trade_enabled:
                # price returning DOWN into demand from above (band), close still above → LONG (Tight 1)
                if price > lvl and lo <= lvl * (1 + T2_RET_BAND_PCT / 100) and lo >= lvl * (1 - T2_RET_BAND_PCT / 100):
                    globals()["_t2_band_hits"] = globals().get("_t2_band_hits", 0) + 1
                    sl = round(lvl - atr_now * T2_SL_ATR_BUF, 6)
                    if sl >= price:
                        continue
                    if (price - sl) / price > SL_DIST_CAP:
                        globals()["_t2_slcap_skips"] = globals().get("_t2_slcap_skips", 0) + 1
                        continue
                    t2_fire_entry(symbol, price, sl, "BUY")
                    return
    except Exception as e:
        print(f"[T2 ENTRY {symbol}] error: {e}")

def t2_fire_entry(symbol, entry_px, sl, side="SELL"):
    if WHITELIST_ONLY and symbol not in BACKTESTED_COINS:
        print(f"[WHITELIST BLOCK] {symbol} not in backtested set - skipped")
        return
    if t2_symbol_has_open_trade(symbol):
        return
    risk = abs(sl - entry_px)
    if risk <= 0:
        return
    # 2026-08-11 DRAWDOWN FILTER (Faisal's insight): for demand-LONG, skip coins deep below their
    # 60-day high - heavy-downtrend coins hit SL (near) but never TP (far, at old price). Longs only;
    # shorts are unaffected (they profit from downtrend).
    if side == "BUY":
        try:
            dcandles = get_candles(symbol, limit=65, interval="1d")
            if len(dcandles) >= 30:
                hi60 = max(h(d) for d in dcandles[-61:-1])
                if hi60 > 0:
                    drawdown = (hi60 - entry_px) / hi60
                    if drawdown > T2_MAX_DRAWDOWN_PCT:
                        print(f"[T2 DD SKIP] {symbol} long skipped - {drawdown*100:.0f}% below 60d high (>{T2_MAX_DRAWDOWN_PCT*100:.0f}%)")
                        return
        except Exception as e:
            print(f"[T2 DD CHECK {symbol}] error: {e}")
    # 2026-08-16: ALL trades flat $5 risk (Faisal: "shob risk $5, er beshi na"). Confluence
    # sizing-up DROPPED (it was backtest-worse anyway). No dedicated conf slot -> plain cap gate.
    if not slot_available_for(False):
        print(f"[SLOT] {symbol} skipped - shared cap ({SHARED_MAX_CONCURRENT}) reached")
        return
    if side == "SELL":
        engine = "TIGHT 2"; label = "SHORT"; kind = "Trapped-block fade"
    else:
        engine = "TIGHT 1"; label = "LONG";  kind = "Demand-block bounce"
    risk_usdt = T2_RISK_USDT   # flat $5
    header = (
        engine + " " + label + " - " + symbol + "\n"
        "Entry: " + str(round(entry_px, 6)) + " | SL: " + str(sl) + " | Risk: $" + str(risk_usdt) + " | Lev: " + str(T2_LEVERAGE) + "x\n"
        + kind + " | TP " + str(T2_TP_R) + "R (fresh<" + str(T2_BLOCK_MAX_AGE_DAYS) + "d)"
    )
    # place FIRST, then send ONE alert whose last line states the real outcome
    oid = place_t2_order(symbol, entry_px, sl, side, False)
    if oid == "DEPTH_SKIP":
        send_tg(header + "\n\u26a0\ufe0f TRADE SKIPPED - order book too thin (slippage guard)")
        return   # thin book - don't set cooldown, let it retry when the book fills
    if oid == "MARGIN_SKIP":
        send_tg(header + "\n\u26a0\ufe0f TRADE SKIPPED - not enough margin")
        return
    if oid is None or oid == "N/A":
        send_tg(header + "\n\u26a0\ufe0f TRADE SKIPPED - order failed")
        return
    send_tg(header + "\n\u2705 TRADE EXECUTED")
    t2_last_fire[symbol] = time.time()

def place_t2_order(symbol, entry, sl, side="SELL", conf=False):
    try:
        set_leverage_api(symbol, T2_LEVERAGE)
        precision = symbol_precision.get(symbol, 4)
        risk_dist = abs(sl - entry)
        if risk_dist <= 0:
            return None
        risk_usdt      = T3_CONF_RISK_USDT if conf else T2_RISK_USDT
        risk_qty       = risk_usdt / risk_dist
        margin_cap_qty = (T2_MAX_MARGIN_USDT * T2_LEVERAGE) / entry
        qty = round(min(risk_qty, margin_cap_qty), precision)
        if qty <= 0:
            return None
        # 2026-08-12 DEPTH CHECK: skip if the book is too thin between entry and SL (would slip badly)
        if not depth_ok(symbol, entry, sl, qty, side):
            send_tg("TIGHT 2 " + symbol + " " + side + " skipped - order book too thin (slippage guard)")
            return "DEPTH_SKIP"
        if side == "SELL":
            pos_side, close_side = "SHORT", "BUY"
        else:
            pos_side, close_side = "LONG", "SELL"

        required_margin = qty * entry / T2_LEVERAGE
        avail = get_available_margin()
        if avail is not None and avail < required_margin * 1.05:
            print(f"[T2 MARGIN SKIP] {symbol} need ~${required_margin:.2f}, available ${avail:.2f}")
            return "MARGIN_SKIP"

        order_id = place_market_order(symbol, side, qty, pos_side)
        print(f"[T2 ORDER] {symbol} {pos_side} qty={qty} risk=${risk_usdt}: {order_id}")
        if order_id != "N/A" and order_id != "MARGIN_SKIP":
            time.sleep(0.5)
            entry_fill = get_fill_price(order_id, symbol, fallback=entry)
            slip_pct = abs(entry_fill - entry) / entry * 100 if entry > 0 else 0.0
            print(f"[T2 SLIP] {symbol} signal={entry} fill={entry_fill} slip={slip_pct:.3f}%")
            if slip_pct > T3_SLIP_ALERT_PCT:
                send_tg(f"⚠️ TIGHT 2 {symbol}: fill slipped {slip_pct:.2f}% (signal {entry} -> fill {entry_fill}). Kept - logging.")
            rd = abs(sl - entry_fill)
            if rd <= 0:
                rd = risk_dist
            sl_id = place_sl_guarded(symbol, close_side, pos_side, sl, qty)
            if sl_id is None:
                print(f"[T2 SL GUARD] {symbol} SL failed twice - emergency close")
                place_market_order(symbol, close_side, qty, pos_side)
                send_tg(f"⚠️ TIGHT 2 {symbol}: SL placement failed - position emergency-closed")
                return None
            if side == "SELL":
                tp_price = round(entry_fill - rd * T2_TP_R, 6)   # short TP below entry
            else:
                tp_price = round(entry_fill + rd * T2_TP_R, 6)   # long TP above entry
            tp_id = place_tp_guarded(symbol, close_side, pos_side, tp_price, qty, label="TP-" + str(T2_TP_R) + "R")
            t2_open_trades[str(order_id)] = {
                "symbol": symbol, "side": side, "entry": entry, "entry_fill": entry_fill,
                "sl": sl, "sl_id": sl_id, "tp": tp_price, "tp_id": tp_id,
                "total_qty": qty, "close_side": close_side, "pos_side": pos_side,
                "risk_dist": rd, "risk_usdt": risk_usdt, "confluence": conf,
                "time": datetime.now(timezone.utc).strftime("%H:%M UTC"),
                "open_ts": time.time(),
            }
        return order_id
    except Exception as e:
        print(f"[T2 ORDER ERROR] {symbol}: {e}")
        return None

def track_t2_trades(open_syms=None):
    for oid in list(t2_open_trades.keys()):
        trade = t2_open_trades.get(oid)
        if not trade:
            continue
        symbol = trade["symbol"]
        entry_ref = trade.get("entry_fill", trade["entry"])
        is_short = trade.get("side", "SELL") == "SELL"
        try:
            # ---- TP fill ----
            tp_status = check_order_status(trade["tp_id"], symbol) if trade.get("tp_id") and trade["tp_id"] != "N/A" else ""
            if tp_status == "FILLED":
                tp_fill = get_fill_price(trade["tp_id"], symbol, fallback=trade["tp"])
                leg_pnl = (entry_ref - tp_fill) * trade["total_qty"] if is_short else (tp_fill - entry_ref) * trade["total_qty"]
                if trade.get("sl_id"):
                    cancel_order(symbol, trade["sl_id"])
                trade["pnl"]    = round(leg_pnl, 2)
                trade["result"] = "TP"
                trade["exit_r"] = round(leg_pnl / trade.get("risk_usdt", T2_RISK_USDT), 2) if trade.get("risk_usdt") else round(T2_TP_R, 2)
                trade["label"]  = "Tight 2"
                journal_closed_trade(trade)
                t2_open_trades.pop(oid, None)
                print(f"[T2 CLOSE] {symbol} TP pnl={trade['pnl']}")
                continue
            # ---- SL fill ----
            sl_status = check_order_status(trade["sl_id"], symbol) if trade.get("sl_id") else ""
            if sl_status == "FILLED":
                sl_fill = get_fill_price(trade["sl_id"], symbol, fallback=trade["sl"])
                leg_pnl = (entry_ref - sl_fill) * trade["total_qty"] if is_short else (sl_fill - entry_ref) * trade["total_qty"]
                if trade.get("tp_id") and trade["tp_id"] != "N/A":
                    cancel_order(symbol, trade["tp_id"])
                trade["pnl"]    = round(leg_pnl, 2)
                trade["result"] = "SL"
                trade["exit_r"] = round(leg_pnl / trade.get("risk_usdt", T2_RISK_USDT), 2) if trade.get("risk_usdt") else 0.0
                trade["label"]  = "Tight 2"
                journal_closed_trade(trade)
                t2_open_trades.pop(oid, None)
                t2_loss_until[symbol] = time.time() + T2_LOSS_COOLDOWN_DAYS * 86400  # loss ban: don't re-trade this coin for N days
                print(f"[T2 CLOSE] {symbol} SL pnl={trade['pnl']} R={trade['exit_r']} -> loss-cooldown {T2_LOSS_COOLDOWN_DAYS}d")
                continue
            # ---- 2026-08-11 TIME-STOP: close at market if held > 2 days (won't reach TP, frees margin) ----
            held = time.time() - trade.get("open_ts", time.time())
            if held >= TIGHT_MAX_HOLD_SECONDS:
                exit_price = get_current_price(symbol)
                if trade.get("total_qty", 0) > 0:
                    close_oid = place_market_order(symbol, trade["close_side"], trade["total_qty"], trade["pos_side"])
                    if close_oid and close_oid != "N/A":
                        time.sleep(0.5)
                        exit_price = get_fill_price(close_oid, symbol, fallback=exit_price)
                if trade.get("sl_id"):
                    cancel_order(symbol, trade["sl_id"])
                if trade.get("tp_id") and trade["tp_id"] != "N/A":
                    cancel_order(symbol, trade["tp_id"])
                leg_pnl = (entry_ref - exit_price) * trade["total_qty"] if is_short else (exit_price - entry_ref) * trade["total_qty"]
                trade["pnl"]    = round(leg_pnl, 2)
                trade["result"] = "TimeExit"
                trade["exit_r"] = round(leg_pnl / trade.get("risk_usdt", T2_RISK_USDT), 2) if trade.get("risk_usdt") else 0.0
                trade["label"]  = "Tight 2"
                journal_closed_trade(trade)
                t2_open_trades.pop(oid, None)
                print(f"[T2 TIME-STOP] {symbol} closed after {held/86400:.1f}d pnl={trade['pnl']}")
                continue
            # ---- liquidation (position gone, no TP/SL fill) ----
            if open_syms is not None and symbol not in open_syms:
                if confirm_liquidated(symbol, trade):
                    journal_liquidation(trade, "Tight 2")
                    t2_open_trades.pop(oid, None)
                    continue
        except Exception as e:
            print(f"[T2 TRACK {symbol}] error: {e}")

def t2_loop():
    print("Tight 2 loop started - Trapped-Block Fade (short: block map every 4h -> return-into-level + volume-exhaustion -> 4R TP)")
    all_symbols = []
    last_block  = 0.0
    last_entry  = 0.0
    while True:
        try:
            if api_backoff_active():
                time.sleep(30)
                continue
            if time.time() - last_block >= T2_BLOCK_SCAN_SECONDS or last_block == 0:
                if not all_symbols:
                    all_symbols = get_futures_symbols() or []
                t2_build_blocks(all_symbols)
                last_block = time.time()

            if time.time() - last_entry >= T2_ENTRY_CHECK_SECONDS:
                checked = 0
                for sym, blocks in list(t2_blocks.items()):
                    if api_backoff_active():
                        break
                    # run the scan if EITHER engine is on (T2=short side, T1=long side; both fresh-block)
                    if not (t2_auto_trade_enabled or t3_auto_trade_enabled):
                        break
                    if not slot_available_for(False):   # plain shared cap, no conf slot
                        break
                    if t2_symbol_has_open_trade(sym) or t2_in_cooldown(sym):
                        continue
                    t2_check_entry(sym, blocks)
                    checked += 1
                    time.sleep(0.2)
                last_entry = time.time()
                _bh = globals().get("_t2_band_hits", 0)
                _sc = globals().get("_t2_slcap_skips", 0)
                print(f"[SCAN] blocks={len(t2_blocks)} checked={checked} open={len(t2_open_trades)} band_hits={_bh} slcap_skips={_sc} T2(short)={t2_auto_trade_enabled} T1(long)={t3_auto_trade_enabled}")
                globals()["_t2_band_hits"] = 0
                globals()["_t2_slcap_skips"] = 0
        except Exception as e:
            print(f"[T2 LOOP ERROR] {e}")
        time.sleep(60)
# ==================== END TIGHT 2 ====================
def send_daily_summary():
    global daily_trades, last_summary_date
    nzt   = timezone(timedelta(hours=12))
    now   = datetime.now(nzt)
    today = now.date()
    if last_summary_date == today:
        return
    if now.hour != 23 or now.minute < 55:
        return
    last_summary_date = today
    total_pnl = round(sum(t.get("pnl", 0) for t in daily_trades), 2)
    wins      = sum(1 for t in daily_trades if t.get("pnl", 0) > 0)
    losses    = sum(1 for t in daily_trades if t.get("pnl", 0) <= 0)
    total     = len(daily_trades)
    win_rate  = round(wins / total * 100, 1) if total > 0 else 0
    sign      = "+" if total_pnl > 0 else ""
    lines = ["Daily Summary - " + today.strftime("%b %d, %Y"), "------------------------------"]
    for idx, t in enumerate(daily_trades, 1):
        p  = t.get("pnl", 0)
        ps = "+" if p > 0 else ""
        lines.append(str(idx) + ". [" + t.get("label", "?") + "] " + t["symbol"] + " " + t["side"] + " | " + t.get("result", "?") + " | " + ps + str(p) + " USDT")
    lines.append("------------------------------")
    lines.append("Trades: " + str(total) + " (" + str(wins) + "W/" + str(losses) + "L) | WR: " + str(win_rate) + "%")
    lines.append("Total PnL: " + sign + str(total_pnl) + " USDT")
    if total == 0:
        lines.append("No trades closed today.")
    lines.append("------------------------------\nNiti Journal")
    send_journal("\n".join(lines))
    daily_trades = []



# ==================== TRAILING / MANAGEMENT LOOP ====================
def trailing_loop():
    while True:
        try:
            # ---- Liquidation detection (2026-07-29, refined) ----
            # ONE positions fetch per cycle, shared by all three trackers -> the only
            # extra API call, replaces any per-position polling, so it does NOT worsen
            # the 109429 rate limit. `fetch_ok` tells trackers whether the call itself
            # succeeded. A symbol MISSING from open_syms is only a liquidation SUSPECT;
            # the tracker then double-checks that symbol's open orders (confirm_liquidated)
            # before journaling. That verify step removes the old single-open-trade blind
            # spot: even if this position was the only one open (so positions == []), the
            # tracker still checks whether its SL/TP survived on the exchange. If the
            # fetch itself errored we pass open_syms=None so trackers skip entirely.
            open_syms = None
            have_open = bool(t3_open_trades or t2_open_trades)
            if have_open:
                positions = get_open_positions()
                # get_open_positions returns [] on genuine flat AND on API failure. We
                # treat [] as a valid "nothing open" set here; the per-symbol open-orders
                # verify inside each tracker is what actually guards against false flags,
                # so an API glitch that also drops the open-orders call cannot liquidate.
                open_syms = {p["symbol"] for p in positions}

            if t3_open_trades:
                track_t3_trades(open_syms)
            if t2_open_trades:
                track_t2_trades(open_syms)
            send_daily_summary()
        except Exception as e:
            print(f"[TRAIL LOOP ERROR] {e}")
        time.sleep(30)


# ==================== TELEGRAM COMMANDS ====================
def _t7_gate_text():
    """One-line gate state for /status. Never raises - /status must always render."""
    try:
        st = revl_gate_state()
        why = _revl_gate.get("reason", "")
        if st == "OPEN":
            return f"OPEN -> T7 armed, T4 stood down ({why})"
        if st == "SHUT":
            return f"SHUT -> T7 idle, T4 running ({why})"
        return f"UNKNOWN -> T7 idle AND T4 stood down ({why})"
    except Exception as e:
        return f"unreadable ({e}) -> T7 idle AND T4 stood down"


def _regime_line():
    """One-line summary of which of the T3/T4 pair the current BTC regime has armed.
    2026-08-28: they deliberately cover opposite regimes, so exactly one should be
    armed at a time. If BTC can't be read, BOTH stand down rather than guess."""
    try:
        b = rev_btc_regime()
    except Exception:
        b = None
    if b is None:
        return "Regime: BTC 4d unreadable - T3 and T4 both standing down"
    if b < T3_REGIME_MAX_BTC:
        who = "T3 armed (bear)"
    else:
        who = "T4 armed (bull/flat)"
    return f"Regime: BTC 4d {b*100:+.1f}% -> {who}"


# ---- 2026-12-25 (Faisal): /stop = everything off, /start = everything on, and it survives a restart -----------------
# Before: /stop left N6B, NT and the NVPAPER book running, and every restart switched all engines back on by itself.
# Open trades are never closed by /stop; stops, targets and time exits keep working.
NS4_SW = {"on": True, "sent": None}     # 2026-12-26: may NS4 (B10 on the VM) open new trades? /stop, /start, /ns4_stop, /ns4_start
PAPER_X = {"on": True}          # paper-only engines without their own switch
_SW_NAMES = ("rev_auto_enabled", "rev2_auto_enabled", "rev3_auto_enabled", "rev4_auto_enabled", "rev5_auto_enabled",
             "rev6_auto_enabled", "rev7l_auto_enabled", "rev7s_auto_enabled", "rev3l_auto_enabled", "rev4l_auto_enabled",
             "rev5l_auto_enabled", "rev6l_auto_enabled", "t3_scalp_auto_enabled", "l_auto_enabled", "l2_auto_enabled",
             "smcs_auto_enabled", "ema_alert_auto")
_SW = {"saved": None, "seen": None, "boot": None}


def switch_snapshot():
    g = globals()
    d = {k: bool(g.get(k)) for k in _SW_NAMES}
    d.update({"n3": bool(N3["on"]), "paper_x": bool(PAPER_X["on"]), "fu": bool(FU_CTRL["on"]),
              "ns4_vm": bool(NS4_SW["on"])})
    d.update({"nx_" + k: bool(e["on"]) for k, e in NX.items()})
    return d


def switch_save():
    d = switch_snapshot()
    _state_unread.discard("switches")
    _SW["saved"] = _SW["seen"] = d
    state_put("switches", d)


def switch_apply(d):
    """Only switches OFF what was off before the restart; it never turns anything on."""
    off = [k for k, v_ in (d or {}).items() if v_ is False]
    g = globals()
    for k in off:
        if k in _SW_NAMES:
            g[k] = False
        elif k == "n3":
            N3["on"] = False
        elif k == "paper_x":
            PAPER_X["on"] = False
        elif k == "fu":
            FU_CTRL["on"] = False
        elif k == "ns4_vm":
            NS4_SW["on"] = False
        elif k.startswith("nx_") and k[3:] in NX:
            NX[k[3:]]["on"] = False
    return off


def _switch_boot(tries):
    d = state_get("switches", None, tries=tries)
    if "switches" in _state_unread:
        return False
    switch_apply(d)
    _SW["saved"] = _SW["seen"] = switch_snapshot()
    n3on, n5on = N3["on"], NX["n5"]["on"]
    print(f"[SWITCH] restored after restart: N3 {'ON' if n3on else 'OFF'}, N5 {'ON' if n5on else 'OFF'}, "
          f"other paper {'ON' if PAPER_X['on'] else 'OFF'}")
    if d and not n3on and not n5on:
        send_tg("Bot restarted. Engines are still OFF, as you left them. Send /start to switch them on.")
    return True


def switch_boot():
    _SW["boot"] = switch_snapshot()
    _switch_boot(8)


def switch_loop():
    """Saves single-engine switches too (/ns1_stop, /t1_stop ...), after they stayed the same for two looks."""
    while True:
        time.sleep(20)
        try:
            d = switch_snapshot()
            if "switches" in _state_unread:
                if d != _SW["boot"]:
                    switch_save()           # Faisal used a switch before the saved ones could be read: his choice counts
                else:
                    _switch_boot(1)
                continue
            if d != _SW["saved"] and d == _SW["seen"]:
                switch_save()
            _SW["seen"] = d
        except Exception as ex:
            print(f"[SWITCH] {ex}")


def handle_telegram_commands():
    global t3_auto_trade_enabled, t2_auto_trade_enabled, t3_scalp_auto_enabled, rev_auto_enabled, rev2_auto_enabled, rev4_auto_enabled, rev5_auto_enabled, rev6_auto_enabled, rev3_auto_enabled, rev7l_auto_enabled, rev7s_auto_enabled, l_auto_enabled, l2_auto_enabled, smcs_auto_enabled, ema_alert_auto
    global rev3l_auto_enabled, rev4l_auto_enabled, rev5l_auto_enabled, rev6l_auto_enabled
    offset = None
    # Discard any stale backlog on startup so an old /start can't silently flip
    # auto-trade ON after a redeploy.
    try:
        flush = requests.get(f"https://api.telegram.org/bot{TG_TOKEN}/getUpdates", params={"timeout": 0}, timeout=10).json()
        pending = flush.get("result", [])
        if pending:
            offset = pending[-1]["update_id"] + 1
            requests.get(f"https://api.telegram.org/bot{TG_TOKEN}/getUpdates", params={"offset": offset, "timeout": 0}, timeout=10)
            print(f"[TG CMD] Flushed {len(pending)} stale pending update(s) on startup")
    except Exception as e:
        print(f"[TG CMD] startup flush error: {e}")
    while True:
        try:
            url    = f"https://api.telegram.org/bot{TG_TOKEN}/getUpdates"
            params = {"timeout": 30}
            if offset:
                params["offset"] = offset
            r = requests.get(url, params=params, timeout=35).json()
            for update in r.get("result", []):
                offset  = update["update_id"] + 1
                msg     = update.get("message", {})
                text    = msg.get("text", "").strip().lower()
                chat_id = str(msg.get("chat", {}).get("id", ""))
                if chat_id != str(TG_CHAT_ID):
                    continue
                # ---- MASTER SWITCH: /start turns EVERY engine on, /stop turns every
                #      engine off, in one message (2026-08-31, Faisal's request - going
                #      one-by-one took too long). The per-engine /tN_start /tN_stop
                #      commands are unchanged and still work individually.
                #      NOTE: /start used to be a T2-only alias. It is now global.
                #      An engine disabled at BUILD level (REVn_ENGINE_ENABLED=0) is
                #      skipped and reported, never silently "turned on".
                if text in ("/start", "/all_start"):
                    _on, _off = [], []
                    if REV_ENGINE_ENABLED:  rev_auto_enabled  = True; _on.append("T1")
                    else: _off.append("T1")
                    if REV2_ENGINE_ENABLED: rev2_auto_enabled = True; _on.append("T2")
                    else: _off.append("T2")
                    if REV3_ENGINE_ENABLED: rev3_auto_enabled = True; _on.append("T3")
                    else: _off.append("T3")
                    if REV7_ENGINE_ENABLED:
                        rev7l_auto_enabled = rev7s_auto_enabled = True; _on.append("T7")
                    else: _off.append("T7")
                    if T3_ENGINE_ENABLED:   t3_scalp_auto_enabled = True; _on.append("T3-old")
                    if REV4_ENGINE_ENABLED: rev4_auto_enabled = True; _on.append("T4")
                    else: _off.append("T4")
                    if REV5_ENGINE_ENABLED: rev5_auto_enabled = True; _on.append("T5")
                    else: _off.append("T5")
                    if REVL_ENGINE_ENABLED:
                        rev3l_auto_enabled = rev4l_auto_enabled = True
                        rev5l_auto_enabled = rev6l_auto_enabled = True
                        _on.append("LONGS")
                    else:
                        _off.append("LONGS")
                    if REV6_ENGINE_ENABLED: rev6_auto_enabled = True; _on.append("T6")
                    else: _off.append("T6")
                    l_auto_enabled = l2_auto_enabled = smcs_auto_enabled = True
                    _on.append("signals L1/L2/SMC-S")
                    _n_cmd_start(_on)
                    PAPER_X["on"] = FU_CTRL["on"] = True
                    ema_alert_auto = True
                    switch_save()
                    _m = "ALL ENGINES ON: " + (", ".join(_on) if _on else "none")
                    if _off:
                        _m += "\nSkipped (disabled at build level): " + ", ".join(_off)
                    send_tg(_m)
                elif text in ("/stop", "/all_stop"):
                    _n_cmd_stop()
                    rev_auto_enabled = False
                    rev2_auto_enabled = False
                    t3_scalp_auto_enabled = False
                    rev4_auto_enabled = False
                    rev5_auto_enabled = False
                    rev6_auto_enabled = False
                    rev3_auto_enabled = False
                    rev7l_auto_enabled = rev7s_auto_enabled = False
                    rev3l_auto_enabled = rev4l_auto_enabled = False
                    rev5l_auto_enabled = rev6l_auto_enabled = False
                    l_auto_enabled = l2_auto_enabled = smcs_auto_enabled = False
                    PAPER_X["on"] = FU_CTRL["on"] = False
                    ema_alert_auto = False
                    switch_save()
                    send_tg("ALL OFF: N3, N5, N6B, NS4, NS5 (live), every paper engine and the alerts. It stays off after a restart too.\n"
                            "Open positions are NOT closed - they keep their stop, target and time exit.\n"
                            "Send /start to switch everything on again.")
                # ---- Tight 2 Trapped-Block Fade: /t2_start /t2_stop ----
                elif text == "/t2_start":
                    if not REV2_ENGINE_ENABLED:
                        send_tg("Tight 2 (24h-reversion ceiling) is disabled at build level (REV2_ENGINE_ENABLED=0).")
                    else:
                        rev2_auto_enabled = True
                        send_tg("Tight 2 (24h-reversion) Auto-trade ON.")
                elif text == "/t2_stop":
                    rev2_auto_enabled = False
                    send_tg("Tight 2 (24h-reversion) Auto-trade OFF.")
                # ---- Tight 1 = 24h-reversion: /t1_start /t1_stop (/rev_* kept as alias) ----
                elif text in ("/t1_start", "/rev_start"):
                    if not REV_ENGINE_ENABLED:
                        send_tg("Tight 1 (24h-reversion) is disabled at build level (REV_ENGINE_ENABLED=0).")
                    else:
                        rev_auto_enabled = True
                        send_tg("Tight 1 (24h-reversion) Auto-trade ON.")
                elif text in ("/t1_stop", "/rev_stop"):
                    rev_auto_enabled = False
                    send_tg("Tight 1 (24h-reversion) Auto-trade OFF.")
                # ---- Tight 3 = S/R Sweep SHORT (bear engine): /t3_start /t3_stop ----
                elif text == "/ema_alert":
                    send_tg("Scanning daily EMA" + str(EMA_ALERT_SPAN) + " crosses, one moment...")
                    try:
                        _u, _d = _ema_alert_scan()
                        send_tg(_ema_alert_message(_u, _d))
                    except Exception as _e:
                        send_tg("EMA alert scan failed: " + str(_e))
                elif text == "/ema_alert_on":
                    ema_alert_auto = True
                    send_tg("Daily EMA" + str(EMA_ALERT_SPAN) + " alert ON - fires at " +
                            f"{EMA_ALERT_HOUR_UTC:02d}:{EMA_ALERT_MINUTE:02d}" +
                            " UTC (noon NZ, 1pm after daylight saving).")
                elif text == "/ema_alert_off":
                    ema_alert_auto = False
                    send_tg("Daily EMA" + str(EMA_ALERT_SPAN) + " alert OFF. /ema_alert still works on demand.")
                elif text == "/t7_start":
                    if not REV7_ENGINE_ENABLED:
                        send_tg("Tight 7 is disabled at build level (REV7_ENGINE_ENABLED=0).")
                    else:
                        rev7l_auto_enabled = rev7s_auto_enabled = True
                        send_tg("Tight 7 ON: LONG = deep-dip, SHORT = laggards.")
                elif text == "/l_start":
                    l_auto_enabled = l2_auto_enabled = True
                    send_tg("L1 + L2 signals ON (signal only, no orders).")
                elif text == "/l_stop":
                    l_auto_enabled = l2_auto_enabled = False
                    send_tg("L1 + L2 signals OFF.")
                elif text == "/l1_start":
                    l_auto_enabled = True; send_tg("L1 signals ON.")
                elif text == "/l1_stop":
                    l_auto_enabled = False; send_tg("L1 signals OFF.")
                elif text == "/l2_start":
                    l2_auto_enabled = True; send_tg("L2 signals ON (only while the rally gate is open).")
                elif text == "/l2_stop":
                    l2_auto_enabled = False; send_tg("L2 signals OFF.")
                elif text == "/smcs_start":
                    smcs_auto_enabled = True; send_tg("SMC SHORT signals ON (signal only).")
                elif text == "/smcs_stop":
                    smcs_auto_enabled = False; send_tg("SMC SHORT signals OFF.")
                elif text == "/l_status":
                    send_tg(l_status_text())
                elif text == "/t7_stop":
                    rev7l_auto_enabled = rev7s_auto_enabled = False
                    send_tg("Tight 7 Auto-trade OFF.")
                elif text == "/t7_status":
                    try:
                        _g7 = revl_gate_state()
                    except Exception:
                        _g7 = None
                    _lc = _rev7_rank.get("long_cut"); _sc = _rev7_rank.get("short_cut")
                    send_tg("Tight 7 (relative strength vs BTC, " +
                            str(REV7_RS_BARS * 15 // 60) + "h window)\n" +
                            "LONG: " + ("ON" if rev7l_auto_enabled else "OFF") +
                            " | Open " + str(len(rev7l_open_trades)) + "/" + str(REV7L_MAX_CONCURRENT) +
                            " | Pending " + str(len(rev7l_pending)) + "\n" +
                            "SHORT: " + ("ON" if rev7s_auto_enabled else "OFF") +
                            " | Open " + str(len(rev7s_open_trades)) + "/" + str(REV7S_MAX_CONCURRENT) +
                            " | Pending " + str(len(rev7s_pending)) + "\n" +
                            "Rule: rank every liquid coin by (its " + str(REV7_RS_BARS * 15 // 60) +
                            "h return - BTC's). Buy the top " + str(round(REV7_LONG_PCT * 100)) +
                            "% but ONLY while BTC itself is DOWN; sell the bottom " +
                            str(round(REV7_SHORT_PCT * 100)) + "% with ATR% >= " +
                            str(round(REV7_SHORT_ATRP_MIN * 100, 1)) + "%\n" +
                            "LONG exit: stop -" + str(round(REV7L_DSTOP_PCT * 100)) + "%, arm +" +
                            str(round(REV7L_TRAIL_ARM * 100)) + "% then close on a " +
                            str(round(REV7L_TRAIL_GIVE * 100, 1)) + "% give-back, else " +
                            str(REV7L_HOLD_SECONDS // 3600) + "h\n" +
                            "SHORT exit: stop +" + str(round(REV7S_DSTOP_PCT * 100)) + "%, arm +" +
                            str(round(REV7S_TRAIL_ARM * 100)) + "% then close on a " +
                            str(round(REV7S_TRAIL_GIVE * 100, 1)) + "% give-back, else " +
                            str(REV7S_HOLD_SECONDS // 3600) + "h\n" +
                            "Ranking: " + (("n=" + str(_rev7_rank.get("n", 0)) +
                             " long_cut " + (f"{_lc:+.4f}" if _lc is not None else "n/a") +
                             " short_cut " + (f"{_sc:+.4f}" if _sc is not None else "n/a") +
                             " btc_down " + str(_rev7_rank.get("btc_down"))) if _lc is not None
                             else "not built yet") + "\n" +
                            "RALLY GATE: " + (str(_g7) + " (" + str(_revl_gate.get("reason", "")) + ")") +
                            "\nA quiet T7 in a downtrend is the gate working, not a fault.")
                elif text == "/t3_start":
                    # 2026-09-09: /t3_* now drives the NEW slot engine (10d-low breakdown
                    # short, bear-gated). The retired HTF retest engine keeps /t3old_*.
                    if not REV3_ENGINE_ENABLED:
                        send_tg("Tight 3 is disabled at build level (REV3_ENGINE_ENABLED=0).")
                    else:
                        rev3_auto_enabled = True
                        send_tg("Tight 3 (10d-low breakdown SHORT, bear-gated) Auto-trade ON.")
                elif text == "/t3_stop":
                    rev3_auto_enabled = False
                    send_tg("Tight 3 Auto-trade OFF.")
                elif text == "/t3_status":
                    try:
                        _g = revl_gate_open()
                    except Exception:
                        _g = None
                    send_tg("Tight 3 (10d-low breakdown SHORT): " + ("ON" if rev3_auto_enabled else "OFF") +
                            " | Open: " + str(len(rev3_open_trades)) + "/" + str(REV_T3["max_concurrent"]) +
                            " | Pending: " + str(len(rev3_pending)) +
                            "\nRule: daily close below the " + str(REV3_LOW_WINDOW) + "-day low, "
                            "7d avg quote vol >= $" + f"{REV5B_MIN_QUOTE_VOL:,.0f}" + ", not already "
                            + str(round(REV5B_DD90_MIN * 100)) + "% off the 90d high" +
                            "\nEXIT: stop +" + str(round(REV5B_DSTOP_PCT * 100)) + "%, arm at +" +
                            str(round(REV5B_TRAIL_ARM * 100)) + "% then close on a " +
                            str(round(REV5B_TRAIL_GIVE * 100)) + "% give-back, else " +
                            str(REV_T3["hold_seconds"] // 86400) + "d time-stop" +
                            "\nBEAR GATE: " + ("ON" if REV3_BEAR_GATE else "OFF") +
                            " | long gate is currently " +
                            ("OPEN -> T3 is standing down" if _g else
                             ("SHUT -> T3 is armed" if _g is False else "UNREADABLE -> T3 stands down")) +
                            "\nA quiet T3 in a strong uptrend is the gate working, not a fault.")
                elif text == "/t3old_status":
                    lines_s = ("Tight 3 (HTF clean-break retest, both sides): " + ("ON" if t3_scalp_auto_enabled else "OFF") +
                               " | Open: " + str(len(t3s_open_trades)) + "/" + str(T3_MAX_CONCURRENT) +
                               " | Pending: " + str(len(t3s_pending)) +
                               "\nLevels: " + ",".join(T3B_TIMEFRAMES) + " pivots K=" + str(T3B_PIVOT_K) +
                               " | clean break only (<=1 prior touch)" +
                               "\nBreak vol >=" + str(T3B_VOL_MULT) + "x med | ext " +
                               str(round(T3B_EXT_MIN*100)) + "-" + str(round(T3B_EXT_MAX*100)) + "%" +
                               " | retest <=" + str(T3B_RETEST_MAX) + " bars, vol >= break vol" +
                               "\nSL " + str(T3B_SL_ATR) + "xATR | TP " + str(T3B_TP_R) + "R | ATR%>=" +
                               str(round(T3B_ATRP_MIN*100, 1)) + "% | vol>=$" + str(int(T3B_MIN_QUOTE_VOL/1e6)) + "M" +
                               " | risk $" + str(int(T3_RISK_USDT)) + " flat" +
                               "\nCached levels: " + str(sum(len(x) for x in t3b_levels.values())) +
                               " on " + str(len(t3b_levels)) + " coins")
                    for _sym, _p in list(t3s_pending.items()):
                        lines_s += "\n[pending] " + _sym + " " + _p.get("dir", "?") + " @ " + str(round(_p["entry"], 6))
                    for _oid, ts in list(t3s_open_trades.items()):
                        lines_s += ("\n" + ts["symbol"] + " " + ts.get("dir", "?") + " | entry " +
                                    str(ts.get("entry_fill", ts["entry"])) + " | SL " + str(round(ts["sl"], 6)) +
                                    " | TP " + str(round(ts["tp"], 6)))
                    send_tg(lines_s)
                # ---- Tight 1 = 24h-reversion (2026-08-20) ----
                # /rev_status kept as an alias for T1 detail
                elif text in ("/rev_status", "/t1_status"):
                    _btc = rev_btc_regime()
                    lines_r = ("Tight 1 (24h-reversion): " + ("ON" if rev_auto_enabled else "OFF") +
                               " | Open: " + str(len(rev_open_trades)) + "/" + str(REV_MAX_CONCURRENT) +
                               " | Pending: " + str(len(rev_pending)) +
                               "\nTrigger: " + str(round(REV_T1["ret_thr"] * 100, 1)) + "% over 24h + range edge + vol >=" +
                               str(REV_T1["vol_mult"]) + "x" +
                               "\nLONG SL " + str(REV_LONG_SL_ATR) + "xATR TP " + str(REV_LONG_TP_R) + "R | " +
                               "SHORT SL " + str(REV_SHORT_SL_ATR) + "xATR TP " + str(REV_SHORT_TP_R) + "R" +
                               "\nBTC 4d: " + (f"{_btc*100:+.1f}%" if _btc is not None else "n/a") +
                               " (gate +/-" + str(round(REV_BTC_THR * 100)) + "%)" +
                               " | risk $" + str(int(REV_RISK_USDT)))
                    for _sym, _p in list(rev_pending.items()):
                        lines_r += "\n[pending] " + _sym + " " + _p["pos_side"] + " @ " + str(round(_p["entry"], 6))
                    for _oid, _t in list(rev_open_trades.items()):
                        lines_r += ("\n" + _t["symbol"] + " " + _t["pos_side"] + " | entry " +
                                    str(_t.get("entry_fill", _t["entry"])) + " | SL " + str(round(_t["sl"], 6)) +
                                    " | TP " + str(round(_t["tp"], 6)))
                    send_tg(lines_r)
                # ---- Tight 2 detail (ceiling 24h-reversion) ----
                elif text == "/t2_status":
                    lines2 = ("Tight 2 (24h-reversion ceiling): " + ("ON" if rev2_auto_enabled else "OFF") +
                              " | Open: " + str(len(rev2_open_trades)) + "/" + str(REV2_MAX_CONCURRENT) +
                              " | Pending: " + str(len(rev2_pending)) +
                              "\nTrigger: " + str(round(REV2_RET_THR * 100, 1)) + "% over 24h + range edge + vol " +
                              str(REV2_VOL_MULT) + "-" + str(REV2_VOL_MULT_MAX) + "x + ATR%<" + str(round(REV2_ATRP_MAX*100,1)) + "%" +
                              " | risk $" + str(int(REV2_RISK_USDT)))
                    for _sym, _p in list(rev2_pending.items()):
                        lines2 += "\n[pending] " + _sym + " " + _p["pos_side"] + " @ " + str(round(_p["entry"], 6))
                    for _oid, _t in list(rev2_open_trades.items()):
                        lines2 += ("\n" + _t["symbol"] + " " + _t["pos_side"] + " | entry " +
                                   str(_t.get("entry_fill", _t["entry"])) + " | SL " + str(round(_t["sl"], 6)) +
                                   " | TP " + str(round(_t["tp"], 6)))
                    send_tg(lines2)
                # ---- Tight 4 = 4h range-extreme reversion SHORT: /t4_start /t4_stop ----
                elif text == "/t4_start":
                    if not REV4_ENGINE_ENABLED:
                        send_tg("Tight 4 (4h-reversion short) is disabled at build level (REV4_ENGINE_ENABLED=0).")
                    else:
                        rev4_auto_enabled = True
                        send_tg("Tight 4 (4h-reversion short) Auto-trade ON.")
                elif text == "/t5_start":
                    if not REV5_ENGINE_ENABLED:
                        send_tg("Tight 5 (crash-continuation short) is disabled at build level (REV5_ENGINE_ENABLED=0).")
                    else:
                        rev5_auto_enabled = True
                        send_tg("Tight 5 (crash-continuation short) Auto-trade ON.")
                elif text == "/t5_stop":
                    rev5_auto_enabled = False
                    send_tg("Tight 5 (crash-continuation short) Auto-trade OFF.")
                # ---- LONG LEGS (T3L/T4L/T5L/T6L): /long_start /long_stop /long_status ----
                elif text == "/long_start":
                    if not REVL_ENGINE_ENABLED:
                        send_tg("Long legs are disabled at build level (REVL_ENGINE_ENABLED=0).")
                    else:
                        rev3l_auto_enabled = rev4l_auto_enabled = True
                        rev5l_auto_enabled = rev6l_auto_enabled = True
                        send_tg("Long legs (T3L/T4L/T5L/T6L) Auto-trade ON.")
                elif text == "/long_stop":
                    rev3l_auto_enabled = rev4l_auto_enabled = False
                    rev5l_auto_enabled = rev6l_auto_enabled = False
                    send_tg("Long legs Auto-trade OFF.")
                elif text == "/long_status":
                    _g = revl_gate_open()
                    _br = _revl_gate.get("breadth")
                    _ls = ("LONG LEGS: " + ("ON" if rev4l_auto_enabled else "OFF") +
                           "\nMarket gate: " + ("OPEN - longs may fire" if _g else "CLOSED - no long entries") +
                           "\n  BTC above EMA50>EMA200: " + str(_revl_gate.get("btc_up")) +
                           "\n  breadth: " + (f"{_br*100:.0f}%" if _br is not None else "sampling") +
                           " (need >" + str(round(REVL_BREADTH_MIN * 100)) + "%)" +
                           "\nThe gate is open on roughly 23% of days by design; the shorts run the rest." +
                           "\nT3L 30d-high break +vol | T4L quiet base 3-up | T5L base+vol | T6L low-beta base" +
                           "\nEXIT: stop -" + str(round(REVL_DSTOP_PCT * 100)) + "%, then trail from peak. " +
                           "T6L caps a winner at +" + str(round(REV6L_TP_CAP * 100)) + "%." +
                           "\nRisk $" + str(REVL_RISK_USDT) + " per trade | leverage up to " + str(REVL_LEVERAGE) + "x (lowered per trade so liquidation sits beyond the stop)")
                    for _nm, _bk in (("T3L", rev3l_open_trades), ("T4L", rev4l_open_trades),
                                     ("T5L", rev5l_open_trades), ("T6L", rev6l_open_trades)):
                        _ls += f"\n{_nm}: open {len(_bk)}"
                    send_tg(_ls)

                # ---- Tight 6 = ATR%-gated range-extreme reversion: /t6_start /t6_stop ----
                elif text == "/t6_start":
                    if not REV6_ENGINE_ENABLED:
                        send_tg("Tight 6 (ATR-gated reversion) is disabled at build level (REV6_ENGINE_ENABLED=0).")
                    else:
                        rev6_auto_enabled = True
                        send_tg("Tight 6 (ATR-gated range-extreme reversion) Auto-trade ON.")
                elif text == "/t6_stop":
                    rev6_auto_enabled = False
                    send_tg("Tight 6 (ATR-gated range-extreme reversion) Auto-trade OFF.")
                elif text == "/t6_status":
                    lines6 = ("Tight 6 (ATR-gated range-extreme reversion, BOTH legs): " +
                              ("ON" if rev6_auto_enabled else "OFF") +
                              " | Open: " + str(len(rev6_open_trades)) + "/" + str(REV6_MAX_CONCURRENT) +
                              " | Pending: " + str(len(rev6_pending)) +
                              "\nTrigger: close at the edge of its " + str(REV6_POS_WINDOW * 15 // 60) +
                              "h range (pos<=" + str(REV6_EXTREME) + " or >=" + str(round(1 - REV6_EXTREME, 4)) + ")" +
                              "\nGates: ATR% >= " + str(round(REV6_ATRP_MIN * 100, 2)) + "% | bar qv >= $" +
                              f"{REV6_MIN_BAR_QV:,.0f}" + " | range regime CALM" +
                              "\nSL " + str(REV6_SL_ATR) + "xATR | TP " + str(REV6_TP_R) + "R | hold " +
                              str(REV6_HOLD_SECONDS // 3600) + "h | cooldown " +
                              str(REV6_COOLDOWN_SECONDS // 60) + "m | risk $" + str(REV6_RISK_USDT) +
                              "\nNo CVD, no flow gate, no volume filter - all three measured WORSE here.")
                    for _sym, _p in list(rev6_pending.items()):
                        lines6 += "\n[pending] " + _sym + " " + _p["pos_side"] + " @ " + str(round(_p["entry"], 6))
                    for _oid, _t in list(rev6_open_trades.items()):
                        lines6 += ("\n" + _t["symbol"] + " " + _t["pos_side"] + " | entry " +
                                   str(_t.get("entry_fill", _t["entry"])) + " | SL " + str(round(_t["sl"], 6)) +
                                   " | TP " + str(round(_t["tp"], 6)))
                    send_tg(lines6)
                elif text == "/t4_stop":
                    rev4_auto_enabled = False
                    send_tg("Tight 4 (4h-reversion short) Auto-trade OFF.")
                elif text == "/t4_status":
                    _btc4 = rev_btc_regime()
                    lines4 = ("Tight 4 (no-stop fixed-time reversion, SHORT only): " +
                              ("ON" if rev4_auto_enabled else "OFF") +
                              " | Open: " + str(len(rev4_open_trades)) + "/" + str(REV4_MAX_CONCURRENT) +
                              " | Pending: " + str(len(rev4_pending)) +
                              "\nTrigger: close AT the high of its " + str(REV4_POS_WINDOW * 15 // 60) +
                              "h range (pos >= " + str(round(1 - REV4_EXTREME, 4)) + ")" +
                              "\nGates: ATR% >= " + str(round(REV4_ATRP_MIN * 100, 2)) + "% | bar qv >= $" +
                              f"{REV4_MIN_BAR_QV:,.0f}" +
                              ("\nAsia filter: ON (" + str(REV4_ASIA_HOUR) + ":00 UTC range must have broken DOWN)"
                               if REV4_ASIA_FILTER else "\nAsia filter: OFF") +
                              ("\nSMC filter: ON (skip if a liquidity sweep of the highs already fired)"
                               if REV4_SMC_FILTER else "\nSMC filter: OFF") +
                              "\nEXIT: market close after " + str(REV4_HOLD_SECONDS // 3600) +
                              "h. No TP. Disaster stop only, " + str(round(REV4_DSTOP_PCT * 100)) + "% away." +
                              "\nSize: $" + f"{REV4_NOTIONAL_USDT:,.0f}" + " notional/position x " +
                              str(REV4_MAX_CONCURRENT) + " slots = $" +
                              f"{REV4_NOTIONAL_USDT * REV4_MAX_CONCURRENT:,.0f}" + " max exposure" +
                              " | cooldown " + str(REV4_COOLDOWN_SECONDS // 60) + "m" +
                              "\nNo BTC regime gate, no CVD, no flow gate - none are in the validated spec." +
                              "\nThe 24h timer is the real exit - a position sitting far from its SL is NORMAL here.")
                    for _sym, _p in list(rev4_pending.items()):
                        lines4 += "\n[pending] " + _sym + " " + _p["pos_side"] + " @ " + str(round(_p["entry"], 6))
                    for _oid, _t in list(rev4_open_trades.items()):
                        _left = REV4_HOLD_SECONDS - (time.time() - _t.get("open_ts", time.time()))
                        lines4 += ("\n" + _t["symbol"] + " " + _t["pos_side"] + " | entry " +
                                   str(_t.get("entry_fill", _t["entry"])) + " | SL " + str(round(_t["sl"], 6)) +
                                   " | closes in " + str(max(0, int(_left // 60))) + "m")
                    send_tg(lines4)
                elif _n_handle_cmd(text):
                    pass
                elif text == "/status":
                    # 2026-10-07: was a hard-coded legacy list (old T1-T7, showed retired
                    # engines ON). Now generated from the live slot map.
                    send_tg(slotmap_status_text())
                elif text == "/why":
                    send_tg(why_report_text(reset=False))
        except Exception as e:
            print(f"[TG CMD] error: {e}")
        time.sleep(1)



# ============================================================================
# ============================================================================
# ==================== TIGHT 3 = S/R SWEEP SHORT (2026-08-23) =================
# Faisal's own SMC engine (Equal-Highs / strong-S-R liquidity sweep), polished
# from fee-dead to a real fee-surviving edge and coded as T3. SEPARATE engine
# from the swing 24h-reversion (T1/T2): own cap, own /t3_start. Reuses the same
# tested order infra (place_sl_guarded / place_tp_guarded / depth_ok / journal)
# and the same resting-limit -> pending -> filled flow as the rev engines.
#
# WHY THIS SHAPE (measured, not invented):
#   The raw sweep idea was DEAD after fees: the tight sweep-SL made risk/entry
#   tiny (~0.65%), so a 0.10% round-trip ate ~0.15R/trade and every variant went
#   negative. Three fixes turned it positive and all three are load-bearing:
#     1. rf>=0.8% filter  - drop signals whose SL is <0.8% from entry (the ones
#        fees destroy). THIS is the main lever.
#     2. BTC bear_soft gate - only short when BTC 4d-return <= +3% (this is a
#        directional SHORT engine; it loses in BTC up-months, so it stays out).
#     3. strong S/R cluster (>=2 swing-highs at one level), not just a double top.
#
# SIGNAL (all on 15m):
#   - levels come from 12H/1D/2D fractal pivots (K=3), rebuilt every 6h from 1h
#     klines; a pivot is only usable K+1 HTF bars after it printed (no lookahead).
#   - CLEAN BREAK: a 15m close beyond the level, on a level touched <=1 time before.
#   - the break bar's volume >= 2x the 96-bar median; price extends 1-12% past it.
#   - within 8 bars price returns, touches the level and CLOSES holding it, on
#     volume >= the break bar's volume -> resting LIMIT entry there, break direction.
#   - SL = 2.5xATR(15m), TP = 2R, 72h time-stop, own cap separate from T1/T2.
#   - BTC gate: skip if BTC 4d-return > T3_BTC_MAX (bear_soft = +3%).
#
# BACKTEST (8mo, 249-coin 15m, maker+taker fees, realistic slippage sim):
#   ~9 trades/wk, win ~35%, meanR +0.23, +$345 at flat $5 over 8mo, holdout
#   both halves positive, random-side control strongly negative (genuine edge).
#   HONEST: this is a BEAR/CORRECTION engine. It is strong in dump months and
#   weak/negative in BTC up-months - run it as a bear hedge, not all-weather.
#   Small live test sizing until proven forward.
# Commands: /t3_start /t3_stop /t3_status  (globals named t3s_* / T3_* so the
#   existing /status + command wiring is unchanged).
# ============================================================================
T3_ENGINE_ENABLED   = os.environ.get("T3_ENGINE_ENABLED", "0") == "1"   # master build flag
t3_scalp_auto_enabled = AUTO_RESUME_ON_START   # runtime on/off via /t3_start /t3_stop (name kept for /status wiring)

# ---------------------------------------------------------------------------
# TIGHT 3 = HTF CLEAN-BREAK RETEST  (2026-08-26 rebuild; replaces the S/R sweep
# short, which was measured dead: 3,888-combo sweep, 2% of TEST cells positive).
#
# THE RULE
#   1. Build fractal pivot levels on RESAMPLED higher-timeframe bars (12H / 1D / 2D)
#      from 1h klines. A level = the extreme of +/-K HTF bars, and it is only
#      knowable K+1 HTF bars later, so there is no lookahead.
#   2. CLEAN BREAK: price closes beyond the level by > T3B_TOL, and the level had
#      been touched EXACTLY ONCE before (i.e. it never turned price away). This is
#      the core discovery and it is the OPPOSITE of the textbook - measured over
#      all six timeframe x K combinations, "clean" levels were positive in BOTH
#      halves while already-tested levels were negative on TEST in all six.
#      A level with defenders behind it is a TRAP; a virgin level really breaks.
#   3. The break bar's volume >= T3B_VOL_MULT x the 96-bar median.
#   4. Price then extends T3B_EXT_MIN..T3B_EXT_MAX past the level.
#   5. Within T3B_RETEST_MAX bars it comes back, touches the level and CLOSES
#      holding it, on volume >= the break bar's volume.
#   6. Resting LIMIT entry at that retest close, in the break direction.
#      SL = T3B_SL_ATR x ATR(15m), TP = T3B_TP_R (RR 2.0 measured optimal).
#
# BACKTEST (Nov 2025 - Jul 2026, 15m, $2M excl-top-20, 20bps, flat $5)
#   n=454 | 12.6 trades/wk | meanR +0.390 | win 48.0% | PnL +$884
#   TRAIN +0.378 / TEST +0.405   (TEST is the better half - no decay)
#   Monthly 9/9 positive (worst month +0.206)
#   Side-flip -0.188 (Aug -0.289) -> gap +0.578 | placebo (tested levels) TEST -0.083
#   Holdout A +0.325 / B +0.471 | 162 coins, 99 positive, top-3 only 15% of PnL
#   SL x TP x hold grid, 36 cells: TEST median +0.279, 100% positive
#   Slippage: 0bps +0.426 | 50bps +0.335 | 100bps +0.244  (very cost-tolerant)
#   Untouched OOS 26 Jul-24 Aug 2026: n=19, meanR +0.695, win 57.9%
#   Legs: LONG +0.306 / SHORT +0.460 - both positive in both halves, so BOTH run.
#   Per timeframe: 12H +0.404 | 1D +0.352 | 2D +0.268 - all three work alone.
# HONEST LIMITS: ext and retest-window bounds were chosen on the full 8mo (not
# TRAIN-only); Aug OOS n is only 19. Keep T3_RISK_USDT small until live n grows.
#
# WHY THIS IS NOT A SCALP: shortening it destroys it (4h hold = +$40 vs 72h = +$884).
# It is born from multi-day levels and needs 2-3 days to run.
# ---------------------------------------------------------------------------
T3B_TIMEFRAMES      = os.environ.get("T3B_TIMEFRAMES", "12H,1D,2D").split(",")
T3B_PIVOT_K         = int(os.environ.get("T3B_PIVOT_K", 3))        # +/-3 HTF bars. BIGGEST lever: K1 +0.211 -> K3 +0.308
T3B_TOL             = float(os.environ.get("T3B_TOL", 0.003))      # touch / break tolerance
T3B_HOLD_TOL        = float(os.environ.get("T3B_HOLD_TOL", 0.0015))# retest must close within this of the level
T3B_VOL_MULT        = float(os.environ.get("T3B_VOL_MULT", 2.0))   # break-bar volume vs 96-bar median
T3B_RETEST_VOL_MULT = float(os.environ.get("T3B_RETEST_VOL_MULT", 1.0))  # retest vol >= this x break vol
T3B_EXT_MIN         = float(os.environ.get("T3B_EXT_MIN", 0.01))   # must push >=1% past the level
T3B_EXT_MAX         = float(os.environ.get("T3B_EXT_MAX", 0.12))   # but <=12% (further = stop too far away)
T3B_RETEST_MAX      = int(os.environ.get("T3B_RETEST_MAX", 8))     # retest within 8 bars (2h) of the break
T3B_ATRP_MIN        = float(os.environ.get("T3B_ATRP_MIN", 0.004)) # ATR14/price floor - cost in R
T3B_MAX_LEVEL_AGE   = int(os.environ.get("T3B_MAX_LEVEL_AGE", 45)) # HTF bars a level stays live
T3B_SL_ATR          = float(os.environ.get("T3B_SL_ATR", 2.5))
T3B_TP_R            = float(os.environ.get("T3B_TP_R", 2.0))       # RR 2.0. Swept: 1.5 -> win 55% but PnL -17%; 2.5/3.0 both worse.
T3B_LEVEL_REFRESH_S = int(os.environ.get("T3B_LEVEL_REFRESH_S", 21600))  # rebuild HTF levels every 6h
T3B_LEVEL_1H_LIMIT  = int(os.environ.get("T3B_LEVEL_1H_LIMIT", 1000))    # 1h bars per symbol (~41 days)

T3_ATR_LEN          = int(os.environ.get("T3_ATR_LEN", 14))
T3_FILL_BARS        = int(os.environ.get("T3_FILL_BARS", 4))          # cancel resting limit after 4 bars (1h)
T3_HOLD_SECONDS     = int(os.environ.get("T3_HOLD_SECONDS", 288 * 15 * 60))  # 72h max hold (matches backtest)
T3_COOLDOWN_SECONDS = int(os.environ.get("T3_COOLDOWN_SECONDS", 21600))      # 6h per-coin after a signal
T3_LOSS_COOLDOWN_S  = int(os.environ.get("T3_LOSS_COOLDOWN_S", 86400))       # 1d ban after an SL
T3_SL_CAP_PCT       = float(os.environ.get("T3_SL_CAP_PCT", 0.06))    # skip if SL distance > 6% of price
T3_RISK_USDT        = float(os.environ.get("T3_RISK_USDT", 3.0))      # small until live n grows
T3_LEVERAGE         = int(os.environ.get("T3_LEVERAGE", 10))
T3_MAX_CONCURRENT   = int(os.environ.get("T3_MAX_CONCURRENT", 5))     # own slot cap, separate from swing (T1/T2)
T3_MAX_MARGIN_USDT  = float(os.environ.get("T3_MAX_MARGIN_USDT", 40))
T3B_MIN_QUOTE_VOL   = 10_000_000   # 2026-08-27: $2M -> $10M. This is the fix for coin
                                   # concentration, which was the engine's real weakness:
                                   # at $2M the top-3 coins were 41% of PnL and dropping
                                   # them left TEST at +0.035 (fragile); at $10M top-3 is
                                   # 33% and ex-top-3 TEST is +0.141 (solid). $30M breaks
                                   # it again (top-3 85%), so do not raise further.
T3_EXCLUDE_TOP_N    = int(os.environ.get("T3_EXCLUDE_TOP_N", 20))
T3_MAX_SYMBOLS      = int(os.environ.get("T3_MAX_SYMBOLS", 600))
T3_SCAN_SECONDS     = int(os.environ.get("T3_SCAN_SECONDS", 300))
T3_REGIME_MAX_BTC   = -0.03   # 2026-08-28: T3 only scans when BTC 4d return < -3%.
                              # See the long note in t3_scalp_loop for the numbers.
# legacy names kept so /status and old env vars do not break
T3_BTC_GATE         = os.environ.get("T3_BTC_GATE", "0") == "1"
T3_BTC_MAX          = float(os.environ.get("T3_BTC_MAX", 0.03))
T3_BTC_WINDOW       = int(os.environ.get("T3_BTC_WINDOW", 384))
T3_TP_R             = T3B_TP_R

# globals named t3s_* so /status + command handlers are unchanged
t3s_open_trades   = {}    # order_id -> live trade
t3s_pending       = {}    # symbol   -> resting limit awaiting fill
t3s_last_fire     = {}    # symbol   -> ts of last entry
t3s_loss_until    = {}    # symbol   -> ts until which coin is banned (after SL)


def t3s_in_cooldown(symbol):
    now = time.time()
    if now < t3s_loss_until.get(symbol, 0):
        return True
    if now - t3s_last_fire.get(symbol, 0) < T3_COOLDOWN_SECONDS:
        return True
    return False


def t3s_symbol_busy(symbol):
    if symbol in t3s_pending:
        return True
    if any(t.get("symbol") == symbol for t in t3s_open_trades.values()):
        return True
    try:
        if symbol in all_open_symbols():
            return True
    except Exception:
        pass
    return False


def t3_btc_regime():
    """BTC 4-day return. None if unreadable (then we skip, never guess)."""
    try:
        candles = get_candles("BTC-USDT", limit=T3_BTC_WINDOW + 5, interval="15m")
        if not candles or len(candles) < T3_BTC_WINDOW + 1:
            return None
        closes = [cl(c) for c in candles]
        past, now_px = closes[-(T3_BTC_WINDOW + 1)], closes[-1]
        if past <= 0:
            return None
        return now_px / past - 1.0
    except Exception as e:
        print(f"[T3 BTC] {e}")
        return None


t3b_levels     = {}    # symbol -> list of level dicts, rebuilt every T3B_LEVEL_REFRESH_S
t3b_levels_ts  = {}    # symbol -> unix ts of last rebuild


def _t3b_resample(candles, group):
    """Fold 1h candles into HTF bars of `group` hours. Returns (highs, lows)."""
    n = (len(candles) // group) * group
    highs, lows = [], []
    for i in range(0, n, group):
        chunk = candles[i:i + group]
        highs.append(max(h(c) for c in chunk))
        lows.append(min(l(c) for c in chunk))
    return highs, lows


def t3b_build_levels(symbol):
    """Fractal pivot levels on 12H / 1D / 2D bars, built from 1h klines.
    A pivot at index p is only KNOWABLE at p+K, so `ready_ms` marks the first
    millisecond the level may be used - this is what keeps it lookahead-free."""
    candles = get_candles(symbol, limit=T3B_LEVEL_1H_LIMIT, interval="1h")
    if not candles or len(candles) < 120:
        return []
    try:
        t0 = int(candles[0].get("time") or candles[0].get("T") or 0)
        t1 = int(candles[1].get("time") or candles[1].get("T") or 0)
        bar_ms = abs(t1 - t0) or 3600000
    except Exception:
        bar_ms = 3600000
    base_ms = int(candles[0].get("time") or candles[0].get("T") or 0)
    K = T3B_PIVOT_K
    out = []
    for tf in T3B_TIMEFRAMES:
        group = {"12H": 12, "1D": 24, "2D": 48}.get(tf.strip().upper())
        if not group:
            continue
        highs, lows = _t3b_resample(candles, group)
        nb = len(highs)
        if nb < 2 * K + 4:
            continue
        for p in range(K, nb - K):
            wh = highs[p - K:p + K + 1]
            wl = lows[p - K:p + K + 1]
            if highs[p] == max(wh) and wh.index(max(wh)) == K:
                out.append({"tf": tf, "level": highs[p], "is_res": True,
                            "ready_ms": base_ms + (p + K + 1) * group * bar_ms,
                            "dead_ms": base_ms + (p + K + 1 + T3B_MAX_LEVEL_AGE) * group * bar_ms})
            if lows[p] == min(wl) and wl.index(min(wl)) == K:
                out.append({"tf": tf, "level": lows[p], "is_res": False,
                            "ready_ms": base_ms + (p + K + 1) * group * bar_ms,
                            "dead_ms": base_ms + (p + K + 1 + T3B_MAX_LEVEL_AGE) * group * bar_ms})
    return out


def t3b_levels_for(symbol):
    now = time.time()
    if now - t3b_levels_ts.get(symbol, 0) > T3B_LEVEL_REFRESH_S or symbol not in t3b_levels:
        try:
            t3b_levels[symbol] = t3b_build_levels(symbol)
        except Exception as e:
            print(f"[T3 LEVELS {symbol}] {e}")
            t3b_levels.setdefault(symbol, [])
        t3b_levels_ts[symbol] = now
    return t3b_levels.get(symbol, [])


def t3b_check_signal(symbol):
    """Clean-break retest. Returns (side, entry, sl, tp) or None.
    Mirrors the backtest exactly: the retest must be the LAST CLOSED 15m bar, so
    the entry limit sits at a price that has just printed and nothing is peeked at."""
    levels = t3b_levels_for(symbol)
    if not levels:
        return None
    need = 96 + T3_ATR_LEN + T3B_RETEST_MAX + 40
    candles = get_candles(symbol, limit=need, interval="15m")
    if not candles or len(candles) < 96 + T3B_RETEST_MAX + 5:
        return None
    highs  = [h(c) for c in candles]
    lows   = [l(c) for c in candles]
    closes = [cl(c) for c in candles]
    vols   = [v(c) for c in candles]
    try:
        times = [int(c.get("time") or c.get("T") or 0) for c in candles]
    except Exception:
        times = [0] * len(candles)
    n = len(candles)
    t = n - 1                      # the retest must be THIS bar (last closed)
    atr_vals = atr_series(highs, lows, closes, T3_ATR_LEN)
    atr = atr_vals[-1] if atr_vals else 0
    if not atr or atr <= 0:
        return None
    px = closes[t]
    if px <= 0 or atr / px < T3B_ATRP_MIN:
        return None
    if (T3B_SL_ATR * atr) / px > T3_SL_CAP_PCT:
        return None
    med_vol = sorted(vols[-96:])[48] if len(vols) >= 96 else 0
    if med_vol <= 0:
        return None

    best = None
    for lv in levels:
        level = lv["level"]
        is_res = lv["is_res"]
        if level <= 0:
            continue
        # the retest bar must touch the level and CLOSE holding it
        if is_res:
            touched = lows[t] <= level * (1 + T3B_TOL)
            held    = closes[t] >= level * (1 - T3B_HOLD_TOL)
        else:
            touched = highs[t] >= level * (1 - T3B_TOL)
            held    = closes[t] <= level * (1 + T3B_HOLD_TOL)
        if not (touched and held):
            continue

        # walk back to find the break bar inside the retest window
        brk = None
        for j in range(t - 1, max(t - 1 - T3B_RETEST_MAX, 0) - 1, -1):
            if times[j] and times[j] < lv["ready_ms"]:
                break
            if times[j] and lv["dead_ms"] and times[j] > lv["dead_ms"]:
                continue
            broke = (closes[j] > level * (1 + T3B_TOL)) if is_res \
                    else (closes[j] < level * (1 - T3B_TOL))
            if broke:
                brk = j
            elif brk is not None:
                break            # found the start of the break run
        if brk is None:
            continue
        # earliest bar of that break run
        while brk - 1 >= 0 and brk - 1 > t - 1 - T3B_RETEST_MAX:
            prev_broke = (closes[brk - 1] > level * (1 + T3B_TOL)) if is_res \
                         else (closes[brk - 1] < level * (1 - T3B_TOL))
            if prev_broke:
                brk -= 1
            else:
                break
        if times[brk] and times[brk] < lv["ready_ms"]:
            continue
        # the level must have been CLEAN: touched at most once before the break
        touches = 0
        start = max(0, brk - 96)
        for j in range(start, brk):
            if times[j] and times[j] < lv["ready_ms"]:
                continue
            ref = highs[j] if is_res else lows[j]
            if abs(ref - level) / level < T3B_TOL:
                touches += 1
        if touches > 1:
            continue
        # break-bar volume
        if vols[brk] < T3B_VOL_MULT * med_vol:
            continue
        # retest volume >= break volume
        if vols[t] < T3B_RETEST_VOL_MULT * vols[brk]:
            continue
        # extension past the level between the break and the retest
        ext = 0.0
        for j in range(brk, t + 1):
            e = (highs[j] - level) / level if is_res else (level - lows[j]) / level
            if e > ext:
                ext = e
        if ext < T3B_EXT_MIN or ext > T3B_EXT_MAX:
            continue

        side = "LONG" if is_res else "SHORT"
        # ORDER-FLOW GATE (continuation): the break must be backed by aggressors on
        # the break side. Flow opposing a break is a measured loser (-0.160), so this
        # one SKIPS rather than down-sizes.
        ok, _flow, _cov = flow_allows(symbol, side, False, label=" TIGHT 3")
        if not ok:
            continue
        entry = px
        dist = T3B_SL_ATR * atr
        sl = entry - dist if is_res else entry + dist
        tp = entry + T3B_TP_R * dist if is_res else entry - T3B_TP_R * dist
        cand = (side, entry, sl, tp, ext, lv["tf"])
        # prefer the highest timeframe if several levels qualify at once
        rank = {"2D": 3, "1D": 2, "12H": 1}.get(lv["tf"], 0)
        if best is None or rank > best[0]:
            best = (rank, cand)
    if best is None:
        return None
    side, entry, sl, tp, ext, tf = best[1]
    print(f"[T3 SIGNAL] {symbol} {side} tf={tf} ext={ext*100:.1f}% entry={entry}")
    return side, entry, sl, tp


def place_t3_limit(symbol, side, entry, sl, tp):
    """RESTING LIMIT (maker) at the retest close, LONG or SHORT."""
    try:
        set_leverage_api(symbol, T3_LEVERAGE)
        precision = symbol_precision.get(symbol, 4)
        risk_dist = abs(sl - entry)
        if risk_dist <= 0:
            return None
        risk_qty       = T3_RISK_USDT / risk_dist
        margin_cap_qty = (T3_MAX_MARGIN_USDT * T3_LEVERAGE) / entry
        qty = round(min(risk_qty, margin_cap_qty), precision)
        if qty <= 0:
            return None
        if side == "LONG":
            order_side, pos_side, close_side = "BUY", "LONG", "SELL"
        else:
            order_side, pos_side, close_side = "SELL", "SHORT", "BUY"
        if not depth_ok(symbol, entry, sl, qty, order_side):
            print(f"[T3 DEPTH SKIP] {symbol}")
            return "DEPTH_SKIP"
        required_margin = qty * entry / T3_LEVERAGE
        avail = get_available_margin()
        if avail is not None and avail < required_margin * 1.05:
            print(f"[T3 MARGIN SKIP] {symbol} need ~${required_margin:.2f}, have ${avail:.2f}")
            return "MARGIN_SKIP"
        if not rev_margin_allows(required_margin, get_balance()):
            print(f"[T3 BUDGET SKIP] {symbol} need ~${required_margin:.2f}")
            return "MARGIN_SKIP"
        url = BASE_URL + "/openApi/swap/v2/trade/order"
        params = build_signed_params({
            "symbol": symbol, "side": order_side, "positionSide": pos_side,
            "type": "LIMIT", "price": px_round(symbol, entry), "quantity": qty,
            "timeInForce": "GTC",
        })
        r = requests.post(url, params=params, headers={"X-BX-APIKEY": API_KEY}, timeout=10).json()
        oid = r.get("data", {}).get("order", {}).get("orderId", "N/A")
        if oid == "N/A":
            print(f"[T3 LIMIT FAIL] {symbol} qty={qty} px={entry} - BingX: {r}")
            return None
        t3s_pending[symbol] = {
            "order_id": oid, "symbol": symbol, "side": order_side, "pos_side": pos_side,
            "close_side": close_side, "dir": side, "entry": entry, "sl": sl, "tp": tp,
            "qty": qty, "placed_ts": time.time(),
        }
        send_tg(
            f"\u23f3 TIGHT 3 {symbol} {side} LIMIT RESTING (clean-break retest)\n"
            f"Entry: {round(entry, 6)} | SL: {round(sl, 6)} | TP: {round(tp, 6)}\n"
            f"Risk: ${T3_RISK_USDT} | cancels in {T3_FILL_BARS * 15}m"
        )
        return oid
    except Exception as e:
        print(f"[T3 ORDER {symbol}] {e}")
        return None


def track_t3_pending():
    """Promote resting T3 limits to live trades on fill (place SL+TP), cancel if unfilled."""
    if not t3s_pending:
        return
    now = time.time()
    for sym, p in list(t3s_pending.items()):
        try:
            status = check_order_status(p["order_id"], sym)
        except Exception as e:
            print(f"[T3 PEND {sym}] {e}")
            continue
        d = p.get("dir", "SHORT")
        if status == "FILLED":
            fill = get_fill_price(p["order_id"], sym, fallback=p["entry"])
            risk = (fill - p["sl"]) if d == "LONG" else (p["sl"] - fill)
            if risk <= 0:
                try:
                    place_market_order(sym, p["close_side"], p["qty"], p["pos_side"])
                except Exception as _e:
                    print(f"[T3 bad-fill close {sym}] {_e}")
                send_tg(f"\u26a0\ufe0f TIGHT 3 {sym} {d} bad fill (beyond SL) - closed, no naked risk.")
                t3s_last_fire[sym] = now
                t3s_pending.pop(sym, None)
                continue
            tp = fill + risk * T3B_TP_R if d == "LONG" else fill - risk * T3B_TP_R
            sl_id = place_sl_guarded(sym, p["close_side"], p["pos_side"], p["sl"], p["qty"])
            if sl_id is None:
                try:
                    place_market_order(sym, p["close_side"], p["qty"], p["pos_side"])
                except Exception as _e:
                    print(f"[T3 SL-FAIL emergency close {sym}] {_e}")
                send_tg(f"\u26a0\ufe0f TIGHT 3 {sym} {d} SL placement FAILED - position emergency-closed.")
                t3s_last_fire[sym] = now
                t3s_pending.pop(sym, None)
                continue
            tp_id = place_tp_guarded(sym, p["close_side"], p["pos_side"], tp, p["qty"], label="TIGHT 3")
            t3s_open_trades[p["order_id"]] = {
                "symbol": sym, "side": p["side"], "pos_side": p["pos_side"],
                "close_side": p["close_side"], "dir": d,
                "entry": p["entry"], "entry_fill": fill,
                "sl": p["sl"], "tp": tp, "total_qty": p["qty"], "risk_usdt": T3_RISK_USDT,
                "sl_id": sl_id, "tp_id": tp_id, "open_ts": now, "gone_strikes": 0,
                "label": "TIGHT 3",
            }
            t3s_last_fire[sym] = now
            t3s_pending.pop(sym, None)
            slip = abs(fill - p["entry"]) / p["entry"] * 100 if p["entry"] else 0
            _fv = p.get("flow"); _fc = p.get("flow_cover", 0)
            print(f"[FLOW LOG] {sym} {p.get('dir','?')} flow="
                  + ("n/a" if _fv is None else f"{_fv:+.3f}")
                  + f" covered={int(_fc or 0)}s")
            send_tg(
                f"\u2705 TIGHT 3 {sym} {d} FILLED (trade executed)\n"
                f"Entry: {fill} (limit {round(p['entry'], 6)}, slip {slip:.2f}%)\n"
                f"SL: {round(p['sl'], 6)} | TP: {round(tp, 6)} | Risk: ${T3_RISK_USDT}"
            )
            continue
        if now - p["placed_ts"] > T3_FILL_BARS * 15 * 60:
            try:
                cancel_order(sym, p["order_id"])
            except Exception as e:
                print(f"[T3 CANCEL {sym}] {e}")
            t3s_pending.pop(sym, None)
            send_tg(f"\u274e TIGHT 3 {sym} {d} LIMIT CANCELLED (unfilled {T3_FILL_BARS * 15}m) - margin released")


def track_t3_scalp_trades():
    """Time-stop + reconcile closed T3 positions, then journal. Two-strike exchange
    confirmation before declaring a position closed (no phantom closes).
    (Name kept as track_t3_scalp_trades so the loop wiring is unchanged.)"""
    if not t3s_open_trades:
        return
    now = time.time()
    for oid, t in list(t3s_open_trades.items()):
        sym = t["symbol"]
        d = t.get("dir", "SHORT")
        if now - t.get("open_ts", now) > T3_HOLD_SECONDS:
            try:
                place_market_order(sym, t["close_side"], t["total_qty"], t["pos_side"])
                for k in ("sl_id", "tp_id"):
                    if t.get(k) and t[k] != "N/A":
                        try:
                            cancel_order(sym, t[k])
                        except Exception:
                            pass
                ef = t.get("entry_fill", t.get("entry", 0))
                px = get_current_price(sym)
                pnl = None; exit_r = 0
                if px and ef:
                    rd = abs(ef - t["sl"])
                    if rd > 0:
                        move = (px - ef) if d == "LONG" else (ef - px)
                        pnl = move / rd * T3_RISK_USDT
                        exit_r = round(move / rd, 2)
                send_tg(f"\u23f1\ufe0f TIGHT 3 {sym} {d} time-stop closed | entry {ef}"
                        + (f" | {'+' if pnl >= 0 else '-'}${abs(round(pnl, 2))}" if pnl is not None else ""))
                journal_closed_trade({
                    "label": "TIGHT 3", "symbol": sym, "side": d, "entry": ef,
                    "result": "time-stop", "pnl": round(pnl, 2) if pnl is not None else 0,
                    "exit_r": exit_r,
                })
            except Exception as e:
                print(f"[T3 TIMESTOP {sym}] {e}")
            t3s_last_fire[sym] = now
            t3s_open_trades.pop(oid, None)
            continue
        gone = exchange_has_position(sym)
        if gone is None or gone:
            t["gone_strikes"] = 0
            continue
        t["gone_strikes"] = t.get("gone_strikes", 0) + 1
        if t["gone_strikes"] < 2:
            print(f"[T3] {sym} looks gone (strike 1/2) - waiting for confirmation")
            continue
        ef = t.get("entry_fill", t.get("entry", 0))
        t.setdefault("symbol", sym)
        t.setdefault("risk_usdt", T3_RISK_USDT)
        result, pnl, exit_r, exit_px = resolve_exit(t, "BUY" if d == "LONG" else "SELL", ef)
        if result == "SL":
            t3s_loss_until[sym] = now + T3_LOSS_COOLDOWN_S
        for k in ("sl_id", "tp_id"):
            if t.get(k) and t[k] != "N/A":
                try:
                    cancel_order(sym, t[k])
                except Exception:
                    pass
        emoji = "\u2705" if result == "TP" else ("\u274c" if result == "SL" else "\u2139\ufe0f")
        held_min = int((now - t.get("open_ts", now)) / 60)
        send_tg(f"{emoji} TIGHT 3 {sym} {d} {result} | entry {ef} | held {held_min}m")
        journal_closed_trade({
            "label": "TIGHT 3", "symbol": sym, "side": d, "entry": ef,
            "result": result, "pnl": round(pnl, 2), "exit_r": exit_r,
            "exit_px": round(exit_px, 8) if exit_px else 0,
        })
        t3s_last_fire[sym] = now
        t3s_open_trades.pop(oid, None)


def t3_scalp_loop():
    print("Tight 3 loop started - HTF CLEAN-BREAK RETEST (12H/1D/2D levels, both sides, resting-limit entry, /t3_start /t3_stop)")
    if not T3_ENGINE_ENABLED:
        print("[T3] disabled by env T3_ENGINE_ENABLED=0 - loop idle")
        while True:
            time.sleep(3600)
    # 2026-08-24: the old code scanned the raw BACKTESTED_COINS list whenever WHITELIST_ONLY
    # was on, which BYPASSED get_liquid_symbols entirely - so T3 had no liquidity floor at all
    # (that is why it scanned 249 coins) and it kept requesting de-listed symbols such as
    # VANRY-USDT, spamming [CANDLES ERROR] every cycle. Now the universe always comes from
    # get_liquid_symbols(), which applies the whitelist gate itself, enforces T3_MIN_QUOTE_VOL,
    # drops the top-N by volume, and can only return symbols the exchange currently lists.
    while True:
        try:
            track_t3_pending()
            track_t3_scalp_trades()
            if not t3_scalp_auto_enabled:
                time.sleep(30)
                continue
            if api_backoff_active():
                time.sleep(60)
                continue
            open_slots = T3_MAX_CONCURRENT - (len(t3s_open_trades) + len(t3s_pending))
            if open_slots <= 0:
                time.sleep(T3_SCAN_SECONDS)
                continue
            # 2026-08-28 BEAR-ONLY REGIME GATE. T3 is a continuation/breakout engine and
            # it only pays in falling markets. Measured 12mo, 20bps, flat $5:
            #   BEAR (BTC4d < -3%)  n=515  meanR +0.193  win 42.5%  +$497
            #   BULL (BTC4d > +3%)  n=437  meanR -0.108           -$236
            #   FLAT                n=1108 meanR -0.050           -$278
            # Ungated over the full year that nets out to about zero (-$17), so the gate
            # is what makes T3 pay - it is NOT optional. The cutoff was chosen on the
            # TRAIN half and held on TEST (+0.170/+0.229), so it is not fitted to one
            # period. Bull/flat is T4's shift; the two engines cover opposite regimes.
            # If BTC can't be read we SKIP rather than guess (same rule as the T1/T2 gate).
            _t3_btc = rev_btc_regime()
            if _t3_btc is None or _t3_btc >= T3_REGIME_MAX_BTC:
                _b = f"{_t3_btc * 100:+.1f}%" if _t3_btc is not None else "n/a"
                print(f"[T3 SCAN] skipped - not bear regime (btc4d={_b}, "
                      f"need < {T3_REGIME_MAX_BTC * 100:.0f}%)")
                time.sleep(T3_SCAN_SECONDS)
                continue
            universe = get_liquid_symbols(
                get_futures_symbols() or [], min_quote_vol=T3B_MIN_QUOTE_VOL,
                max_n=T3_MAX_SYMBOLS, exclude_top_n=T3_EXCLUDE_TOP_N,
            )
            scanned = fired = 0
            for sym in universe:
                if open_slots <= 0:
                    break
                if not t3_scalp_auto_enabled or api_backoff_active():
                    break
                if t3s_in_cooldown(sym) or t3s_symbol_busy(sym):
                    continue
                if is_tokenized(sym) or coin_too_young(sym):
                    continue
                scanned += 1
                try:
                    sig = t3b_check_signal(sym)
                except Exception as e:
                    print(f"[T3 SIG {sym}] {e}")
                    continue
                if not sig:
                    continue
                side, entry, sl, tp = sig
                res = place_t3_limit(sym, side, entry, sl, tp)
                if res and res not in ("DEPTH_SKIP", "MARGIN_SKIP", "N/A"):
                    fired += 1
                    open_slots -= 1
                time.sleep(0.2)
            print(f"[T3 SCAN] open={len(t3s_open_trades)} pending={len(t3s_pending)}/{T3_MAX_CONCURRENT} "
                  f"on={t3_scalp_auto_enabled} scanned={scanned} fired={fired}")
        except Exception as e:
            print(f"[T3 LOOP ERROR] {e}")
        time.sleep(T3_SCAN_SECONDS)



@app.route("/")
def health():
    return ("Niti combined - Tight 1 (Dormant Awakening) + Tight 2 (Trapped-Block Fade, both sides) "
            "+ Confluence dedicated slot + OI collector + consolidated journal"), 200




# ============================================================================
# ==================== TIGHT 1 = 24h-REVERSION (2026-08-20) ==================
# ============================================================================
# REPLACES the old Tight 1 (LONG demand-block). That engine measured -0.211R once
# the block-timing lookahead was removed, i.e. worse than random, and is retired.
#
# HOW THIS ONE WAS FOUND (method matters): a Spearman scan of 13 candle features
# against forward returns over 4.1M rows / 174 coins. Every return-based feature
# came back NEGATIVE - i.e. the only real signal in candle data is LONG-HORIZON
# MEAN REVERSION. Strongest: 24h return (-0.057) and position-in-96-bar-range
# (-0.051) vs the 48-bar forward return. The rules below were then built on that
# measured fact instead of being invented first.
#
# RULES
#   SHORT: alt UP >= REV_RET_THR over the last 24h (96 x 15m bars) AND printing at
#          the very top of its 96-bar range AND this bar's volume >= 1.3x the
#          96-bar median volume.
#   LONG : mirror - DOWN >= REV_RET_THR over 24h AND at the very bottom of the
#          96-bar range AND the same volume surge.
#   BTC REGIME GATE: if BTC is down > 12% over 4 days take NO LONGS; if BTC is up
#          > 12% over 4 days take NO SHORTS. This single gate turned the worst
#          month (June, BTC -20.6%) from -4.3R into +14.0R and halved max drawdown.
#   ENTRY: RESTING LIMIT at the signal bar's CLOSE, cancelled after 4 bars (1h).
#          NOT market. Measured: market entry = $765 / OOS +0.226; resting limit =
#          98% fill, $1041 / OOS +0.324. Placing the limit at a *better* price is
#          worse (fill 67% and OOS +0.055 at +0.5%) because if price comes back to
#          you the reversal was weak. A "watch and send post-only on touch" variant
#          fills only 72% and earns a third as much - the best trades snap away.
#   STOPS: LONG SL 1.5xATR14 / TP 4R.  SHORT SL 2.0xATR14 / TP 3R.  (asymmetric on
#          purpose - LONG fires after an >=8% dump when volatility is elevated).
#   Time-stop 24h, per-coin cooldown 24h, own shared cap REV_MAX_CONCURRENT.
#
# BACKTEST (8.3mo, 249-coin 15m, maker fee): n451 (~12.5/wk), meanR +0.462,
#   win 40%, +$1041 at flat $5, maxDD ~$76, 9/9 months positive.
#   OUT-OF-SAMPLE (May-Jul, never used for tuning): meanR +0.324.
#   Walk-forward positive at SIX different cut dates; 7 of 8 rolling 60d windows
#   positive; random-side control negative on all seeds.
#
# THE ONE REAL RISK - LIQUIDITY. The whole edge lives in THIN coins: raising the
#   liquidity floor destroys it ($2M -> +0.226 OOS, $5M -> -0.036, $10M -> -0.274).
#   Slippage sensitivity: 5/20bps -> +0.105, 10/40bps -> -0.016. Historical live
#   slippage of ~100bps (ONG, VELVET) would wipe this out completely. That is why
#   the resting-limit entry and the depth guard are NOT optional.
# ============================================================================
REV_ENGINE_ENABLED   = os.environ.get("REV_ENGINE_ENABLED", "1") == "1"
rev_auto_enabled     = AUTO_RESUME_ON_START   # /rev_start /rev_stop

REV_RET_WINDOW       = int(os.environ.get("REV_RET_WINDOW", 96))      # 96 x 15m = 24h
REV_RET_THR          = float(os.environ.get("REV_RET_THR", 0.06))     # >= 6% move over that window
REV_RANGE_WINDOW     = int(os.environ.get("REV_RANGE_WINDOW", 96))    # range the coin must be at the edge of
# 2026-09-09 RETUNE: 2.0 -> 1.1. This floor is applied GLOBALLY in rev_check_signal
# before the per-leg floor, so at 2.0 it was T1's single most restrictive filter and
# removed more than half the candidate pool. Measured through the live-code harness
# (Binance 459 coins, 51wk, 20bps), scoring BOTH LEGS AS ONE ENGINE:
#   live now      42.4 tr/wk  meanR +0.024  win 41.9%  R/wk +1.02  TRAIN +0.074 / TEST -0.025  top3 37%
#   vol 1.1 + new exits  75.9 tr/wk  meanR +0.060  win 43.3%  R/wk +4.53  TRAIN +0.101 / TEST +0.019  top3 15%
# 69 of 144 combined cells pass (both halves positive, top3 < 60%) - a plateau.
# WHY THE LEGS MUST BE SCORED TOGETHER: alone, SHORT is TRAIN -0.043 / TEST +0.121 and
# LONG is TRAIN +0.114 / TEST -0.080 - mirror images. Each leg fails a both-halves gate
# on its own; run as one engine they cover each other. Never gate a two-legged engine
# leg-by-leg (that mistake is why six earlier T1 ideas looked dead).
# Controls: side-flip -0.060 (exact mirror, so no fill artifact), coin holdout
# +0.056 / +0.063, cap sensitivity monotone (none +0.060 / 60 +0.055 / 30 +0.031 / 15 +0.011).
# TWO HONEST WEAKNESSES: it goes NEGATIVE at 50bps (+0.060 -> -0.018), so maker fills are
# load-bearing; and TEST (+0.019) is a fifth of TRAIN (+0.101). Months 7/13.
REV_VOL_MULT         = 1.1   # 2026-09-09: 2.0 -> 1.1. Was 1.3 -> 2.0 on 2026-08-27:
                             # full 420-config grid put 2.0x at meanR +0.263 vs +0.055
                             # for 1.3x, and ex-top-3-coin TEST +0.316 vs +0.057.
                             # Costs trades (39.5 -> 5.7/wk) and that is accepted.
                             # IF LIVE TRADES ARE TOO FEW, this is the first lever
                             # to move back to 1.3 (8.3/wk, +$709, still robust).     # volume >= 1.3x 96-bar median
REV_ATR_LEN          = int(os.environ.get("REV_ATR_LEN", 14))
REV_LONG_SL_ATR      = float(os.environ.get("REV_LONG_SL_ATR", 3.9))   # 2026-09-09: 3.0 -> 3.9 (SLx1.3)
REV_LONG_TP_R        = float(os.environ.get("REV_LONG_TP_R", 1.50))  # 2026-09-09: 0.50 -> 1.50
REV_SHORT_SL_ATR     = float(os.environ.get("REV_SHORT_SL_ATR", 3.0))   # 2026-09-03
REV1_SHORT_TP_R      = float(os.environ.get("REV1_SHORT_TP_R", 1.0))    # 2026-09-27: 2.5R never reached in rally
REV1_RET_THR_SHORT   = float(os.environ.get("REV1_RET_THR_SHORT", 0.15))  # 2026-09-27: short only 15%+ 24h pumps
REV_SHORT_TP_R       = float(os.environ.get("REV_SHORT_TP_R", 2.50))  # 2026-09-09: 1.00 -> 2.50
REV_SL_CAP_PCT       = float(os.environ.get("REV_SL_CAP_PCT", 0.06))  # skip if SL > 6% away
REV_BTC_WINDOW       = int(os.environ.get("REV_BTC_WINDOW", 384))     # 384 x 15m = 4 days
REV_BTC_THR          = float(os.environ.get("REV_BTC_THR", 0.12))     # regime gate at +/-12%
REV_HOLD_SECONDS     = int(os.environ.get("REV_HOLD_SECONDS", 48 * 3600))
# 2026-09-03: BACK TO 48h (shared by T1 and T2). The 2026-08-30 cut to 12h is what
# broke T1: with TP at 2.5R (= 5xATR away) a 12h window almost never reached it, so
# win rate fell to 18.7% against a 28.6% breakeven and T1 bled about $7.5/wk.
# Hold sweep at the OLD exits was monotone: 6h -0.682, 12h -0.422, 24h -0.155,
# 48h -0.010, 96h +0.038. Both retuned legs were measured at 48h.
_REV_HOLD_OLD_NOTE   = 48 * 3600   # 2026-08-27: 24h -> 48h. Same grid; the winner
                                   # at every robust setting held 48h. Shared by T1/T2.
REV_COOLDOWN_SECONDS = int(os.environ.get("REV_COOLDOWN_SECONDS", 6 * 3600))
REV_FILL_BARS        = int(os.environ.get("REV_FILL_BARS", 4))        # cancel the resting limit after 4 bars (1h)
REV_RISK_USDT        = float(os.environ.get("REV_RISK_USDT", 5.0))   # 2026-08-30: sized for a $150 account at 10x (margin-bound, not drawdown-bound)
REV_LEVERAGE         = int(os.environ.get("REV_LEVERAGE", 10))
# 2026-09-09: 30 -> 200 (effectively uncapped). The cap sweep on the retuned engine is
# monotone with no cliff - meanR none +0.060 / 60 +0.055 / 30 +0.031 / 15 +0.011 - so every
# slot taken away costs money. 200 is a safety ceiling, not a tuning choice.
REV_MAX_CONCURRENT   = int(os.environ.get("REV_MAX_CONCURRENT", 200))
REV_MAX_MARGIN_USDT  = float(os.environ.get("REV_MAX_MARGIN_USDT", 40))

# ---- 2026-08-25 SHARED MARGIN BUDGET -------------------------------------------------
# Bug: T1 (cap 20) + T2 (cap 20) + T3 each hold their own $40 cap, so total demand was
# $1,000+ on a far smaller account. Worse, it was ASYMMETRIC: qty = risk/risk_dist, and a
# LONG's SL was tighter than a SHORT's, so a long needed ~33% more margin for the same $5
# risk and MARGIN_SKIP culled longs first. That is why Faisal saw only shorts opening.
# Now every engine draws from ONE budget, expressed as a fraction of live balance.
REV_MARGIN_BUDGET_PCT = float(os.environ.get("REV_MARGIN_BUDGET_PCT", 0.60))
REV_MARGIN_MIN_FREE   = float(os.environ.get("REV_MARGIN_MIN_FREE", 5.0))


def rev_margin_in_use():
    """Margin currently committed across every engine's open + pending trades.
    2026-10-04: used to count only T1/T2/T4 (+T3 sweep). T7L/T7S/T4L/T6L/T5L and the short
    spares were invisible, so the 60% budget never saw them. Now every engine
    descriptor's open/pending books are included (each book counted once)."""
    total = 0.0
    books, seen = [], set()
    for b in (rev_open_trades, rev_pending, rev2_open_trades, rev2_pending,
              rev4_open_trades, rev4_pending):
        if id(b) not in seen:
            seen.add(id(b)); books.append(b)
    for _v in list(globals().values()):
        if isinstance(_v, dict) and "signal_fn" in _v and "open" in _v and "pending" in _v:
            for b in (_v.get("open"), _v.get("pending")):
                if isinstance(b, dict) and id(b) not in seen:
                    seen.add(id(b)); books.append(b)
    for book in books:
        for t in list(book.values()):
            try:
                total += float(t.get("margin_used", 0) or 0)
            except Exception:
                pass
    try:
        for t in list(t3s_open_trades.values()):
            total += float(t.get("margin_used", 0) or 0)
    except Exception:
        pass
    return total


def rev_margin_allows(required, balance):
    """True if `required` USDT of margin fits inside the SHARED budget."""
    if balance is None or balance <= 0:
        return True
    budget = balance * REV_MARGIN_BUDGET_PCT
    return (rev_margin_in_use() + required) <= budget and (balance - required) >= REV_MARGIN_MIN_FREE
# --------------------------------------------------------------------------------------
REV_MIN_QUOTE_VOL    = float(os.environ.get("REV_MIN_QUOTE_VOL", 2_000_000))  # DO NOT RAISE - see header
REV_EXCLUDE_TOP_N    = int(os.environ.get("REV_EXCLUDE_TOP_N", 20))
REV_MAX_SYMBOLS      = int(os.environ.get("REV_MAX_SYMBOLS", 600))
REV_SCAN_SECONDS     = int(os.environ.get("REV_SCAN_SECONDS", 300))

rev_open_trades   = {}   # order_id -> live trade
rev_pending       = {}   # symbol -> resting limit order awaiting fill
rev_last_fire     = {}   # symbol -> ts of last entry

# ---- 2026-08-20 ceiling filters (used by BOTH engines; T1 leaves them wide, T2 tightens) ----
# vol band: T1 = >=1.3x (no upper). T2 = 1.3x..3.0x (vr>4 = FOMO continuation, measured NEGATIVE).
# ATR% ceiling: T1 = none. T2 = skip coins whose ATR14/price > 3% (high-vol coins were OOS-negative).

# Tight 1 engine descriptor (the original v8 24h-reversion, unchanged params).
REV_T1 = {
    "name": "TIGHT 1", "tag": "t1",
    "ret_thr": REV_RET_THR, "vol_mult": REV_VOL_MULT, "vol_mult_max": 0.0,   # 0 = no upper band
    "atrp_max": 0.0,                                                          # 0 = no ATR% ceiling
    "long_sl_atr": REV_LONG_SL_ATR, "long_tp_r": REV_LONG_TP_R,
    "short_sl_atr": REV_SHORT_SL_ATR, "short_tp_r": REV1_SHORT_TP_R,
    "sl_cap_pct": REV_SL_CAP_PCT, "risk_usdt": REV_RISK_USDT, "leverage": REV_LEVERAGE,
    "max_concurrent": REV_MAX_CONCURRENT, "max_margin": REV_MAX_MARGIN_USDT,
    # ---- 2026-09-03 RETUNE: the legs are tuned separately ----
    # SHORT: pos>=0.99, move>=4 ATR, vol>=1.5x, ATR%>=1.0%, CALM ON, CVD ON
    #        12.6 tr/wk, meanR +0.138, win 58.0%, R/wk 1.74, maxDD 14R, 11/12 months.
    #        Holdout +0.137 / +0.140 on the two coin groups; still +0.050 at 100bps.
    # LONG : pos<=0.02, ret<=-6%, vol>=2.0x, ATR%>=0.6%, CALM OFF, CVD ON
    #        47.6 tr/wk, win 71.5%, R/wk 2.55 at cap 15, maxDD 39R, 10/12 months.
    #        Dropping CALM is what took the long leg from 3.3 to 63 tr/wk.
    "pos_extreme_short": 0.99, "pos_extreme_long": 0.02,
    "mv_atr_short": 4.0, "mv_atr_long": 0.0,
    "vol_mult_short": 1.5, "vol_mult_long": 2.0,
    "atrp_min_short": 0.010, "atrp_min_long": 0.006,
    "ret_thr_short": REV1_RET_THR_SHORT, "ret_thr_long": REV_RET_THR,
    "range_regime_short": "CALM", "range_regime_long": None,
    "cvd_filter_short": True, "cvd_filter_long": True,
    "cvd_filter": True, "range_regime": "CALM",
    # 2026-09-07 signal-invalidation exit, on top of the existing ATR stop/TP.
    # pos96 < 0.50 measured: win 60.3% -> 66.6%, bull $/wk -23.9 -> -9.7,
    # bear worst week -52,632 -> -27,257 (107 tr/wk unchanged).
    # 2026-09-09: 0.50 -> 0.0 (OFF). This is the same signal-invalidation exit that was
    # isolated on T4 and measured to take it from +40.4 bps to +0.8 - it closes the trades
    # that later pay. T1 is the same reversion family. Trade count is unaffected.
    "exit_pos": float(os.environ.get("REV1_EXIT_POS", 0.0)),
    "exit_pos_window": int(os.environ.get("REV1_EXIT_POS_WINDOW", 96)),   # 24h of 15m bars
    "open": rev_open_trades, "pending": rev_pending, "last_fire": rev_last_fire,
}

# ---- Tight 2 = SCALPER 24h-reversion (2026-08-25 rebuild). SAME engine as T1, but a
#      1:1 RR that exits fast. ret>=8%, NO vol ceiling, NO ATR% ceiling, SL 2.0xATR,
#      TP 1.0R, cap 20, cd 6h. Strict-sim backtest: 8mo 1.9 trades/day, win 60%, +$282;
#      Aug OOS 1.7/day, win 58%, +$22.
#      WHY THE CEILING FILTERS WENT: vol_max 3.0x cost money (+$304 -> +$187) and the
#      ATR% filter changed nothing at all (identical results at 0.00 and 0.03).
#      WHY 1:1 HERE AND 1:2.5 ON T1: T2 is the BULL-PROOF leg. Monthly PnL vs BTC shows
#      T2 positive in 9 of 10 months with win rate never leaving 54-67% regardless of
#      direction (Aug 2026, BTC +25.4%: T1 -$2, T2 +$27). T1's edge is its SHORT leg and
#      that is bear-dependent; a near TP exits before the trend can invert.
#      NOTE: with T1 at ret 6%, T2's signals are ~99% a subset of T1's. Accepted -
#      splitting them (ret band / liquidity / side) was measured and all three are worse. ----
REV2_ENGINE_ENABLED   = os.environ.get("REV2_ENGINE_ENABLED", "1") == "1"
rev2_auto_enabled     = AUTO_RESUME_ON_START   # /t2_start /t2_stop
# 2026-08-28: ret 0.08 -> 0.07 and vol 1.3 -> 1.1, from a fresh independent grid.
# Same-sim before/after (12mo, 20bps, flat $5): tr/wk 5.6 -> 7.8, win 47.3% -> 47.4%,
# PnL $193 -> $273. Everything up or flat, no trade-off. TRAIN +0.180 / TEST +0.062,
# flip control -0.210, survives 50bps, top-3 33%.
REV2_RET_THR          = float(os.environ.get("REV2_RET_THR", 0.07))
REV2_RET_THR_SHORT    = float(os.environ.get("REV2_RET_THR_SHORT", 0.15))   # 2026-09-23: 7-15% pumps lose in rally
REV2_VOL_MULT         = float(os.environ.get("REV2_VOL_MULT", 1.1))
REV2_VOL_MULT_MAX     = float(os.environ.get("REV2_VOL_MULT_MAX", 0.0))
REV2_ATRP_MAX         = float(os.environ.get("REV2_ATRP_MAX", 0.0))
# 2026-09-09: 30 -> 200 (effectively uncapped), same reason as T1 - the cap was costing
# R/wk with no drawdown benefit.
REV2_MAX_CONCURRENT   = int(os.environ.get("REV2_MAX_CONCURRENT", 200))
REV2_RISK_USDT        = float(os.environ.get("REV2_RISK_USDT", 5.0))
REV2_MAX_MARGIN_USDT  = float(os.environ.get("REV2_MAX_MARGIN_USDT", 40))
REV2_SCAN_SECONDS     = int(os.environ.get("REV2_SCAN_SECONDS", 300))

rev2_open_trades = {}
rev2_pending     = {}
rev2_last_fire   = {}

REV2_LONG_SL_ATR      = float(os.environ.get("REV2_LONG_SL_ATR", 4.5))   # 2026-09-09: 3.5 -> 4.5 (SLx1.3)
REV2_SHORT_SL_ATR     = float(os.environ.get("REV2_SHORT_SL_ATR", 3.0))   # 2026-09-03
REV2_LONG_TP_R        = float(os.environ.get("REV2_LONG_TP_R", 1.0))    # 2026-09-03 retune
REV2_SHORT_TP_R       = float(os.environ.get("REV2_SHORT_TP_R", 1.50))  # 2026-09-09: 0.75 -> 1.50
# The 2026-08-27 note (1.0 -> 1.5 for concentration) is superseded: with the new
# ATR-unit entry gates the concentration problem is gone anyway (top-3 = 14% short,
# 9% long), and the shorter TPs are what lift win rate to 62-64%.
REV2_COOLDOWN_SECONDS = int(os.environ.get("REV2_COOLDOWN_SECONDS", 6 * 3600))

REV_T2 = {
    "name": "TIGHT 2", "tag": "t2",
    "ret_thr": REV2_RET_THR, "vol_mult": REV2_VOL_MULT, "vol_mult_max": REV2_VOL_MULT_MAX,
    "atrp_max": REV2_ATRP_MAX,
    "long_sl_atr": REV2_LONG_SL_ATR, "long_tp_r": REV2_LONG_TP_R,
    "short_sl_atr": REV2_SHORT_SL_ATR, "short_tp_r": REV2_SHORT_TP_R,
    "sl_cap_pct": REV_SL_CAP_PCT, "risk_usdt": REV2_RISK_USDT, "leverage": REV_LEVERAGE,
    "max_concurrent": REV2_MAX_CONCURRENT, "max_margin": REV2_MAX_MARGIN_USDT,
    "cooldown_s": REV2_COOLDOWN_SECONDS,
    # ---- 2026-09-03 RETUNE, both legs gridded with the cap applied ----
    # SHORT: pos>=0.999, move>=4 ATR, vol>=1.1x, ATR%>=0.6%, CALM ON, CVD OFF
    #        30.9 tr/wk, meanR +0.092, win 64.1%, R/wk 2.84, ret/DD 7.39, 10/12 months.
    # LONG : pos<=0.02, move>=8 ATR, vol>=1.1x, ATR%>=0.6%, CALM OFF, CVD OFF
    #        10.0 tr/wk, meanR +0.227, win 62.6%, R/wk 2.28, ret/DD 10.02, 10/12 months.
    #        Still +0.124 at 100bps - the most slippage-tolerant leg measured.
    # ---- 2026-09-09: pos_extreme_long 0.02 -> 0.05, measured through the live-code
    # harness (Binance 459 coins, 51wk, 20bps). This gate was never touched before and it
    # is the biggest lever on the leg; the exits below move with it.
    #   live now (pos 0.02, SL 3.5xATR, TP 1.0R, cap 30)
    #        55.0 tr/wk  meanR +0.036  win 54.9%  R/wk +1.96  TRAIN +0.087 / TEST -0.016  7/13 mo  top3 20%
    #   NEW  (pos 0.05, SL 4.5xATR, TP 1.0R, uncapped)
    #        91.3 tr/wk  meanR +0.071  win 55.8%  R/wk +6.46  TRAIN +0.118 / TEST +0.024  9/13 mo  top3  9%
    # 3.3x R/wk, 1.7x trades, win rate unchanged, and TEST flips from negative to positive.
    # 40 of 48 exit cells pass at pos 0.05 - a plateau, not one lucky cell.
    # COUNTER-INTUITIVE AND WORTH KEEPING: a WIDER stop RAISES the win rate here
    # (SLx1.3 -> 55.8%, SLx0.85 -> 39.7%) while a further TP lowers it. TP 2.0R scores
    # R/wk +7.45 but only 39.7% win, so it was rejected.
    # Entry gates tested and NOT adopted: pos 0.005 (nothing passes), mv_atr_long OFF
    # (118 tr/wk but meanR collapses to +0.020), ATR% floor 1.0/1.5%, global vol 1.05/2.0,
    # CVD on, CALM on - all score below this cell.
    "pos_extreme_short": 0.999, "pos_extreme_long": 0.05,
    "mv_atr_short": 4.0, "mv_atr_long": 8.0,
    "vol_mult_short": 1.1, "vol_mult_long": 1.1,
    "atrp_min_short": 0.006, "atrp_min_long": 0.006,
    "ret_thr_short": REV2_RET_THR_SHORT, "ret_thr_long": 0.0,
    "range_regime_short": "CALM", "range_regime_long": None,
    "cvd_filter_short": False, "cvd_filter_long": False,
    "cvd_filter": False, "range_regime": None,
    # 2026-09-29: T2 LONG merged into T7 LONG (Tier A crash-bounce). Same signal family,
    # so running both would open the same coin twice. Env REV2_LONG_ON=1 restores it.
    "side_only": None if os.environ.get("REV2_LONG_ON", "0") == "1" else "SELL",
    # 2026-10-02: T2 SHORT runs the Funding Squeeze Short (fs_check_signal, defined below).
    "open": rev2_open_trades, "pending": rev2_pending, "last_fire": rev2_last_fire,
}


# ---- TIGHT 4 = NO-STOP, FIXED-TIME RANGE-EXTREME REVERSION SHORT (rebuilt 2026-09-01)
#
# This slot used to hold the 4h range-extreme reversion short with SL 2.0xATR / TP 2.0R.
# That version is RETIRED, not disabled: 100% of its (coin, day) signals are also taken
# by the rule below, so it added zero unique trades, and its own evidence had gone thin
# (Binance TRAIN +0.226 / TEST +0.009; BingX 4/9 months positive).
#
# WHY THE EXIT CHANGED - the measurement that produced this engine:
#   Everything here was always scored in meanR. That hides the real arithmetic, because
#   in R units the edge AND the cost both scale with the stop distance. Re-measuring
#   every family in BPS OF PRICE instead (459 coins, 12mo, with an ALL-SHORT drift
#   control subtracted) showed:
#       - the dead families carry  0 to 10 bps of edge per trade
#       - round-trip cost is       20 to 40 bps
#     i.e. they are 3-5x short, which no parameter tuning can close.
#       - simply shorting any bar earns +9 to +11 bps of free alt drift, so several
#         historical "edges" were only that.
#   The surviving range-extreme reversion signal carries 30-70 bps. But the MFE/MAE
#   surface showed why it still underperformed: over 24h the median FAVOURABLE move is
#   ~400 bps and the median ADVERSE move is ~-320 bps, while a 2xATR stop sits at only
#   ~200 bps. The stop is INSIDE the noise, so most trades were stopped out by noise
#   rather than by being wrong - which mechanically caps the win rate near 35-40%.
#
# THE FIX: stop controlling risk with a tight stop; control it with position SIZE and
# DIVERSIFICATION. Same signal pool, same BingX data, only the exit changed (36 weeks):
#       SL 1.5xATR / TP 1.5R  ->  meanR +0.112, win 47.4%, 6/9 months
#       SL 2.0xATR / TP 2.0R  ->  meanR +0.057, win 37.4%, 4/9 months
#       NO STOP, 24h exit     ->  meanR +0.484, win 62.7%, 7/9 months
#
# SPEC: tuned on the Binance TRAIN half over a 528-cell JOINT grid (window x ATR floor x
# qv floor x hold x disaster-stop - never one lever at a time), then confirmed ONCE on
# untouched BingX data.
#   Binance 12mo : 224 tr/wk, +42.6 bps/trade, TRAIN +48.8 / TEST +36.2, 10/12 months,
#                  top-3 coins 9.6% of PnL, return/drawdown 4.15
#   BingX  36wk  : 152 tr/wk, +48.1 bps/trade, TRAIN +55.7 / TEST +39.2, 8/9 months,
#                  top-3 12%, side-flip control -82.8 bps (fails cleanly)
#   ⚠️ The grid median was -22.7 bps and only 8 of 528 cells passed the gate. The space
#   is mostly negative and this cell is NARROW - two-exchange agreement is what makes it
#   credible, not a robust plateau. Moving the ATR or qv floor much will break it.
#
# THE DISASTER STOP IS DELIBERATE AND COSTS MONEY. Without it BingX scores +48.1 bps and
# 8/9 months; with it +40.2 bps and 6/9. Roughly 17% of PnL is paid for a hard cap on the
# tail, because the worst single trade without it was -160% of position notional. It is
# bought on the strength of the -30% account rule. There is NO other risk control here.
#
# THE TP IS INTENTIONALLY UNREACHABLE. The order machinery requires a TP, so it sits at
# 3x the disaster-stop distance (45% in our favour). The best single trade in 12 months
# was +36%, so it never fills; the real exit is the 24h timer. ----
# ---- Tight 4 = 4h RANGE-EXTREME REVERSION SHORT (2026-08-28). Same code path as
#      T1/T2, but the range/return window is 4h (16 bars) instead of 24h (96), which is
#      the whole point: `pos >= 0.999` on a 24h window is what starves T1 of trades
#      (it cuts ~1.3M candidate bars down to ~3.6k). Shrinking the window to 4h gives
#      ~20 trades/wk instead of ~6.
#      WHY SHORT-ONLY: the long leg was negative in every regime; skipping beats sizing.
#      WHY THE BEAR GATE: this engine earns in bull/flat (BULL +$421, FLAT +$121) and
#      is ~flat in bear (+$41). T3's clean-break engine covers bear instead - the two
#      are near-perfect regime complements and that pairing is the reason both are on.
#      Measured 12mo Aug2025-Jul2026, 20bps, flat $5, strict sim, gated:
#      834 trades, meanR +0.130, +$542. Ungated short-only was 20/wk +0.110 +$584,
#      TRAIN +0.140 / TEST +0.073, top-3 only 25%, survives 50bps.
#      DO NOT retune: TP 0.5-2.0R and SL 1.5-3.0xATR x hold 24/48/72h were all swept;
#      TP 2.0R + SL 2.0xATR + 48h is the grid optimum and the only cell that holds at
#      50bps. Loosening ret below 2.5% raises trade count but breaks TEST/slippage. ----
REV4_ENGINE_ENABLED   = os.environ.get("REV4_ENGINE_ENABLED", "1") == "1"
rev4_auto_enabled     = AUTO_RESUME_ON_START   # /t4_start /t4_stop

# ---- signal ----
REV4_POS_WINDOW       = int(os.environ.get("REV4_POS_WINDOW", 48))       # 48 x 15m = 12h
REV4_EXTREME          = float(os.environ.get("REV4_EXTREME", 0.001))     # pos >= 0.999
REV4_ATRP_MIN         = float(os.environ.get("REV4_ATRP_MIN", 0.006))    # ATR% >= 0.6%
# 2026-09-09: $20k -> $5k. The only free lever found on T4 - it adds trades AND PnL.
# Bear, 12h window: 160 -> 203 tr/wk and total +114,199 -> +136,171 bps.
REV4_MIN_BAR_QV       = float(os.environ.get("REV4_MIN_BAR_QV", 5_000))  # signal-BAR quote vol
REV4_MIN_QUOTE_VOL    = float(os.environ.get("REV4_MIN_QUOTE_VOL", 100_000))  # 24h universe screen only

# ---- the exit, which is the whole point of this engine ----
REV4_HOLD_SECONDS     = int(os.environ.get("REV4_HOLD_SECONDS", 24 * 3600))   # THE exit
REV4_DSTOP_PCT        = float(os.environ.get("REV4_DSTOP_PCT", 0.05))         # 5% disaster stop
# 2026-09-07: 15% -> 5%. With the signal exit doing the real work, a tight disaster
# stop is now clearly better, not worse: bull bps -14.9 -> -11.5 and worst week
# -178,264 -> -117,392, while bear stays positive. At 15% a single stop-out cost
# ~$11 on a $75 notional, which is what Faisal kept seeing in the journal.
# 2026-09-09: 0.70 -> 0.0 (OFF). Isolated on both datasets with the entry identical:
#   15% stop, no signal-exit ......... bear +40.4 bps | bull -25.6
#   signal-exit alone added .......... bear  +0.8     | bull -16.1
#   as shipped 09-07 (5%+TP+sigexit) . bear  +0.3     | bull -13.8
# The signal exit removed essentially ALL of the bear edge - the build has been trading
# a zero-edge engine there. Turning it off is worth +0.3 -> +31.6 bps in bear.
REV4_EXIT_POS         = float(os.environ.get("REV4_EXIT_POS", 0.0))
REV4_EXIT_POS_WINDOW  = int(os.environ.get("REV4_EXIT_POS_WINDOW", 192))      # 48h of 15m bars
# 2026-09-09: 3.0 -> 1.6, i.e. TP moves from 15% to 8% of price at the 5% stop.
# The TP ladder is monotone the usual way in bear but INVERTS in bull, and 8% is the
# crossing point: combined total across both datasets goes -55,566 -> +35,286 bps.
#   TP 2%/3%/5%/8%/10%/15%/none  bear +4.8/+17.5/+25.7/+29.1/+30.0/+31.6/+31.3
#                                bull -14.4/-10.1/-6.2/-6.1/-7.9/-12.6/-15.8
# NOTE: the disaster stop STAYS at 5%. Raising it to 15% was recommended on 2026-09-08
# on mean bps alone and is REVERSED - scored on tail metrics, worst trade is -520 bps at
# 5% versus -1,520 at 15% (-$3.75 vs -$11.25 on $75 notional), and 5% is also the best
# cell in bull. Hold stays 24h; 12h/8h roughly halve the bear edge without helping the
# worst week.
REV4_TP_MULT          = float(os.environ.get("REV4_TP_MULT", 1.6))

# ---- sizing: NOTIONAL-based, see the note above ----
# 2026-09-01 SLOTS RAISED 30 -> 60 at Faisal's instruction, because this engine fires
# far more often than the old T4 did. Measured concurrency (BingX 36wk, 24h hold):
# median 9, p90 31, p95 ~45, max 130 - so 60 captures ~98% of signals where 30 captured
# ~87%. Capping costs twice over here (it drops meanR as well as trade count, because
# the trades lost when slots are full are the clustered storm-day ones, not random).
# ⚠️ NOTIONAL WAS CUT $150 -> $75 TO PAY FOR IT. Total exposure is cap x notional, so
# 60 x $75 = $4,500 is the same book as 30 x $150. Raising the slot count WITHOUT
# cutting notional would have doubled the account's exposure, which is not what
# "more slots" was asked for. If the account can carry more, raise REV4_NOTIONAL_USDT
# deliberately - do not let it drift up as a side effect of the slot change.
REV4_ASIA_FILTER      = os.environ.get("REV4_ASIA_FILTER", "0") == "1"   # 2026-09-03: superseded by the SMC filter below
REV4_SMC_FILTER       = os.environ.get("REV4_SMC_FILTER", "1") == "1"
REV4_SMC_LOOKBACK     = int(os.environ.get("REV4_SMC_LOOKBACK", 8))     # bars after the sweep to look for the break
REV4_ASIA_HOUR        = int(os.environ.get("REV4_ASIA_HOUR", 5))      # 05:00-05:59 UTC = 11am-12pm BD
REV4_ASIA_BUFFER      = float(os.environ.get("REV4_ASIA_BUFFER", 0.002))
REV4_LEVERAGE         = int(os.environ.get("REV4_LEVERAGE", 5))   # see the note on REV_T4["leverage"]
REV4_NOTIONAL_USDT    = float(os.environ.get("REV4_NOTIONAL_USDT", 75.0))
REV4_RISK_USDT        = REV4_NOTIONAL_USDT * REV4_DSTOP_PCT   # derived, do NOT set directly
REV4_MAX_CONCURRENT   = int(os.environ.get("REV4_MAX_CONCURRENT", 60))
REV4_MAX_MARGIN_USDT  = float(os.environ.get("REV4_MAX_MARGIN_USDT", 500))
REV4_SCAN_SECONDS     = int(os.environ.get("REV4_SCAN_SECONDS", 300))
# 2026-09-13: stand T4 down while the rally gate is open (see rev4_check_signal).
REV4_RALLY_STANDDOWN  = os.environ.get("REV4_RALLY_STANDDOWN", "1") == "1"
REV4_COOLDOWN_SECONDS = int(os.environ.get("REV4_COOLDOWN_SECONDS", 3600))    # dedup 1/coin/hour
REV4_MAX_SYMBOLS      = int(os.environ.get("REV4_MAX_SYMBOLS", 600))

rev4_open_trades = {}
rev4_pending     = {}
rev4_last_fire   = {}


def _rev4_asia_short_confirmed(candles):
    """True if today's 05:00-05:59 UTC range has already broken DOWNWARD.

    Range = high/low of the four 15m bars in the REV4_ASIA_HOUR UTC hour of the CURRENT
    UTC day. Confirmation = any later CLOSED bar closing below low*(1-buffer). Only bars
    strictly after that hour are considered, so there is no lookahead. Returns False
    before the hour completes, which correctly blocks trades early in the UTC day.
    """
    if not candles:
        return False
    try:
        now_ms = _bar_ms(candles[-1])
        if not now_ms:
            return False
        day0 = (now_ms // 86400000) * 86400000
        lo_ms = day0 + REV4_ASIA_HOUR * 3600000
        hi_ms = lo_ms + 3600000
        rng_lo = None
        broke = False
        for cd in candles:
            t = _bar_ms(cd)
            if not t or t < lo_ms:
                continue
            if t < hi_ms:
                lv = l(cd)
                rng_lo = lv if rng_lo is None else min(rng_lo, lv)
            else:
                if rng_lo is None:
                    return False          # the range hour is missing from the data
                if cl(cd) < rng_lo * (1.0 - REV4_ASIA_BUFFER):
                    broke = True
                    break
        return broke
    except Exception:
        return False


def _rev4_smc_sweep_fired(candles):
    """True if a liquidity sweep of the highs has already happened recently.

    Sweep  = a bar whose HIGH takes out the pool level (max of the prior 96-bar high
             and the prior 16-bar swing high) but whose BODY closes back inside it.
    Break  = within REV4_SMC_LOOKBACK bars after that sweep, a close below the low of
             the previous 3 bars.
    Both conditions use only CLOSED bars at or before the current one, so there is no
    lookahead. Returns False on any data problem, which lets the trade through -
    the filter is an exclusion, so failing open keeps behaviour closest to unfiltered.
    """
    try:
        n = len(candles)
        if n < 120:
            return False
        highs = [h(c) for c in candles]
        lows  = [l(c) for c in candles]
        closes= [cl(c) for c in candles]
        opens = [float(c["open"]) for c in candles]
        look = REV4_SMC_LOOKBACK
        # only the recent window can still be "in effect"
        start = max(97, n - 1 - look)
        for i in range(start, n):
            pool = max(max(highs[i - 96:i]), max(highs[i - 16:i]))
            if not (highs[i] > pool and closes[i] < pool and max(closes[i], opens[i]) < pool):
                continue
            for t in range(i + 1, min(i + 1 + look, n)):
                if closes[t] < min(lows[t - 3:t]):
                    return True
        return False
    except Exception:
        return False


def rev4_check_signal(symbol, btc_ret, eng):
    """T4 no-stop range-extreme reversion SHORT. Returns (side, entry, sl, tp) or None.

    Deliberately does NOT use an ATR-based stop: sl is a flat percentage from entry
    (the disaster cap) and tp is placed far enough away that it never fills. The real
    exit is the hold_seconds timer handled by _rev_engine_loop.

    Volume test mirrors T6: the backtest's floor was the SIGNAL BAR's own quote volume,
    not the 24h ticker figure get_liquid_symbols screens on. Those are different
    quantities. BingX klines carry BASE volume, so quote volume is rebuilt as
    volume * close, exactly as the backtest built it from the BingX CSV. Do NOT
    "simplify" this by moving the floor into the engine's min_quote_vol.
    """
    # ---- 2026-09-13: T4 STANDS DOWN WHILE THE RALLY GATE IS OPEN ----
    # Measured on both datasets: in the rally regime (revl_gate_open() True) T4's
    # range-extreme short is a LOSER - 65.3 tr/wk, win 45.0%, -12.4 bps, about
    # -$6.1/wk at $75 notional. That is exactly the run of 15+ consecutive stop-outs
    # he sent (REZ, ILV, SAGA, GOAT, ARPA): T4 shorts the first leg of an individual
    # coin pump and the coin runs another 10-25%.
    # In the bear regime T4 is unchanged and is where its money comes from
    # (147 tr/wk, +28.9 bps, ~+$31.9/wk).
    # T7 takes over in the rally regime instead - and critically, T7's SHORT leg IS
    # the same laggard signal that would otherwise have been "T4 rally mode", so
    # halting T4 here is what stops the same coin being shorted twice.
    # Fails OPEN on purpose: if the gate is unreadable revl_gate_open() already
    # returns False, so T4 keeps trading rather than going silent.
    if REV4_RALLY_STANDDOWN:
        # 2026-09-15: was "stand down only when the gate reads OPEN", so an unreadable
        # gate let T4 short all day through a rally - the live symptom behind this fix.
        # T4 now needs a CONFIRMED non-rally before it takes anything.
        try:
            if not revl_gate_shut():
                return None
        except Exception as ex:
            print(f"[T4 STANDDOWN] gate unreadable, standing down: {ex}")
            return None
    win  = eng.get("pos_window", REV4_POS_WINDOW)
    # 120 bars = 30h, enough to always contain today's 05:00 UTC hour plus the rest of
    # the day, which the Asian-session filter needs.
    need = max(win + REV_ATR_LEN + 5, 120)
    candles = get_candles(symbol, limit=need + REV_CANDLE_BUFFER, interval="15m")
    # closed bars only - a forming bar would turn "did the bar CLOSE at the 12h high"
    # into "is price at this instant's running high", which fires far too often.
    if candles:
        _t = _bar_ms(candles[-1])
        if _t and (_t % 900000) != 0:
            candles = candles[:-1]
    if not candles or len(candles) < need:
        _rev_log_thin(symbol, eng, len(candles) if candles else 0, need)
        return None

    closes = [cl(c) for c in candles]
    highs  = [h(c)  for c in candles]
    lows   = [l(c)  for c in candles]

    px = closes[-1]
    if px <= 0 or px < 0.001:
        return None

    # ---- signal-bar quote volume floor ($20k) ----
    # This lever halved coin concentration (top-3 19% -> 9.6%) and is also the one that
    # protects against the thin-book slippage that has burned us live.
    bar_qv = v(candles[-1]) * px
    if bar_qv < eng.get("min_bar_qv", REV4_MIN_BAR_QV):
        return None

    # ---- ASIAN-SESSION CONFIRMATION (added 2026-09-02) ----
    # Measured on BOTH exchanges: T4 trades where the 05:00-06:00 UTC range has ALREADY
    # broken DOWNWARD earn +119.9 bps (Binance) / +166.4 (BingX); the ones where it has
    # not are worth +3.4 / +0.1 bps with a NEGATIVE test half. Same edge, half the trades,
    # and the worst week improves from -$1,538 to -$656. The breakout strategy is dead on
    # its own (0/9 months) - it only works as a confirmation filter, never as a signal.
    if eng.get("asia_filter", REV4_ASIA_FILTER):
        if not _rev4_asia_short_confirmed(candles):
            return None

    # ---- INVERSE SMC LIQUIDITY-SWEEP FILTER (2026-09-03) ----
    # Measured on BOTH exchanges: when an SMC high-sweep has already fired on this
    # coin today, T4 LOSES money (Binance -39.6 bps / BingX -36.7, 2-3/9 months,
    # TEST negative on both). Excluding those trades takes T4 from $161/wk to
    # $372/wk with the worst week improving from -$1,538 to -$624.
    # Mechanism: a sweep means the highs have already been taken and the stops above
    # are gone, so there is less fuel left for a short. T4 wants a coin sitting at
    # its high that has NOT yet been swept.
    # NOTE THE SIGN: the sweep pattern is a dead strategy on its own (0-1/9 months);
    # it only works INVERTED, as an exclusion. Do not "fix" this into a confirmation.
    if eng.get("smc_filter", REV4_SMC_FILTER):
        if _rev4_smc_sweep_fired(candles):
            return None

    # ---- ATR% floor (0.6%): keeps cost-in-bps small relative to the move ----
    atr = atr_series(highs, lows, closes, REV_ATR_LEN)
    if not atr or atr[-1] is None or atr[-1] <= 0:
        return None
    atr_now = atr[-1]
    if (atr_now / px) < eng.get("atrp_min", REV4_ATRP_MIN):
        return None

    # ---- 12h range extreme, on HIGHS/LOWS (never the close-range; see the 2026-08-25
    #      note in rev_check_signal - a close-range fires ~6x too often) ----
    win_hi = max(highs[-win:])
    win_lo = min(lows[-win:])
    if win_hi <= win_lo:
        return None
    pos = (px - win_lo) / (win_hi - win_lo)

    ext = eng.get("extreme", REV4_EXTREME)
    if pos < (1.0 - ext):
        return None
    side = "SELL"          # SHORT only - the long leg was not part of the validated spec

    so = eng.get("side_only")
    if so and side != so:
        return None

    # ---- flat disaster stop + unreachable TP ----
    dstop = eng.get("dstop_pct", REV4_DSTOP_PCT)
    sl = px * (1.0 + dstop)
    tp = px * (1.0 - dstop * eng.get("tp_mult", REV4_TP_MULT))
    if tp <= 0:
        return None

    print(f"[T4] {symbol} SELL pos{win}={pos:.4f} atr%={100*atr_now/px:.2f} "
          f"barqv=${bar_qv:,.0f} entry={px} dstop={dstop*100:.0f}% "
          f"sl={round(sl,8)} tp={round(tp,8)} hold={eng.get('hold_seconds', REV4_HOLD_SECONDS)//3600}h")
    return (side, px, sl, tp)


REV_T4 = {
    "name": "TIGHT 4", "tag": "t4",
    "signal_fn": rev4_check_signal,
    "ret_thr": 0.0, "vol_mult": 0.0, "vol_mult_max": 0.0, "atrp_max": 0.0,
    "side_only": "SELL",
    "pos_window": REV4_POS_WINDOW,
    "range_window": REV4_POS_WINDOW,   # only used for the startup log line
    "extreme": REV4_EXTREME,
    "atrp_min": REV4_ATRP_MIN,
    "min_bar_qv": REV4_MIN_BAR_QV,
    "asia_filter": REV4_ASIA_FILTER,
    "smc_filter": REV4_SMC_FILTER,
    "dstop_pct": REV4_DSTOP_PCT,
    "exit_pos": REV4_EXIT_POS,
    "exit_pos_window": REV4_EXIT_POS_WINDOW,
    "tp_mult": REV4_TP_MULT,
    # The old stop-based T4 ran a BTC regime gate, a CVD filter and a CALM range filter.
    # None of them are in the validated no-stop spec, and the 2026-09-01 BingX retune
    # found a BTC-4d gate helps at NO threshold (+3/5/8/10% all tested). All off.
    "regime_min_btc": None,
    "range_regime": None,
    "cvd_filter": False,
    "flow_gate": False,
    "min_quote_vol": REV4_MIN_QUOTE_VOL,
    # long_* are never used (SELL only) but are kept so any generic helper that reads
    # them cannot KeyError.
    "long_sl_atr": 0.0, "long_tp_r": 0.0,
    "short_sl_atr": 0.0, "short_tp_r": 0.0,
    # A 15% stop must clear the shared 6% cap, so this engine carries its OWN.
    # T1/T2/T3/T5/T6 keep REV_SL_CAP_PCT and are untouched.
    "sl_cap_pct": max(REV4_DSTOP_PCT * 1.5, REV_SL_CAP_PCT),
    # 2026-09-01: T4 MUST run lower leverage than the other engines. Its stop is a
    # flat 15%, and at 10x BingX liquidates a short near +9.4% - the stop would
    # never be reached. Do not raise this without moving REV4_DSTOP_PCT down too:
    # the rule is  DSTOP < liquidation distance ~= (1/leverage) - maintenance.
    "risk_usdt": REV4_RISK_USDT, "leverage": REV4_LEVERAGE,
    "max_concurrent": REV4_MAX_CONCURRENT, "max_margin": REV4_MAX_MARGIN_USDT,
    "cooldown_s": REV4_COOLDOWN_SECONDS,
    "hold_seconds": REV4_HOLD_SECONDS,
    "max_symbols": REV4_MAX_SYMBOLS,
    "open": rev4_open_trades, "pending": rev4_pending, "last_fire": rev4_last_fire,
}


# ============================================================================
# ==================== TIGHT 5 = CRASH-CONTINUATION SHORT ====================
# 2026-08-30. Derived from a retail "Heikin-Ashi + Supertrend + EMA200" doc that
# measured -0.41 meanR exactly as written. Keeping only the SHORT leg, gating it
# on a large prior fall, fixing the Supertrend parameters and sweeping the exits
# took it to +0.245. It is the only one of thirteen retail docs that produced a
# usable engine.
#
# SIGNAL (SHORT only, all coins, qv24 >= $2M, one per coin per day):
#   Gate:      24h return <= -20%   (the crash that makes the setup rare)
#   Trigger A: Heikin-Ashi Supertrend(period 7, factor 2.0) flips DOWN and
#              close < EMA200
#   Trigger B: EMA/CCI/MACD bearish zero-cross - close < EMA250, MACD hist < 0,
#              CCI(14) crosses from >=0 to <0, and CCI was above +100 in the
#              last 12 bars
#   Fire on EITHER (A OR B). They almost never coincide on the same bar (n=20 in
#   12 months) even though they share ~70% of the same coin-days: same crash,
#   different moment. AND is not viable; OR is.
# EXIT: SL 3.0 x ATR14, TP 1.5R, hold 4 days. TP distance is 4.5 ATR, so this is
#   NOT a small-TP artifact. The 36-cell SL x TP x hold grid was ALL positive on
#   the untouched test half - do not retune.
#
# MEASURED (12mo Aug2025-Jul2026, 459 coins, 20bps, flat $5, strict sim):
#   A only  780 trades, 15.7/wk, meanR +0.244, TRAIN +0.313 / TEST +0.147
#   B only  305 trades,  6.1/wk, meanR +0.423, TRAIN +0.534 / TEST +0.186
#   A OR B  872 trades, 17.5/wk, meanR +0.255, TRAIN +0.320 / TEST +0.168
#   Bootstrap P(edge>0) = 100%. Slippage: 0bps +0.281, 50bps +0.192, 100bps
#   +0.103 - by far the most slippage-tolerant engine here, because the stop is
#   wide (median 6.4% of price) so cost in R is small.
#
# THE CAVEAT, AND IT MUST BE REPEATED WHENEVER THIS ENGINE IS QUOTED:
#   October 2025 alone is 88% of the PnL (277 of 872 trades, meanR +0.609) - it
#   was the big crash month. EXCLUDING it, meanR falls +0.245 -> +0.046 and the
#   train half turns NEGATIVE. This is a CRASH/TAIL engine, not an all-weather
#   one. Quiet months are ~zero. Its value in the portfolio is that it pays
#   exactly when T1/T2/T4 (bull/flat reversion bets) lose: adding it moved
#   positive months 7/12 -> 9/12 and closed the train/test gap. Judge it on
#   drawdown smoothing, never on standalone PnL.
#
# Range regime WIDE (continuation engine). NO CVD filter - crash entries never
# print a new high so the divergence flag can never fire.
# ============================================================================

REV5_ENGINE_ENABLED   = os.environ.get("REV5_ENGINE_ENABLED", "1") == "1"
rev5_auto_enabled     = AUTO_RESUME_ON_START   # /t5_start /t5_stop
rev3_auto_enabled     = AUTO_RESUME_ON_START   # /t3_start /t3_stop (2026-09-09 slot refill)
REV5_CRASH_RET        = float(os.environ.get("REV5_CRASH_RET", -0.20))   # legacy absolute gate, no longer the trigger
# ---- 2026-09-03 RETUNE ----
# The old rule was an absolute 24h drop of 20%. That conflates a coin breaking down
# with the whole market falling, and the market half carries no edge: by BTC 14d
# regime the old spec scored BEAR -0.020, BULL +0.067, FLAT +0.155.
# The new rule is the EXCESS drop: how much further the coin fell than BTC did over
# the same 24h. BTC calm + one coin down hard = that coin's own problem (bad news,
# a holder leaving), and that selling continues. Same drop while BTC is falling is
# just beta, and it bounces.
REV5_EXCESS_DROP      = float(os.environ.get("REV5_EXCESS_DROP", -0.08))
REV5_ATRP_MIN         = float(os.environ.get("REV5_ATRP_MIN", 0.010))
REV5_ST_ONLY          = os.environ.get("REV5_ST_ONLY", "1") == "1"   # drop the CCI trigger
REV5_RET_WINDOW       = 96      # 96 x 15m = 24h
REV5_ST_PERIOD        = 7
REV5_ST_FACTOR        = 2.0
REV5_SL_ATR           = float(os.environ.get("REV5_SL_ATR", 3.0))   # 2026-09-03 confirmed
REV5_TP_R             = float(os.environ.get("REV5_TP_R", 1.0))    # 2026-09-03 retune
REV5_HOLD_SECONDS     = int(os.environ.get("REV5_HOLD_SECONDS", 96 * 3600))   # 4 days
REV5_MIN_QUOTE_VOL    = float(os.environ.get("REV5_MIN_QUOTE_VOL", 2_000_000))
REV5_MAX_CONCURRENT   = int(os.environ.get("REV5_MAX_CONCURRENT", 30))
REV5_RISK_USDT        = float(os.environ.get("REV5_RISK_USDT", 5.0))
REV5_MAX_MARGIN_USDT  = float(os.environ.get("REV5_MAX_MARGIN_USDT", 40))
REV5_SCAN_SECONDS     = int(os.environ.get("REV5_SCAN_SECONDS", 300))
REV5_COOLDOWN_SECONDS = int(os.environ.get("REV5_COOLDOWN_SECONDS", 24 * 3600))

rev5_open_trades = {}
rev5_pending     = {}
rev5_last_fire   = {}


def _ema_list(vals, n):
    if not vals:
        return []
    k = 2.0 / (n + 1.0)
    out = [vals[0]]
    for x in vals[1:]:
        out.append(x * k + out[-1] * (1.0 - k))
    return out


def _heikin(opens, highs, lows, closes):
    ha_c = [(opens[i] + highs[i] + lows[i] + closes[i]) / 4.0 for i in range(len(closes))]
    ha_o = [(opens[0] + closes[0]) / 2.0]
    for i in range(1, len(closes)):
        ha_o.append((ha_o[-1] + ha_c[i - 1]) / 2.0)
    ha_h = [max(highs[i], ha_o[i], ha_c[i]) for i in range(len(closes))]
    ha_l = [min(lows[i], ha_o[i], ha_c[i]) for i in range(len(closes))]
    return ha_o, ha_h, ha_l, ha_c


def _supertrend_dir(highs, lows, closes, period, factor):
    """Wilder-smoothed ATR Supertrend. Returns the direction list (+1 up, -1 down)."""
    n = len(closes)
    if n < period + 2:
        return None
    trs = []
    for i in range(n):
        pc = closes[i - 1] if i > 0 else closes[0]
        trs.append(max(highs[i] - lows[i], abs(highs[i] - pc), abs(lows[i] - pc)))
    a = [trs[0]]
    k = 1.0 / period
    for x in trs[1:]:
        a.append(x * k + a[-1] * (1.0 - k))
    fu = [(highs[0] + lows[0]) / 2.0 + factor * a[0]]
    fl = [(highs[0] + lows[0]) / 2.0 - factor * a[0]]
    d  = [1]
    for i in range(1, n):
        hl2 = (highs[i] + lows[i]) / 2.0
        ub, lb = hl2 + factor * a[i], hl2 - factor * a[i]
        fu.append(ub if (ub < fu[-1] or closes[i - 1] > fu[-1]) else fu[-1])
        fl.append(lb if (lb > fl[-1] or closes[i - 1] < fl[-1]) else fl[-1])
        if d[-1] == 1:
            d.append(-1 if closes[i] < fl[-1] else 1)
        else:
            d.append(1 if closes[i] > fu[-1] else -1)
    return d


def _cci_list(highs, lows, closes, n=14):
    out = []
    for i in range(len(closes)):
        if i < n - 1:
            out.append(None); continue
        tps = [(highs[j] + lows[j] + closes[j]) / 3.0 for j in range(i - n + 1, i + 1)]
        sma = sum(tps) / n
        md = sum(abs(x - sma) for x in tps) / n
        out.append(None if md == 0 else (tps[-1] - sma) / (0.015 * md))
    return out


def rev5_check_signal(symbol, btc_ret, eng):
    """T5 crash-continuation SHORT. Returns (side, entry, sl, tp) or None."""
    need = 300
    candles = get_candles(symbol, limit=need + REV_CANDLE_BUFFER, interval="15m")
    if candles:
        _t = _bar_ms(candles[-1])
        if _t and (_t % 900000) != 0:
            candles = candles[:-1]           # closed bars only
    if not candles or len(candles) < need:
        return None
    opens  = [float(c["open"]) for c in candles]
    closes = [cl(c) for c in candles]
    highs  = [h(c)  for c in candles]
    lows   = [l(c)  for c in candles]

    px = closes[-1]
    if px <= 0 or px < 0.001:
        return None

    # ---- crash gate: 24h return <= -20% ----
    past = closes[-(REV5_RET_WINDOW + 1)]
    if past <= 0:
        return None
    coin_ret = px / past - 1.0
    # ---- 2026-09-03: EXCESS DROP vs BTC replaces the absolute -20% gate ----
    # How much further this coin fell than BTC over the same 24h. BTC calm + one coin
    # down hard = that coin's own problem, and that selling continues. The same drop
    # while BTC is falling is just beta, and it bounces. By BTC 14d regime the OLD
    # spec scored BEAR -0.020 / BULL +0.067 / FLAT +0.155 - the market half had no edge.
    # Validated the right way round: TUNED on BingX, held out on Binance.
    #   BingX   8.8 tr/wk meanR +0.143 win 58.2% 7/9 months
    #   Binance 22.1 tr/wk meanR +0.081 win 55.1% 8/12, TRAIN +0.083 / TEST +0.079,
    #           flip -0.132, random z +3.33
    # Two earlier Binance-tuned versions BOTH died on BingX with a POSITIVE side-flip.
    # Order matters: BingX data starts Nov-2025, so Binance-first tuning silently fits
    # Aug-Oct 2025, which is where the old edge lived.
    _btc24 = rev_btc_24h()
    if _btc24 is None:
        return None                      # skip rather than guess
    if (coin_ret - _btc24) > REV5_EXCESS_DROP:
        return None

    atr = atr_series(highs, lows, closes, REV_ATR_LEN)
    if not atr or atr[-1] is None or atr[-1] <= 0:
        return None
    atr_now = atr[-1]
    # 2026-09-03: ATR% floor. Cost in R = slippage / stop distance, and the stop is a
    # multiple of ATR, so a floor here keeps the fixed 20bps a small fraction of R.
    if (atr_now / px) < REV5_ATRP_MIN:
        return None

    ema200 = _ema_list(closes, 200)
    ema250 = _ema_list(closes, 250)

    # ---- trigger A: Heikin-Ashi Supertrend flip DOWN + close < EMA200 ----
    trigger = None
    ha_o, ha_h, ha_l, ha_c = _heikin(opens, highs, lows, closes)
    d = _supertrend_dir(ha_h, ha_l, ha_c, REV5_ST_PERIOD, REV5_ST_FACTOR)
    if d and len(d) >= 2 and d[-1] == -1 and d[-2] == 1 and px < ema200[-1]:
        trigger = "ST"

    # ---- trigger B: EMA/CCI/MACD bearish zero-cross ----
    # 2026-09-03: OFF by default. Tuned on BingX and held out on Binance, the
    # Supertrend-only variant survived both exchanges; adding CCI did not.
    if trigger is None and not REV5_ST_ONLY:
        e12 = _ema_list(closes, 12); e26 = _ema_list(closes, 26)
        macd = [e12[i] - e26[i] for i in range(len(closes))]
        sig9 = _ema_list(macd, 9)
        hist = macd[-1] - sig9[-1]
        cci = _cci_list(highs, lows, closes, 14)
        recent = [x for x in cci[-13:-1] if x is not None]
        if (px < ema250[-1] and hist < 0 and cci[-1] is not None
                and cci[-2] is not None and cci[-2] >= 0 and cci[-1] < 0
                and recent and max(recent) > 100):
            trigger = "ECM"

    if trigger is None:
        return None

    # range regime: continuation engine wants WIDE
    _ok, _reg = range_allows(symbol, eng.get("range_regime"), label=" T5")
    if not _ok:
        return None

    risk = REV5_SL_ATR * atr_now
    if risk <= 0 or (risk / px) > eng.get("sl_cap_pct", REV_SL_CAP_PCT):
        return None
    entry = px
    sl = entry + risk
    tp = entry - REV5_TP_R * risk
    print(f"[T5] {symbol} crash-short trigger={trigger} regime={_reg} "
          f"entry={entry} sl={round(sl,8)} tp={round(tp,8)}")
    return ("SELL", entry, sl, tp)


REV_T5 = {
    "name": "TIGHT 5", "tag": "t5",
    "signal_fn": rev5_check_signal,
    "ret_thr": 0.0, "vol_mult": 0.0, "vol_mult_max": 0.0, "atrp_max": 0.0,
    "side_only": "SELL",
    # 2026-09-03: WIDE gate REMOVED. The excess-drop rule already strips the market
    # component, so the regime filter only cut trades without adding edge.
    "range_regime": None,
    "cvd_filter": False,        # crash entries never print a new high
    "min_quote_vol": REV5_MIN_QUOTE_VOL,
    "long_sl_atr": REV5_SL_ATR, "long_tp_r": REV5_TP_R,
    "short_sl_atr": REV5_SL_ATR, "short_tp_r": REV5_TP_R,
    "sl_cap_pct": REV_SL_CAP_PCT, "risk_usdt": REV5_RISK_USDT, "leverage": REV_LEVERAGE,
    "max_concurrent": REV5_MAX_CONCURRENT, "max_margin": REV5_MAX_MARGIN_USDT,
    "cooldown_s": REV5_COOLDOWN_SECONDS,
    "hold_seconds": REV5_HOLD_SECONDS,
    "open": rev5_open_trades, "pending": rev5_pending, "last_fire": rev5_last_fire,
}


# ============================================================================
# ==================== TIGHT 6 = ATR%-GATED RANGE-EXTREME REVERSION ==========
# Found 2026-08-31. This is the "scalping" engine, and it is the first small-TP
# strategy in this project that is net-positive. It exists because of ONE idea:
#
#   THE COST-IN-R LAW:   cost in R = slippage / (SL_ATR x ATR%)
#
# Every earlier strategy was scored on all coins POOLED. But at 20bps on a
# 2xATR stop, the cost is 0.32R in the calmest ATR decile and 0.023R in the
# wildest - a 14x spread. Pooling averages a harvestable high-ATR subset with an
# unharvestable low-ATR majority, which is why ~70 families measured "dead".
# Gate on ATR% and the same reversion signal turns positive, and a TP small
# enough to give a 75% win rate is no longer eaten by fees.
#
# ===== 2026-09-01 RETUNE. The spec below REPLACES the original Binance-tuned one.
# Why it changed: the first version was tuned on Binance (459 coins) and scored
# 102 tr/wk / 12-of-12 positive months there. Run FROZEN on BingX's own 249-coin
# 8-month file - the exchange this bot actually trades - it gave 16 tr/wk and
# meanR +0.076. BingX carries about HALF the per-bar volume of Binance (median
# $22k vs $42.8k), so the same $100k bar floor cuts far more of the universe.
# Live it produced ~2 trades/day, which left the dedicated slots idle.
# Everything below was then re-derived DIRECTLY on BingX data, so there is no
# cross-exchange transfer discount left to apply.
#
# SPEC:
#   pos24 >= 0.995 -> SELL   (6h range, near the edge; 12h/exact-edge measured worse here)
#   SHORT ONLY               <- the LONG leg is the main source of losing months
#   ATR% >= 1.2%             <- the load-bearing gate, and the fix for losing months
#   signal-bar quote volume >= $2k   (per-BAR, not the 24h ticker screen)
#   NO range-regime filter   (the ATR% gate already does that job; adding it costs trades)
#   dedup / cooldown 1h, SL 2.0 x ATR14, TP 1.0R, hold 24h, resting limit entry
#
# MEASURED (BingX 249 coins, Nov2025-Jul2026, 20bps, strict sim, limit entry,
# exit scan from i+1, stop-fills-first):
#   6.4 tr/day | win 60.8% | meanR +0.188 | max drawdown 17.2R
#   9 of 9 months positive, worst month +0.004 - no losing month in the sample
#   TRAIN +0.16 / TEST +0.13, side-flip control -0.133
#
# HOW THE LOSING MONTHS WERE REMOVED (both steps matter, in this order):
#   1. Drop the LONG leg. In losing months SHORT was ~flat (-0.008) while LONG
#      was clearly negative (-0.050). Engine did BTC-4d regime gating badly - a
#      gate on BTC return was tested at +3/5/8/10% and helped at NO threshold,
#      so it was NOT adopted. Dropping LONG: months 5/9 -> 6/9, drawdown 85R -> 32R.
#   2. Raise ATR% 0.8% -> 1.2%. This is what actually finished the job:
#      months 6/9 -> 9/9 and drawdown 32R -> 17R. In the bad months the trades
#      below 1.2% ATR were the negative ones (-0.015) while 1.2-2% stayed
#      positive (+0.054) - exactly what the cost-in-R law predicts.
#
# SIZING - risk is set by DRAWDOWN, not by feel:
#   risk per trade = account x 0.30 / 17.2  ~=  account / 57
#   Shipped at $4, which is the correct size for roughly a $230 account and is
#   ABOVE the -30% rule for a $150 one (Faisal chose it knowingly).
#   Expected at $4: mean +$5.22/day, median +$3.79, but 39% of days are LOSERS,
#   p5 day -$14.69, worst day in sample -$28.27, worst week -$39.37.
#   Judge this engine by the MONTH, never by the day.
#
# DO NOT re-add, all measured worse on BingX data: CVD filter, flow gate, volume
# multiplier, range-regime filter, BTC-4d regime gate, wider SL (PnL falls
# monotonically past SL 3.5), partial TP / breakeven / trailing exits.
#
# THE RISK: the entire edge is saved entry slippage. 0bps / 20bps / 50bps /
# 100bps ladder degrades steadily and crosses zero near 100bps. A $2k bar-volume
# floor means genuinely thin coins, so if the resting limit does not fill the
# trade MUST be skipped, never converted to market.
#
# SLOTS: own cap, deliberately NOT shared with T1-T5.
# ============================================================================

REV6_ENGINE_ENABLED   = os.environ.get("REV6_ENGINE_ENABLED", "1") == "1"
rev6_auto_enabled     = AUTO_RESUME_ON_START   # /t6_start /t6_stop
REV6_POS_WINDOW       = int(os.environ.get("REV6_POS_WINDOW", 24))      # 24 x 15m = 6h
REV6_EXTREME          = float(os.environ.get("REV6_EXTREME", 0.005))    # near the edge, not exactly on it
REV6_ATRP_MIN         = float(os.environ.get("REV6_ATRP_MIN", 0.012))   # THE gate: ATR% >= 1.2%
REV6_MIN_BAR_QV       = float(os.environ.get("REV6_MIN_BAR_QV", 2_000))    # signal-BAR quote vol
REV6_MIN_QUOTE_VOL    = float(os.environ.get("REV6_MIN_QUOTE_VOL", 100_000))  # 24h universe screen only
# ---- 2026-09-09 T6 RETUNE (entry untouched, only the exit geometry) ----
# Measured through the live-code harness: the SHIPPED config is flat -
#   live now (SL 2.0xATR, TP 1.0R, 24h, cap 25): 75.2 tr/wk, meanR -0.001, R/wk -0.04,
#   TRAIN -0.021 / TEST +0.020, 7/13 months.
# 378-cell grid (SL x TP x hold x cap); 77 cells have win >= 50% AND both halves positive.
#   max PnL  (SL 5.0, TP 1.5R, 24h, uncapped)  79.6 tr/wk  R +0.037  win 51.6%  R/wk +2.97  6/13 mo
#   CHOSEN   (SL 5.0, TP 1.0R, 48h, uncapped)  79.6 tr/wk  R +0.033  win 53.4%  R/wk +2.63  8/13 mo
#   max win  (SL 5.0, TP 0.75R, 48h)           79.6 tr/wk  R +0.032  win 59.6%  R/wk +2.52  7/13 mo
# The 48h cell was chosen for month-consistency at ~11% less PnL. Trade count RISES.
# Coin holdout positive in BOTH halves (+0.064 / +0.033). Dies at 50bps like the others.
REV6_SL_ATR           = float(os.environ.get("REV6_SL_ATR", 5.0))   # 2026-09-09: 2.0 -> 5.0
REV6_TP_R             = float(os.environ.get("REV6_TP_R", 1.0))
REV6_HOLD_SECONDS     = int(os.environ.get("REV6_HOLD_SECONDS", 48 * 3600))  # 2026-09-09: 24h -> 48h
REV6_MAX_CONCURRENT   = int(os.environ.get("REV6_MAX_CONCURRENT", 200))  # 2026-09-09: 25 -> 200 (uncapped)
REV6_RISK_USDT        = float(os.environ.get("REV6_RISK_USDT", 4.0))
REV6_MAX_MARGIN_USDT  = float(os.environ.get("REV6_MAX_MARGIN_USDT", 60))
REV6_SCAN_SECONDS     = int(os.environ.get("REV6_SCAN_SECONDS", 300))
REV6_COOLDOWN_SECONDS = int(os.environ.get("REV6_COOLDOWN_SECONDS", 3600))  # dedup 1h
REV6_MAX_SYMBOLS      = int(os.environ.get("REV6_MAX_SYMBOLS", 600))

rev6_open_trades = {}
rev6_pending     = {}
rev6_last_fire   = {}


def rev6_check_signal(symbol, btc_ret, eng):
    """T6 ATR%-gated range-extreme reversion, BOTH legs.
    Returns (side, entry, sl, tp) or None.

    NOTE ON THE VOLUME TEST: the backtest's $100k floor was the SIGNAL BAR's own
    quote volume, not the 24h ticker figure that get_liquid_symbols screens on.
    Those are different quantities, so the bar-level test is done here and the
    engine's min_quote_vol is only a loose universe bound. BingX klines carry
    BASE volume, so quote volume is rebuilt as volume * close - the same way the
    backtest built it from the BingX CSV."""
    win  = eng.get("pos_window", REV6_POS_WINDOW)
    need = win + REV_ATR_LEN + 5
    candles = get_candles(symbol, limit=need + REV_CANDLE_BUFFER, interval="15m")
    # closed bars only - a forming bar would make pos48 mean "is price at this
    # instant's running high" instead of "did the bar CLOSE at the high".
    if candles:
        _t = _bar_ms(candles[-1])
        if _t and (_t % 900000) != 0:
            candles = candles[:-1]
    if not candles or len(candles) < need:
        _rev_log_thin(symbol, eng, len(candles) if candles else 0, need)
        return None

    closes = [cl(c) for c in candles]
    highs  = [h(c)  for c in candles]
    lows   = [l(c)  for c in candles]

    px = closes[-1]
    if px <= 0 or px < 0.001:
        return None

    # ---- signal-bar quote volume floor ----
    bar_qv = v(candles[-1]) * px
    if bar_qv < eng.get("min_bar_qv", REV6_MIN_BAR_QV):
        return None

    # ---- ATR% gate: THE condition this whole engine rests on ----
    atr = atr_series(highs, lows, closes, REV_ATR_LEN)
    if not atr or atr[-1] is None or atr[-1] <= 0:
        return None
    atr_now = atr[-1]
    if (atr_now / px) < eng.get("atrp_min", REV6_ATRP_MIN):
        return None

    # ---- 12h range extreme, on HIGHS/LOWS (never the close-range; see the
    #      2026-08-25 note in rev_check_signal - a close-range fires ~6x too often) ----
    win_hi = max(highs[-win:])
    win_lo = min(lows[-win:])
    if win_hi <= win_lo:
        return None
    pos = (px - win_lo) / (win_hi - win_lo)

    ext = eng.get("extreme", REV6_EXTREME)
    if pos <= ext:
        side = "BUY"
    elif pos >= (1.0 - ext):
        side = "SELL"
    else:
        return None

    so = eng.get("side_only")
    if so and side != so:
        return None

    # ---- range regime: reversion needs a range to revert inside ----
    _ok, _reg = range_allows(symbol, eng.get("range_regime"), label=" T6")
    if not _ok:
        return None

    risk = eng.get("long_sl_atr", REV6_SL_ATR) * atr_now
    if risk <= 0 or (risk / px) > eng.get("sl_cap_pct", REV_SL_CAP_PCT):
        return None

    entry = px
    tp_r = eng.get("long_tp_r", REV6_TP_R)
    if side == "BUY":
        sl = entry - risk
        tp = entry + tp_r * risk
    else:
        sl = entry + risk
        tp = entry - tp_r * risk

    print(f"[T6] {symbol} {side} pos{win}={pos:.4f} atr%={100*atr_now/px:.2f} "
          f"barqv=${bar_qv:,.0f} regime={_reg} entry={entry} "
          f"sl={round(sl,8)} tp={round(tp,8)}")
    return (side, entry, sl, tp)


REV_T6 = {
    "name": "TIGHT 6", "tag": "t6",
    "signal_fn": rev6_check_signal,
    "ret_thr": 0.0, "vol_mult": 0.0, "vol_mult_max": 0.0, "atrp_max": 0.0,
    "side_only": "SELL",        # SHORT only - see the 2026-09-01 note above
    "pos_window": REV6_POS_WINDOW,
    "range_window": REV6_POS_WINDOW,   # only used for the startup log line
    "extreme": REV6_EXTREME,
    "atrp_min": REV6_ATRP_MIN,
    "min_bar_qv": REV6_MIN_BAR_QV,
    "range_regime": None,       # no regime filter - the ATR%>=1.2% gate already does this job
    "cvd_filter": False,        # measured: CVD makes T6 worse (10.35 -> 7.22 R/wk)
    "flow_gate": False,         # measured: cuts too many trades for no meanR gain
    "min_quote_vol": REV6_MIN_QUOTE_VOL,
    "long_sl_atr": REV6_SL_ATR, "long_tp_r": REV6_TP_R,
    "short_sl_atr": REV6_SL_ATR, "short_tp_r": REV6_TP_R,
    "sl_cap_pct": REV_SL_CAP_PCT, "risk_usdt": REV6_RISK_USDT, "leverage": REV_LEVERAGE,
    "max_concurrent": REV6_MAX_CONCURRENT, "max_margin": REV6_MAX_MARGIN_USDT,
    "cooldown_s": REV6_COOLDOWN_SECONDS,
    "hold_seconds": REV6_HOLD_SECONDS,
    "max_symbols": REV6_MAX_SYMBOLS,
    "open": rev6_open_trades, "pending": rev6_pending, "last_fire": rev6_last_fire,
}



# ============================================================================
# TIGHT 5 (2026-09-07 REBUILD) = S1, the 30-DAY-LOW BREAKDOWN SHORT.
# Replaces the crash-continuation engine in the same slot. Faisal chose T5 because
# it had not produced a single trade; the live trades he does get come from T1, T4
# and T6, so this swaps the dead slot rather than a working one.
#
# WHY THIS ENGINE EXISTS - it is the FIRST trend-following engine in the bot.
# T1/T2/T3/T4/T6 are all mean-REVERSION ("it went too far, it will come back").
# Faisal's own diagnosis: "tumi trend follow na kore trade strategy koro". S1 is the
# opposite - a coin closing at a NEW 30-day low while the market rallies is genuinely
# weak and stays weak, so we go WITH the break instead of against it. That is why it
# is the only short in the bot that is positive in BOTH regimes.
#
# THE RULE (daily bars, built from 15m klines)
#   1. Today's close is BELOW the 30-day low, and yesterday's close was not
#      (first break only, no re-entry on the same leg).
#   2. The coin's 30-day realised volatility is BELOW the cross-sectional median
#      of the coins scanned that cycle. A CALM coin breaking down, not an already
#      wild one. This is the load-bearing filter.
#   3. 7-day average quote volume >= $10M.
#   4. Not already destroyed: still within 60% of its own 90-day high.
#   -> SHORT. Disaster stop +30%. Once more than 15% in profit, trail 15% from the
#      best point. No TP. 180-day cap.
#
# MEASURED (Binance daily 2024-01..2025-07 = BULL, BTC +162% | BingX daily = BEAR)
#                          BULL              BEAR
#   trades/week            30.5              9.2
#   win rate               70.6%             73.1%
#   bps/trade              +725              +865
#   TRAIN / TEST           +532 / +918       +1,689 / +50
#   coin holdout A / B     +674 / +785       +814 / +906
#   side-flip              -490 (mirror)     -774
#   top-3 concentration    13%               40%
#   at $75 notional        +$166/wk          +$60/wk   (pre-cap, per-trade basis)
#   vs T4 in the SAME bull data: T4 = -76 bps. S1 = +725 bps at 70.6% win.
#
# THE TWO UNIVERSAL FILTERS: 16 candidate filters were scanned across both datasets
# AND both halves of each. Only `vrel < 1` (calm coin) and the $10M liquidity floor
# hold everywhere. Everything else is regime-specific and will lose money applied
# blind - e.g. "near its 90d high" is +1,672 in bear but -1,368 in bull; "tight 30d
# base" is +914 bear / -251 bull.
#
# DO NOT RETRY (all measured 2026-09-06/07)
#   - vrel < 0.7 (even calmer): bull collapses to -610 bps, win 46%.
#   - 60-day-low break instead of 30: bull fine but bear TEST -321.
#   - The other six breakdown families (3 lower closes, squeeze-break, volume
#     expansion, failed breakout, lost EMA50): ALL excellent in bear (win 75-87%)
#     and NEGATIVE in the bull TRAIN half. Bear-only, not all-weather.
#   - Fixed TP: raises win to ~72% and cuts PnL to a third, the same pattern
#     measured five times across this project.
#   - 60d time-close scores higher in bull (+991) but drops in bear (+601 vs +794),
#     i.e. it is bull-tuned. Trailing is the balanced choice.
#
# CAVEAT to repeat whenever quoting these: the BULL half is where the evidence is
# strong (n=1,980, both halves positive). The BEAR half is n=167 with TEST ~0.
# Daily bars mean this fires at most once per coin per day and holds for weeks.
# ============================================================================
# ---- 2026-09-09 T5/S1 RETUNE. Four levers, the SIGNAL ITSELF IS UNCHANGED ----
# He asked what was blocking T5 (it had produced no live trades). Four causes, all measured:
#   1. the signal is genuinely rare, ~10 raw/wk across the universe
#   2. 180-day holds against cap 20 lock every slot for months
#   3. REV5B_FRESH_SECONDS = 6h discards any signal not scanned within 6h of the daily close
#   4. the calm-vol median needs 40 coin samples before it returns anything, so every
#      restart re-runs that warm-up - and he redeploys often
# Portfolio-form measurement (BingX 249 coins 35wk = BEAR, Binance 404 coins 82wk = BULL, 30bps):
#          live (W30, calm on, cap 20, 180d)   ->   new (W20, calm off, cap 60, 45d)
#   BEAR   1.4 tr/wk  +1,377 bps  win 90%      ->   5.2 tr/wk  +782 bps  win 77.3%  TRAIN +883 / TEST +678
#   BULL   2.3 tr/wk    +589 bps  win 75%      ->   9.2 tr/wk  +507 bps  win 71.0%  TRAIN +251 / TEST +797
# ~4x the trades with all four halves positive. THE MOST COST-ROBUST ENGINE IN THE BOT:
# it survives 100bps (bear +712, bull +437) because the stop sits 30% away, so cost-in-R
# is tiny. Side-flip a clean mirror (-842 / -567); top-3 concentration 15% / 7% across
# 81 and 290 coins. Months 4/8 and 10/19 - lumpy, judge it by the quarter not the month.
# THE CAP IS NO LONGER THE BOTTLENECK: cap 60, 100, 200 and uncapped are identical; what
# binds now is one-position-per-coin. Do not raise the cap further looking for trades.
# Supply levers tested: q7 $10M -> $5M/$2M/$1M roughly HALVES bps; dd90 -60% -> -90% does
# nothing; window 10 or 7 days is better in bear but the BULL TRAIN half goes negative,
# so 20 days is the regime-safe choice.
# Revert with REV5B_LOW_WINDOW=30 REV5B_CALM_FILTER=1 REV5B_MAX_CONCURRENT=20
# REV5B_HOLD_SECONDS=15552000.
REV5B_LOW_WINDOW      = int(os.environ.get("REV5B_LOW_WINDOW", 20))       # 2026-09-09: 30 -> 20
REV5B_CALM_FILTER     = os.environ.get("REV5B_CALM_FILTER", "0") == "1"   # 2026-09-09: OFF
REV5B_VOL_WINDOW      = int(os.environ.get("REV5B_VOL_WINDOW", 30))       # 30d realised vol
REV5B_MIN_QUOTE_VOL   = float(os.environ.get("REV5B_MIN_QUOTE_VOL", 10_000_000))
REV5B_DD90_MIN        = float(os.environ.get("REV5B_DD90_MIN", -0.60))    # not already -60%
REV5B_DSTOP_PCT       = float(os.environ.get("REV5B_DSTOP_PCT", 0.30))
REV5B_TRAIL_ARM       = float(os.environ.get("REV5B_TRAIL_ARM", 0.15))    # arm at +15%
REV5B_TRAIL_GIVE      = float(os.environ.get("REV5B_TRAIL_GIVE", 0.15))   # give back 15%
REV5B_HOLD_SECONDS    = int(os.environ.get("REV5B_HOLD_SECONDS", 45 * 24 * 3600))  # 2026-09-09: 180d -> 45d
REV5B_FRESH_SECONDS   = int(os.environ.get("REV5B_FRESH_SECONDS", 6 * 3600))
# ^ only act in the first 6h after a daily close, so one daily signal is not re-fired
#   all day at progressively worse prices.

# CROSS-SECTIONAL VOLATILITY MEDIAN.
# The "calm coin" test is relative - vol below the median of the coins being scanned -
# so a market-wide number is needed. Rather than spend extra API calls building it, the
# median is accumulated from the coins this engine already fetches: every scanned coin
# contributes its 30d vol to a rolling sample and the median of that sample is the
# threshold. Self-calibrating, zero extra requests. Consequence to expect on deploy:
# the FIRST scan cycle produces no trades because the sample is not populated yet.
_rev5b_vols = deque(maxlen=400)
_rev5b_vol_median = {"value": None, "ts": 0}


def _rev5b_note_vol(vol):
    """Record one coin's 30d vol and refresh the median (needs >=40 samples)."""
    if vol is None or not (vol > 0):
        return
    _rev5b_vols.append(vol)
    if len(_rev5b_vols) >= 40:
        xs = sorted(_rev5b_vols)
        n = len(xs)
        _rev5b_vol_median["value"] = xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2.0
        _rev5b_vol_median["ts"] = time.time()


def _rev5b_daily(candles):
    """Group closed 15m bars into CLOSED UTC daily bars.

    Returns (bars, last_close_ms); each bar is (high, low, close, quote_vol).
    A day is only emitted with all 96 of its 15m bars, so a partial day can never
    be read as closed.
    """
    buckets = {}
    for c in candles:
        t = _bar_ms(c)
        if not t:
            continue
        k = (t // 86400000) * 86400000
        buckets.setdefault(k, []).append((t, c))
    out = []; last_close = 0
    for k in sorted(buckets):
        grp = sorted(buckets[k], key=lambda x: x[0])
        if len(grp) < 96:
            continue
        cs = [x[1] for x in grp]
        out.append((max(h(c) for c in cs), min(l(c) for c in cs), cl(cs[-1]),
                    sum(v(c) * cl(c) for c in cs)))
        last_close = k + 86400000
    return out, last_close


def rev5b_check_signal(symbol, btc_ret, eng):
    """S1 breakdown short. Returns (side, entry, sl, tp) or None."""
    need = (REV5B_LOW_WINDOW + REV5B_VOL_WINDOW + 70) * 96      # ~130 daily bars
    candles = get_candles(symbol, limit=min(need, 1400) + REV_CANDLE_BUFFER, interval="15m")
    if candles:
        _t = _bar_ms(candles[-1])
        if _t and (_t % 900000) != 0:
            candles = candles[:-1]
    if not candles or len(candles) < 96 * (REV5B_LOW_WINDOW + 5):
        _rev_log_thin(symbol, eng, len(candles) if candles else 0, 96 * (REV5B_LOW_WINDOW + 5))
        return None

    bars, last_close_ms = _rev5b_daily(candles)
    W = eng.get("low_window", REV5B_LOW_WINDOW)
    if len(bars) < W + 5:
        return None

    # act only just after a daily close
    if last_close_ms:
        age = time.time() - (last_close_ms / 1000.0)
        if age < 0 or age > eng.get("fresh_seconds", REV5B_FRESH_SECONDS):
            return None

    hi = [b[0] for b in bars]; lo = [b[1] for b in bars]
    cls = [b[2] for b in bars]; qv = [b[3] for b in bars]
    i = len(bars) - 1

    # ---- 1. first break of the 30-day low ----
    prior_low = min(lo[i - W:i])
    prev_low  = min(lo[i - 1 - W:i - 1]) if i - 1 - W >= 0 else None
    if prev_low is None:
        return None
    if not (cls[i] < prior_low and cls[i - 1] >= prev_low):
        return None

    # ---- 3. liquidity ----
    q7 = sum(qv[i - 6:i + 1]) / 7.0
    if q7 < eng.get("min_quote_vol", REV5B_MIN_QUOTE_VOL):
        return None

    # ---- 4. not already destroyed ----
    look90 = min(90, len(cls))
    hi90 = max(hi[-look90:])
    if hi90 > 0:
        dd90 = cls[i] / hi90 - 1.0
        if dd90 < eng.get("dd90_min", REV5B_DD90_MIN):
            return None

    # ---- 2. calm coin: 30d realised vol below the cross-sectional median ----
    VW = eng.get("vol_window", REV5B_VOL_WINDOW)
    rets = [cls[k] / cls[k - 1] - 1.0 for k in range(i - VW + 1, i + 1) if cls[k - 1] > 0]
    if len(rets) < VW - 2:
        return None
    m = sum(rets) / len(rets)
    vol = (sum((x - m) ** 2 for x in rets) / max(1, len(rets) - 1)) ** 0.5
    _rev5b_note_vol(vol)
    med = _rev5b_vol_median.get("value")
    # 2026-09-09: the calm gate is now OPTIONAL and defaults OFF. Dropping it is one of
    # the four levers that took the engine from 1.4/2.3 trades a week to 5.2/9.6. The vol
    # sample is still accumulated either way, so switching the filter back on needs no
    # warm-up. Keeping it ON also meant that after every restart the engine took NO trades
    # until 40 coins had been sampled.
    if eng.get("calm_filter", REV5B_CALM_FILTER):
        if med is None or vol >= med:
            # sample not populated yet (first cycle), or this coin is not calm
            return None

    px = cls[i]
    if px <= 0 or px < 0.001:
        return None
    dstop = eng.get("dstop_pct", REV5B_DSTOP_PCT)
    sl = px * (1.0 + dstop)
    tp = px * (1.0 - dstop * 3.0)      # deliberately out of reach; the trail is the exit
    if tp <= 0:
        return None
    print(f"[T5/S1] {symbol} SELL {W}d-low break low={round(prior_low,8)} close={px} "
          f"vol={vol:.4f} med={(f'{med:.4f}' if med is not None else 'n/a')} "
          f"calm={'on' if eng.get('calm_filter', REV5B_CALM_FILTER) else 'off'} "
          f"q7=${q7:,.0f} sl={round(sl,8)}")
    return ("SELL", px, sl, tp)


# ============================================================================
# T3 SLOT (2026-09-09) - 10-DAY-LOW BREAKDOWN SHORT, BEAR-GATED
#
# The slot had been empty since the old HTF clean-break retest engine was disabled
# (it measured -2.46 R/wk, the biggest single leak in the bot). Four fresh families were
# tested for it and all failed: failed-breakout of the 20d high (0.1 tr/wk, no signal),
# loss of EMA50 (TRAIN negative), squeeze -> 10d-low break (bear good, BULL TEST -703),
# and the clean-level 4H sweep even after a full stop/TP grid, a session filter and a
# bear gate (best bear cell 67 tr/wk +85 bps win 60% but TRAIN +150 / TEST +18, and ZERO
# cells pass on bull data). Do not retry those.
#
# WHAT WORKS is not a new family at all: it is the T5/S1 machinery at a SHORTER low
# window, restricted to bear regimes. W=10 was already known to beat W=20 in bear and to
# fail only because its UNGATED bull TRAIN half is negative - so gating it removes exactly
# the half that was broken, and a 10-day low is a different signal from T5's 20-day low,
# so the two do not duplicate each other.
#   BEAR (BingX 249 coins, 35wk, 30bps):
#       7.1 tr/wk  +788 bps  win 72.6%  TRAIN +790 / TEST +786  top3 12%  90 coins
#       survives 100bps (+718 bps) - the stop sits 30% away so cost-in-R is tiny
#       side-flip -848 bps, a clean mirror
#   BULL data, bear-gated days only (Binance 404 coins, 82wk):
#       11.3 tr/wk +163 bps  win 64.4%  TRAIN +47 / TEST +314  10/17 months
#
# THE GATE IS THE EXISTING LONG GATE, INVERTED. revl_gate_open() is True when BTC is above
# EMA50 > EMA200 AND breadth > 50%; T3 trades only when it is False. That is his
# "bull a long, bear a short" architecture in one line: the same switch turns the long book
# on and this engine off. Kill the gate with REV3_BEAR_GATE=0.
# ⚠️ The gate was open ~28% of days in the bull sample and NEVER in the bear sample, so
# expect T3 to be BUSY in a downtrend and silent in a strong uptrend - that is by design.
# Revert the whole slot with REV3_ENGINE_ENABLED=0.
# ============================================================================
REV3_ENGINE_ENABLED   = os.environ.get("REV3_ENGINE_ENABLED", "1") == "1"
REV3_LOW_WINDOW       = int(os.environ.get("REV3_LOW_WINDOW", 10))      # 10-day low, vs T5's 20
REV3_BEAR_GATE        = os.environ.get("REV3_BEAR_GATE", "1") == "1"
REV3_SCAN_SECONDS     = int(os.environ.get("REV3_SCAN_SECONDS", 900))


def rev3_check_signal(symbol, btc_ret, eng):
    """T3 = the T5/S1 rule at a 10-day window, and only while the long gate is SHUT."""
    if REV3_BEAR_GATE:
        # 2026-09-15: needs a CONFIRMED non-rally, not merely "not OPEN".
        try:
            if not revl_gate_shut():
                return None
        except Exception as e:
            print(f"[T3 GATE] unreadable, skipping: {e}")
            return None
    return rev5b_check_signal(symbol, btc_ret, eng)


REV_T3 = {
    "name": "TIGHT 3", "tag": "t3",
    "signal_fn": rev3_check_signal,
    "side_only": "SELL",
    "ret_thr": 0.0, "vol_mult": 0.0, "vol_mult_max": 0.0,
    "atrp_max": 0.0, "atrp_min": 0.0,
    "pos_window": 0, "range_window": 0, "extreme": 0.0,
    "low_window": REV3_LOW_WINDOW, "vol_window": REV5B_VOL_WINDOW,
    "calm_filter": False,
    "min_quote_vol": REV5B_MIN_QUOTE_VOL, "dd90_min": REV5B_DD90_MIN,
    "fresh_seconds": REV5B_FRESH_SECONDS,
    "dstop_pct": REV5B_DSTOP_PCT,
    "trail_arm": REV5B_TRAIL_ARM, "trail_give": REV5B_TRAIL_GIVE,
    "regime_min_btc": None, "range_regime": None,
    "cvd_filter": False, "flow_gate": False,
    "long_sl_atr": 0.0, "long_tp_r": 0.0, "short_sl_atr": 0.0, "short_tp_r": 0.0,
    "sl_cap_pct": max(REV5B_DSTOP_PCT * 1.5, REV_SL_CAP_PCT),
    "risk_usdt": float(os.environ.get("REV3_NOTIONAL_USDT", 75)) * REV5B_DSTOP_PCT,
    "leverage": int(os.environ.get("REV3_LEVERAGE", 3)),
    "max_concurrent": int(os.environ.get("REV3_MAX_CONCURRENT", 60)),
    "max_margin": float(os.environ.get("REV3_MAX_MARGIN_USDT", 200)),
    "cooldown_s": int(os.environ.get("REV3_COOLDOWN_SECONDS", 24 * 3600)),
    "hold_seconds": int(os.environ.get("REV3_HOLD_SECONDS", 45 * 24 * 3600)),
    "max_symbols": int(os.environ.get("REV3_MAX_SYMBOLS", 600)),
    "open": rev3_open_trades, "pending": rev3_pending, "last_fire": rev3_last_fire,
}


# ============================================================================
# T7 - RELATIVE-STRENGTH PAIR (leader LONG + laggard SHORT), RALLY-GATED
#
# Every other engine in this bot scores a coin against ITSELF - its own range
# position, its own ATR, its own return. T7 is the first that scores it against BTC:
#     RS = coin's 4h return  -  BTC's 4h return
# and then ranks every liquid coin cross-sectionally on that number each scan.
#
# WHY IT EXISTS: he sent 15+ consecutive T4 losses (REZ, ILV, SAGA, GOAT, ARPA), all
# individual coin pumps in an alt-rally that T4 shorted and that then ran another
# 10-25%. The bot had no engine that BUYS strength. This is that engine.
#
# ⭐ THE HORIZON IS THE WHOLE DISCOVERY - 4 HOURS, NOT 24. Same config, only the
# lookback changes:  4h +24 bps/$42wk | 24h +10/$17 | 3d +2/$3 | 7d -2/-$3.
# Leadership rotates within hours; a 24h or 7d lookback is already stale.
#
# MEASURED (Binance bull 2024-01..2025-07, 404 coins, 82wk, 20bps, $75 notional):
#   LONG  RS4h top 5% + BTC 4h DOWN   27.9 tr/wk  win 60.5%  +163 bps  TRAIN +177 / TEST +144  DD -$230
#   SHORT RS4h bottom 2% + ATR%>=1.2% 20.2 tr/wk  win 72.2%   +86 bps  TRAIN  +94 / TEST  +77  DD -$160
# Controls both legs: side-flip a clean mirror (-120 long / -23 short), coin holdout
# near-identical in both halves (+86/+90 and +85/+87), top-3 concentration 9% and 5%
# across ~399 coins, both still positive at 50bps.
#
# ⚠️ THE BTC-DOWN FILTER ON THE LONG LEG IS COUNTER-INTUITIVE AND LOAD-BEARING.
# A coin rising while BTC falls is genuinely, idiosyncratically strong. When BTC is
# rising everything rises and "who is leading" carries no information - measured:
# BTC-4h-UP gives win 49.2%, +16 bps, TEST -4, i.e. it breaks. Adding this filter
# halves the trade count but buys +6 points of win, ~2x bps and half the drawdown.
# Do NOT "improve" it by removing the filter to get more trades.
# Also tested on the long leg and REJECTED: stacking 1h RS on 4h RS (marginal, DD
# unchanged); volume-expansion confirmation (volx>=1.5/2/3 drops win to 52/50/48%
# and kills TEST); requiring the coin above its own daily EMA40 (83% already are).
#
# ⚠️ THE GATE IS MANDATORY. Both legs run ONLY while revl_gate_open() is True.
# On bear data the laggard short gives +4.8 bps, win 50.9%, TEST -17, 2/8 months,
# negative at 50bps, top-3 = 52% of PnL - it falls apart completely. Mechanism: in a
# rally money rotates OUT of laggards INTO leaders; in a bear everything falls
# together so relative weakness carries no information.
# The same gate stands T4 down (see rev4_check_signal), which is what stops T7-SHORT
# and a "T4 rally mode" opening the same coin twice - they are the same signal.
#
# ⚠️ LIMITS to repeat whenever quoting this: bull dataset ONLY (the bear sample never
# opens the gate, so no second-regime confirmation exists or can exist from this
# data); both legs are effectively zero at 100bps; negative weeks are 32-52% even in
# these tightened versions - judge by the month, not the week.
#
# SIZING: at $75 notional the pair is ~+$51/wk with ~-$390 combined drawdown, which
# needs about a $2,000 account under his -30% rule. At a $200 account the notional
# must come down to roughly $10 (long) and $53 (short) - see REV7L/REV7S_NOTIONAL.
# ============================================================================
REV7_ENGINE_ENABLED   = os.environ.get("REV7_ENGINE_ENABLED", "1") == "1"
REV7_RS_BARS          = int(os.environ.get("REV7_RS_BARS", 16))        # 16 x 15m = 4h
REV7_LONG_PCT         = float(os.environ.get("REV7_LONG_PCT", 0.05))   # top 5% by RS
REV7_SHORT_PCT        = float(os.environ.get("REV7_SHORT_PCT", 0.02))  # bottom 2% by RS
REV7_SHORT_ATRP_MIN   = float(os.environ.get("REV7_SHORT_ATRP_MIN", 0.012))
REV7_BTC_DOWN_FOR_LONG = os.environ.get("REV7_BTC_DOWN_FOR_LONG", "1") == "1"
REV7_MIN_QUOTE_VOL    = float(os.environ.get("REV7_MIN_QUOTE_VOL", 2_000_000))
REV7_SCAN_SECONDS     = int(os.environ.get("REV7_SCAN_SECONDS", 900))
REV7_RANK_TTL         = int(os.environ.get("REV7_RANK_TTL", 900))

REV7L_DSTOP_PCT       = float(os.environ.get("REV7L_DSTOP_PCT", 0.20))
REV7L_TRAIL_ARM       = float(os.environ.get("REV7L_TRAIL_ARM", 0.08))
REV7L_TRAIL_GIVE      = float(os.environ.get("REV7L_TRAIL_GIVE", 0.01))
REV7L_HOLD_SECONDS    = int(os.environ.get("REV7L_HOLD_SECONDS", 24 * 3600))
REV7L_NOTIONAL_USDT   = float(os.environ.get("REV7L_NOTIONAL_USDT", 10))
REV7L_LEVERAGE        = int(os.environ.get("REV7L_LEVERAGE", 3))       # 20% stop needs <=4x
REV7L_MAX_CONCURRENT  = int(os.environ.get("REV7L_MAX_CONCURRENT", 30))

REV7S_DSTOP_PCT       = float(os.environ.get("REV7S_DSTOP_PCT", 0.08))
REV7S_TRAIL_ARM       = float(os.environ.get("REV7S_TRAIL_ARM", 0.03))
REV7S_TRAIL_GIVE      = float(os.environ.get("REV7S_TRAIL_GIVE", 0.005))
REV7S_HOLD_SECONDS    = int(os.environ.get("REV7S_HOLD_SECONDS", 6 * 3600))
REV7S_NOTIONAL_USDT   = float(os.environ.get("REV7S_NOTIONAL_USDT", 50))
REV7S_LEVERAGE        = int(os.environ.get("REV7S_LEVERAGE", 5))       # 8% stop
REV7S_MAX_CONCURRENT  = int(os.environ.get("REV7S_MAX_CONCURRENT", 20))

rev7l_open_trades = {}; rev7l_pending = {}; rev7l_last_fire = {}
rev7s_open_trades = {}; rev7s_pending = {}; rev7s_last_fire = {}
rev7l_auto_enabled = AUTO_RESUME_ON_START
rev7s_auto_enabled = AUTO_RESUME_ON_START

# The cross-sectional ranking is rebuilt once per REV7_RANK_TTL and shared by both
# legs. Storing the CUTOFF values (not the symbol list) keeps it O(1) per symbol and
# means a symbol that was not in the ranking sample simply does not trade this cycle.
_rev7_rank = {"ts": 0, "long_cut": None, "short_cut": None, "btc_down": None, "n": 0}


def _rev7_rs(symbol, bars=None):
    """coin 4h return minus BTC 4h return, from CLOSED 15m bars. None if unavailable."""
    bars = bars or REV7_RS_BARS
    try:
        c = get_candles(symbol, limit=bars + 2 + REV_CANDLE_BUFFER, interval="15m")
        if not c:
            return None
        t = _bar_ms(c[-1])
        if t and (t % 900000) != 0:
            c = c[:-1]
        closes = [cl(x) for x in c if cl(x) > 0]
        if len(closes) < bars + 1:
            return None
        coin = closes[-1] / closes[-1 - bars] - 1.0
        b = _rev7_btc_ret(bars)
        if b is None:
            return None
        return coin - b
    except Exception:
        return None


_rev7_btc = {"ts": 0, "ret": None, "bars": 0}


def _rev7_btc_ret(bars):
    """BTC's own 4h return, cached briefly so 400 symbols don't refetch it."""
    now = time.time()
    if now - _rev7_btc["ts"] < 120 and _rev7_btc["bars"] == bars:
        return _rev7_btc["ret"]
    try:
        c = get_candles("BTC-USDT", limit=bars + 2 + REV_CANDLE_BUFFER, interval="15m")
        if not c:
            return None
        t = _bar_ms(c[-1])
        if t and (t % 900000) != 0:
            c = c[:-1]
        closes = [cl(x) for x in c if cl(x) > 0]
        if len(closes) < bars + 1:
            return None
        r = closes[-1] / closes[-1 - bars] - 1.0
        _rev7_btc.update({"ts": now, "ret": r, "bars": bars})
        return r
    except Exception as e:
        print(f"[T7 BTC] {e}")
        return None


def rev7_refresh_ranking():
    """Rebuild the cross-sectional RS cutoffs. Cheap: one pass over the liquid set."""
    now = time.time()
    if now - _rev7_rank["ts"] < REV7_RANK_TTL:
        return
    _rev7_rank["ts"] = now
    try:
        syms = get_liquid_symbols(get_futures_symbols(), min_quote_vol=REV7_MIN_QUOTE_VOL,
                                 max_n=REV_MAX_SYMBOLS,
                                 exclude_top_n=REV_EXCLUDE_TOP_N)
        vals = []
        for sym in syms:
            v = _rev7_rs(sym)
            if v is not None:
                vals.append(v)
        if len(vals) < 40:
            # too thin to rank - blank the cutoffs so neither leg fires this cycle
            _rev7_rank.update({"long_cut": None, "short_cut": None, "n": len(vals)})
            print(f"[T7 RANK] only {len(vals)} symbols priced - standing down")
            return
        vals.sort()
        n = len(vals)
        _rev7_rank["short_cut"] = vals[max(0, int(n * REV7_SHORT_PCT) - 1)]
        _rev7_rank["long_cut"] = vals[min(n - 1, int(n * (1.0 - REV7_LONG_PCT)))]
        _rev7_rank["n"] = n
        b = _rev7_btc_ret(REV7_RS_BARS)
        _rev7_rank["btc_down"] = (b is not None and b <= 0)
        print(f"[T7 RANK] n={n} long_cut={_rev7_rank['long_cut']:+.4f} "
              f"short_cut={_rev7_rank['short_cut']:+.4f} btc_down={_rev7_rank['btc_down']}")
    except Exception as e:
        _rev7_rank.update({"long_cut": None, "short_cut": None})
        print(f"[T7 RANK] failed, standing down: {e}")


def _rev7_common(symbol, eng):
    """Shared gate for both legs. Returns the coin's RS, or None to skip."""
    if not revl_gate_open():
        return None
    rev7_refresh_ranking()
    if _rev7_rank["long_cut"] is None or _rev7_rank["short_cut"] is None:
        return None
    return _rev7_rs(symbol)


T7DD_RISK_USDT = float(os.environ.get("T7DD_RISK_USDT", 6.0))    # 2026-09-29 Tier A: edge needs ~60 slots, so small risk
T7DD_MAX_CONC  = int(os.environ.get("T7DD_MAX_CONCURRENT", 60))
T7A_BTC4H_MAX  = float(os.environ.get("T7A_BTC4H_MAX", -0.02))     # BTC 4h return must be <= -2%
T7A_POS_MAX    = float(os.environ.get("T7A_POS_MAX", 0.02))
T7A_MV_ATR     = float(os.environ.get("T7A_MV_ATR", 12.0))
T7A_ATRP_MIN   = float(os.environ.get("T7A_ATRP_MIN", 0.006))
T7A_MIN_QV24   = float(os.environ.get("T7A_MIN_QV24", 2_000_000))
T7A_SL_ATR     = float(os.environ.get("T7A_SL_ATR", 5.0))
T7A_TP_R       = float(os.environ.get("T7A_TP_R", 2.0))      # 2026-10-02: RR 1:2
T7A_SL_CAP     = float(os.environ.get("T7A_SL_CAP", 0.15))          # liquidation-safe at 5x
T7DD_LEVERAGE  = int(os.environ.get("T7DD_LEVERAGE", 5))
T7DD_ATRP_MIN  = float(os.environ.get("T7DD_ATRP_MIN", 0.012))


_t7a_btc = {"bar": None, "r4": None}

def _t7a_btc4h(bar):
    if _t7a_btc["bar"] != bar:
        b = _closed_15m("BTC-USDT", 30)
        r4 = None
        if b and len(b) >= 17 and cl(b[-17]) > 0:
            r4 = cl(b[-1]) / cl(b[-17]) - 1.0
        _t7a_btc["bar"], _t7a_btc["r4"] = bar, r4
    return _t7a_btc["r4"]


def rev7l_check_signal(symbol, btc_ret, eng):
    """2026-09-29 T7 LONG = TIER A CRASH-BOUNCE (replaces the deep-dip confirm entry,
    which measured win 45-48% / negative on BingX through the live-code harness).
    Buy the coin sitting at its 24h low after a >=12 ATR fall, ONLY while BTC is down
    >=2% over 4h (market-wide dump). Stop 5xATR, TP 0.75R (resting LIMIT), 48h.
    Validated through the harness on Binance bear, BingX and Binance bull (2024-25):
    win 67-75%, TRAIN/TEST positive on all three, positive at 100bps."""
    c = _closed_15m(symbol, 130)
    if c is None or len(c) < 110:
        return None
    px = cl(c[-1])
    if px <= 0:
        return None
    r4 = _t7a_btc4h(int(c[-1]["time"]))
    if r4 is None or r4 > T7A_BTC4H_MAX:
        return None
    w = c[-97:]
    hi_, lo_ = max(h(x) for x in w), min(l(x) for x in w)
    if hi_ <= lo_ or (px - lo_) / (hi_ - lo_) > T7A_POS_MAX:
        return None
    atrs = atr_series([h(x) for x in c], [l(x) for x in c], [cl(x) for x in c], REV_ATR_LEN)
    if not atrs or not atrs[-1] or atrs[-1] <= 0:
        return None
    a = atrs[-1]
    if a / px < T7A_ATRP_MIN:
        return None
    if (cl(c[-97]) - px) / a < T7A_MV_ATR:
        return None
    if sum(cl(x) * v(x) for x in c[-96:]) < T7A_MIN_QV24:
        return None
    sl = px - T7A_SL_ATR * a
    if sl <= 0 or (px - sl) / px > T7A_SL_CAP:
        return None
    tp = px + T7A_TP_R * (px - sl)
    print(f"[T7 LONG/A] {symbol} BUY btc4h={r4*100:+.2f}% mv={(cl(c[-97]) - px) / a:.1f}ATR sl={round(sl, 8)} tp={round(tp, 8)}")
    return ("BUY", px, sl, tp)


def _rev7l_deepdip_OLD(symbol, btc_ret, eng):
    """T7 LONG = deep-dip (2026-09-23, cell B): previous closed bar in the bottom 1% of its
    96-bar range, latest closed bar closes above that bar's high, ATR% >= 1.2%.
    Stop 8xATR, trail arm +8% / give 1%, time-stop 4 days. No regime gate."""
    hit = l_check_signal(symbol, use_cooldown=False, atrp_min=T7DD_ATRP_MIN)
    if hit is None:
        return None
    px, a, pos = hit
    sl = px - 8.0 * a
    if sl <= 0:
        return None
    print(f"[T7 LONG/DD] {symbol} BUY pos96={pos:.4f} atr%={a / px * 100:.2f} sl={round(sl, 8)}")
    return ("BUY", px, sl, px * 1.60)    # far TP; trail/timer are the real exits


def rev7s_check_signal(symbol, btc_ret, eng):
    """T7 SHORT - sell the relative-strength laggards in a rally."""
    rs = _rev7_common(symbol, eng)
    if rs is None or rs > _rev7_rank["short_cut"]:
        return None
    need = 40 + REV_CANDLE_BUFFER
    candles = get_candles(symbol, limit=need, interval="15m")
    if not candles:
        return None
    t = _bar_ms(candles[-1])
    if t and (t % 900000) != 0:
        candles = candles[:-1]
    if len(candles) < 20:
        return None
    px = cl(candles[-1])
    if px <= 0:
        return None
    atrs = atr_series(candles, REV_ATR_LEN)
    if not atrs or atrs[-1] is None or atrs[-1] <= 0:
        return None
    if (atrs[-1] / px) < REV7_SHORT_ATRP_MIN:
        return None
    sl = px * (1.0 + REV7S_DSTOP_PCT)
    tp = px * (1.0 - REV7S_DSTOP_PCT * 3.0)
    print(f"[T7 SHORT] {symbol} SELL rs4h={rs:+.4f} cut={_rev7_rank['short_cut']:+.4f} "
          f"atrp={atrs[-1]/px:.4f} close={px} sl={round(sl,8)}")
    return ("SELL", px, sl, tp)


def _rev7_desc(tag, name, fn, side, dstop, arm, give, hold, notional, lev, cap,
               open_b, pend_b, fire_b):
    return {
        "name": name, "tag": tag, "signal_fn": fn, "side_only": side,
        "ret_thr": 0.0, "vol_mult": 0.0, "vol_mult_max": 0.0,
        "atrp_max": 0.0, "atrp_min": 0.0,
        "pos_window": 0, "range_window": 0, "extreme": 0.0,
        "regime_min_btc": None, "range_regime": None,
        "cvd_filter": False, "flow_gate": False,
        "long_sl_atr": 0.0, "long_tp_r": 0.0, "short_sl_atr": 0.0, "short_tp_r": 0.0,
        "dstop_pct": dstop, "trail_arm": arm, "trail_give": give,
        "sl_cap_pct": max(dstop * 1.5, REV_SL_CAP_PCT),
        "risk_usdt": notional * dstop, "leverage": lev,
        "max_concurrent": cap,
        "max_margin": float(os.environ.get("REV7_MAX_MARGIN_USDT", 200)),
        "cooldown_s": int(os.environ.get("REV7_COOLDOWN_SECONDS", 6 * 3600)),
        "hold_seconds": hold,
        "min_quote_vol": REV7_MIN_QUOTE_VOL,
        "max_symbols": int(os.environ.get("REV7_MAX_SYMBOLS", 600)),
        "open": open_b, "pending": pend_b, "last_fire": fire_b,
    }


REV_T7L = _rev7_desc("t7l", "TIGHT 7 LONG", rev7l_check_signal, "BUY",
                     0.14, 0.08, 0.01, 4 * 24 * 3600, T7DD_RISK_USDT / 0.14, T7DD_LEVERAGE,
                     T7DD_MAX_CONC, rev7l_open_trades, rev7l_pending, rev7l_last_fire)
REV_T7L["sl_cap_pct"] = T7A_SL_CAP
REV_T7L["cooldown_s"] = 24 * 3600
REV_T7L["risk_usdt"] = T7DD_RISK_USDT
# 2026-09-29 Tier A exits: fixed TP 0.75R as a resting LIMIT, no trail, 48h time-stop.
REV_T7L["long_tp_r"] = T7A_TP_R
REV_T7L["trail_arm"] = 0.0
REV_T7L["trail_give"] = 0.0
REV_T7L["hold_seconds"] = 48 * 3600
REV_T7L["tp_limit"] = True
REV_T7S = _rev7_desc("t7s", "TIGHT 7 SHORT", rev7s_check_signal, "SELL",
                     REV7S_DSTOP_PCT, REV7S_TRAIL_ARM, REV7S_TRAIL_GIVE,
                     REV7S_HOLD_SECONDS, REV7S_NOTIONAL_USDT, REV7S_LEVERAGE,
                     REV7S_MAX_CONCURRENT, rev7s_open_trades, rev7s_pending, rev7s_last_fire)


REV_T5B = {
    "name": "TIGHT 5", "tag": "t5",
    "signal_fn": rev5b_check_signal,
    "side_only": "SELL",
    "ret_thr": 0.0, "vol_mult": 0.0, "vol_mult_max": 0.0,
    "atrp_max": 0.0, "atrp_min": 0.0,
    "pos_window": 0, "range_window": 0, "extreme": 0.0,
    "low_window": REV5B_LOW_WINDOW, "vol_window": REV5B_VOL_WINDOW,
    "calm_filter": REV5B_CALM_FILTER,
    "min_quote_vol": REV5B_MIN_QUOTE_VOL, "dd90_min": REV5B_DD90_MIN,
    "fresh_seconds": REV5B_FRESH_SECONDS,
    "dstop_pct": REV5B_DSTOP_PCT,
    "trail_arm": REV5B_TRAIL_ARM, "trail_give": REV5B_TRAIL_GIVE,
    "regime_min_btc": None, "range_regime": None,
    "cvd_filter": False, "flow_gate": False,
    "long_sl_atr": 0.0, "long_tp_r": 0.0, "short_sl_atr": 0.0, "short_tp_r": 0.0,
    "sl_cap_pct": max(REV5B_DSTOP_PCT * 1.5, REV_SL_CAP_PCT),
    # notional x dstop, same derivation as T4 - never set risk directly
    "risk_usdt": float(os.environ.get("REV5B_NOTIONAL_USDT", 75)) * REV5B_DSTOP_PCT,
    # a 30% stop must sit inside liquidation distance, so leverage must stay low
    "leverage": int(os.environ.get("REV5B_LEVERAGE", 3)),
    "max_concurrent": int(os.environ.get("REV5B_MAX_CONCURRENT", 60)),   # 2026-09-09: 20 -> 60
    "max_margin": float(os.environ.get("REV5B_MAX_MARGIN_USDT", 200)),
    "cooldown_s": int(os.environ.get("REV5B_COOLDOWN_SECONDS", 24 * 3600)),
    "hold_seconds": REV5B_HOLD_SECONDS,
    "max_symbols": int(os.environ.get("REV5B_MAX_SYMBOLS", 600)),
    "open": rev5_open_trades, "pending": rev5_pending, "last_fire": rev5_last_fire,
}


# ============================================================================
# 2026-09-17  THE REBUILT SHORT BOOK  (T3 / T5 / T7 short, plus four spares)
#
# WHY THIS EXISTS: on 2026-09-16 the account went $254 -> $54. The cause was not a bad
# signal - it was that BOTH short engines sat behind the rally gate. The gate reads daily
# EMA50/EMA200, which stayed bullish through a multi-day BTC fall, so it printed OPEN, and
# OPEN means "stand the shorts down". Shorts were silent for the whole drop while the
# ungated long engines kept buying. **Every engine in this section is UNGATED for exactly
# that reason. Do not put a market-regime gate back on T3/T5 short.**
#
# THE THREE LEVERS, measured across Binance bull (578d, BTC +162%) and Binance bear (365d),
# $100 notional, 20bps round-trip, cap 30:
#   1. WIDE ATR STOPS (5-10 x ATR). A fixed-percent stop ignores how volatile the coin is:
#      too tight on a 3% mover, pointlessly wide on a 0.5% one. This single change is what
#      revived every dead leg on both sides of the book.
#   2. DOWN-CONFIRMATION. Enter on the bar AFTER the signal, and only if that bar closes
#      BELOW the previous bar's low. Stops the engine selling into a bar already reversing.
#   3. FUNDING FILTER, NEGATIVE for shorts. Negative funding = shorts already crowded; a coin
#      still pinned at its range top in that state is being squeezed, not genuinely strong,
#      so it breaks. (The long side wants the opposite sign. Same data, mirrored.)
#
# VALIDATION (all three chosen engines): TRAIN/TEST walk-forward positive in all four halves
# with win >= 50%; side-flip (same signal taken LONG) strongly negative everywhere, which is
# the control that caught the 2026-09-08 trailing-exit fill artifact; 374-437 coins traded
# with top-3 concentration 2.6-4.4% of signals; exit mix healthy (T7 bear: SL 27.9%, TP 24.1%,
# time 48.0%, and only 6.8% of time-exits are sub-1% "wins", so the win rate is real).
#
#   T3 short  10-day-low break,  10 x ATR stop, TP 1R, hold 48h
#             bull 44.9 tr/wk 53.5% +$35.48 | bear 70.6 tr/wk 52.9% +$34.11
#   T5 short  30-day-low break,   8 x ATR stop, TP 1R, hold 4d
#             bull 21.4 tr/wk 59.4% +$33.55 | bear 33.9 tr/wk 54.8% +$27.34
#   T7 short  bottom 10% RS + funding<0 + ATR%>=1.2%, 8 x ATR, TP 1R, hold 4d
#             bull 19.1 tr/wk 53.8% +$2.21  | bear 48.4 tr/wk 60.0% +$81.95
#
# T7 IS BEAR-ONLY AND IS GATED TO BTC < DAILY EMA200. Its bull half is fragile: only 173
# coins trade and the top-3 coins produce 187% of bull PnL, i.e. everything else is negative.
# Eight parameter combinations were tried to fix the bull side and none gave healthy
# concentration. This is the one gate in the section and it is a SLOW gate (200-day EMA),
# not the fast rally gate that caused the blow-up.
#
# SIZING: risk_usdt is dollars-at-risk per trade, and the framework derives qty as
# risk_usdt / |entry - sl|. Because the stop is ATR-based the dollar risk stays constant
# while position size adapts to volatility. At $200 account and 3% risk that is $6/trade,
# with cap 7 per engine (~$189 peak margin for all three). He chose 3% over 5% because all
# three legs are SHORT and therefore correlated - a sharp rally pressures all 21 positions
# at once. At 3%, five losses in a row costs 15% of the account; at 5% it would be 25%.
#
# THE FOUR SPARES (T1S/T2S/T4S/T6S) are all walk-forward clean but DISABLED by default.
# They are pump-shorts, which makes them bear specialists: in bull a coin that reaches its
# range top tends to stay there, so they fire 0.9-5.3 times a week and earn $0.26-2.80.
# They are off only because they earn $2-14/wk for the same margin that T3/T5/T7 turn into
# $27-82. Turn them on with the env vars when the account grows - no push needed.
#   ~$400 -> REV_T2S_ENABLED=1   (bear +$12.44/wk, win 61.4%, and a genuinely different
#                                 signal from T3/T5's breakdowns, so it adds diversification)
#   ~$600 -> REV_T4S_ENABLED=1   (bear +$14.31/wk, win 64.6%)
#   ~$800 -> REV_T1S_ENABLED=1, REV_T6S_ENABLED=1
# Raise risk only AFTER live results have been checked against these backtest numbers.
# ============================================================================
SHORT_RISK_USDT       = float(os.environ.get("SHORT_RISK_USDT", 6.0))    # 3% of a $200 account
SHORT_MAX_CONCURRENT  = int(os.environ.get("SHORT_MAX_CONCURRENT", 7))
SHORT_LEVERAGE        = int(os.environ.get("SHORT_LEVERAGE", 5))         # stops sit 10-16% away
SHORT_MIN_QUOTE_VOL   = float(os.environ.get("SHORT_MIN_QUOTE_VOL", 2_000_000))
SHORT_ATRP_MIN        = float(os.environ.get("SHORT_ATRP_MIN", 0.006))
SHORT_MAX_MARGIN      = float(os.environ.get("SHORT_MAX_MARGIN_USDT", 70))

_funding_cache = {}          # symbol -> (ts, rate)
FUNDING_TTL = 1800.0


def get_funding_rate(symbol):
    """Latest funding rate for a symbol, cached 30 min. None when unavailable.

    Callers must treat None as 'filter cannot be evaluated' and SKIP the trade rather than
    assume a sign - an unread funding rate is not evidence of negative funding."""
    now = time.time()
    hit = _funding_cache.get(symbol)
    if hit and (now - hit[0]) < FUNDING_TTL:
        return hit[1]
    try:
        url = BASE_URL + "/openApi/swap/v2/quote/premiumIndex"
        r = requests.get(url, params={"symbol": symbol}, timeout=8).json()
        d = r.get("data")
        if isinstance(d, list):
            d = d[0] if d else None
        rate = float(d.get("lastFundingRate")) if d and d.get("lastFundingRate") is not None else None
    except Exception:
        rate = None
    _funding_cache[symbol] = (now, rate)
    return rate


_settled_fund_cache = {}

def get_last_settled_funding(symbol):
    """2026-10-02: last SETTLED funding (rate, fundingTime ms) from BingX funding history.
    Cached 10 min. Returns (None, None) when unavailable - callers must SKIP the trade."""
    now = time.time()
    hit = _settled_fund_cache.get(symbol)
    if hit and (now - hit[0]) < 600:
        return hit[1], hit[2]
    rate, ftime = None, None
    try:
        url = BASE_URL + "/openApi/swap/v2/quote/fundingRate"
        r = requests.get(url, params={"symbol": symbol, "limit": 3}, timeout=8).json()
        d = r.get("data") or []
        if isinstance(d, dict):
            d = [d]
        best = None
        for x in d:
            ft = int(x.get("fundingTime") or 0)
            if ft and ft <= now * 1000 and (best is None or ft > best[1]):
                best = (float(x.get("fundingRate")), ft)
        if best:
            rate, ftime = best
    except Exception as e:
        print(f"[FS] funding history failed for {symbol}: {e}")
    _settled_fund_cache[symbol] = (now, rate, ftime)
    return rate, ftime


FS_FR_MAX     = float(os.environ.get("FS_FR_MAX", -0.0003))   # last settled funding <= -0.03%
FS_R24_MIN    = float(os.environ.get("FS_R24_MIN", 0.05))
FS_R24_MAX    = float(os.environ.get("FS_R24_MAX", 0.30))
FS_POS_MAX    = float(os.environ.get("FS_POS_MAX", 0.99))     # not at a 6h/12h/24h top
FS_MIN_QV24   = float(os.environ.get("FS_MIN_QV24", 2_000_000))
FS_ATRP_MIN   = float(os.environ.get("FS_ATRP_MIN", 0.006))
FS_SL_ATR     = float(os.environ.get("FS_SL_ATR", 10.0))
FS_SL_CAP     = float(os.environ.get("FS_SL_CAP", 0.25))
FS_TP_R       = float(os.environ.get("FS_TP_R", 2.0))         # RR 1:2
FS_FIRE_WINDOW_S = int(os.environ.get("FS_FIRE_WINDOW_S", 3600))   # only in the hour after a settlement


# 2026-10-04 BULL-OFF GATE for the Funding Squeeze short. New entries only when BOTH:
#   BTC daily close is below its close 180 days earlier, AND BTC's 50-day EMA is falling
#   (today's EMA below the EMA 3 days ago). Uses completed daily bars only.
#   Backtest ($6 risk, 50bps + 30bps slip, TP 2R, 96h): Binance bear 22.0/wk win 61.0% +$10.35/wk,
#   BingX 11.5/wk win 67.4% +$10.23/wk, bull 2024-25 0.2/wk (engine idle, -$0.34/wk).
#   Off: FS_REGIME_GATE=0.
FS_REGIME_GATE = os.environ.get("FS_REGIME_GATE", "1") == "1"
_fs_gate_cache = {"ts": 0.0, "ok": None, "info": ""}


def fs_regime_allows():
    now = time.time()
    if now - _fs_gate_cache["ts"] < 3600 and _fs_gate_cache["ok"] is not None:
        return _fs_gate_cache["ok"]
    ok, info = False, "unavailable"
    try:
        d = get_candles("BTC-USDT", limit=200, interval="1d")
        if d:
            t = _bar_ms(d[-1])
            if t and (t % 86400000) != 0:
                d = d[:-1]          # drop the still-forming day
        cls = [cl(x) for x in d] if d else []
        if len(cls) >= 185:
            ret180 = cls[-1] / cls[-181] - 1.0
            k = 2.0 / 51.0
            e = cls[0]; ema = []
            for x in cls:
                e = x * k + e * (1 - k); ema.append(e)
            slope_down = ema[-1] < ema[-4]
            ok = (ret180 < 0) and slope_down
            info = f"BTC 180d {ret180*100:+.1f}% | EMA50 {'falling' if slope_down else 'rising'}"
        else:
            info = f"only {len(cls)} daily bars"
    except Exception as e:
        info = f"error {e}"
    if _fs_gate_cache["ok"] is None or ok != _fs_gate_cache["ok"]:
        msg = f"[FS GATE] {'OPEN' if ok else 'CLOSED'} - {info}"
        print(msg)
        try:
            send_tg("T2 SHORT (Funding Squeeze) regime gate " + ("OPEN" if ok else "CLOSED") + "\n" + info)
        except Exception:
            pass
    _fs_gate_cache.update(ts=now, ok=ok, info=info)
    return ok


def fs_check_signal(symbol, btc_ret, eng):
    """2026-10-02 T2 SHORT = FUNDING SQUEEZE SHORT. Shorts are paying heavy funding
    (last settled rate <= -0.03%) yet the coin is up 5-30% in 24h and not at a 6h/12h/24h
    extreme: a squeeze that usually fades. Evaluated only in the hour after a funding
    settlement (the backtest decided at settlement). SL 10xATR (skip if > 25%), TP 2R.
    Backtest at $6 risk, 50bps, TP 2R: BingX 29/wk win 66% +$29.7/wk; Binance bear
    34/wk 59% +$18.4; bull 2024-25 12/wk 52% -$1.3. No overlap with T1/T4/T6 pump shorts."""
    if FS_REGIME_GATE and not fs_regime_allows():
        return None
    c = _closed_15m(symbol, 130)
    if c is None or len(c) < 110:
        return None
    px = cl(c[-1])
    if px <= 0:
        return None
    rate, ftime = get_last_settled_funding(symbol)
    if rate is None or rate > FS_FR_MAX:
        return None
    bar_close_ms = int(c[-1]["time"]) + 900000
    if bar_close_ms - ftime > FS_FIRE_WINDOW_S * 1000 or bar_close_ms < ftime:
        return None
    r24 = px / cl(c[-97]) - 1.0
    if not (FS_R24_MIN < r24 < FS_R24_MAX):
        return None
    for win in (25, 49, 97):
        w = c[-win:]
        hi_, lo_ = max(h(x) for x in w), min(l(x) for x in w)
        if hi_ > lo_ and (px - lo_) / (hi_ - lo_) >= FS_POS_MAX:
            return None
    if sum(cl(x) * v(x) for x in c[-96:]) < FS_MIN_QV24:
        return None
    atrs = atr_series([h(x) for x in c], [l(x) for x in c], [cl(x) for x in c], REV_ATR_LEN)
    if not atrs or not atrs[-1] or atrs[-1] <= 0:
        return None
    a = atrs[-1]
    if a / px < FS_ATRP_MIN:
        return None
    sl = px + FS_SL_ATR * a
    if (sl - px) / px > FS_SL_CAP:
        return None
    tp = px - FS_TP_R * (sl - px)
    print(f"[T2 SHORT/FS] {symbol} SELL fr={rate*100:.3f}% r24={r24*100:+.1f}% sl={round(sl, 8)} tp={round(tp, 8)}")
    return ("SELL", px, sl, tp)


def _short_entry_setup(symbol, katr, atrp_min=None, need_confirm=True):
    """Shared 15m entry mechanics for every engine in this section.

    Returns (px, atr) or None. Applies the ATR% floor and, when asked, the
    down-confirmation rule: this bar's close must be BELOW the previous bar's low.
    The last candle is dropped unless it is a completed 15m bar."""
    candles = get_candles(symbol, limit=60 + REV_CANDLE_BUFFER, interval="15m")
    if not candles:
        return None
    t = _bar_ms(candles[-1])
    if t and (t % 900000) != 0:
        candles = candles[:-1]
    if len(candles) < 30:
        return None
    px = cl(candles[-1])
    if px <= 0:
        return None
    if need_confirm:
        prev_low = l(candles[-2])
        if not (prev_low > 0 and px < prev_low):
            return None
    atrs = atr_series([h(c) for c in candles], [l(c) for c in candles],
                      [cl(c) for c in candles], REV_ATR_LEN)
    if not atrs or atrs[-1] is None or atrs[-1] <= 0:
        return None
    a = atrs[-1]
    floor_ = SHORT_ATRP_MIN if atrp_min is None else atrp_min
    if (a / px) < floor_:
        return None
    width = katr * a / px
    # the backtest discarded any setup whose stop was wider than 30% or tighter than 1%
    if width > 0.30 or width < 0.01:
        return None
    return (px, a)


def _prior_low_over_days(symbol, days):
    """Lowest low of the previous `days` days, EXCLUDING the current 4h bar.

    4h bars are used rather than 15m because BingX caps a klines request at 1,440 bars:
    1,440 x 15m is only ~15 days, but 1,440 x 4h is ~240. The minimum is identical either
    way - a 4h low IS the minimum of its sixteen 15m lows."""
    need = days * 6 + 2
    candles = get_candles(symbol, limit=min(need + REV_CANDLE_BUFFER, 1400), interval="4h")
    if not candles or len(candles) < need:
        return None
    lows = [l(c) for c in candles[-(days * 6 + 1):-1]]
    lows = [x for x in lows if x and x > 0]
    if len(lows) < days * 4:
        return None
    return min(lows)


def _lowbreak_short(symbol, eng, days, katr):
    """T3/T5 shared body: 15m close breaking below the N-day low, ATR stop, TP 1R."""
    setup = _short_entry_setup(symbol, katr, need_confirm=False)
    if setup is None:
        return None
    px, a = setup
    prior = _prior_low_over_days(symbol, days)
    if prior is None or px >= prior:
        return None
    R = katr * a
    sl = px + R
    tp = px - R                                  # TP 1R; the fill path re-derives it exactly
    print(f"[{eng['name']}] {symbol} SELL {days}d-low break close={px} prior_low={round(prior, 8)} "
          f"atr={round(a, 8)} sl={round(sl, 8)} tp={round(tp, 8)}")
    return ("SELL", px, sl, tp)


def rev3s_check_signal(symbol, btc_ret, eng):
    """T3 SHORT - 10-day-low breakdown. No regime gate, by design."""
    return _lowbreak_short(symbol, eng, T3S_LOW_DAYS, T3S_KATR)


def rev5s_check_signal(symbol, btc_ret, eng):
    """T5 SHORT - 30-day-low breakdown. No regime gate, by design."""
    return _lowbreak_short(symbol, eng, T5S_LOW_DAYS, T5S_KATR)


def _btc_below_ema200_daily():
    """Slow bear gate for T7 short. True when BTC's last daily close is under its 200-day EMA.
    Unreadable -> False, i.e. T7 stays OFF rather than trading blind."""
    try:
        closes = _revl_btc_daily_closes()
        if not closes or len(closes) < 60:
            return False
        return closes[-1] < _revl_ema(closes[-200:], 200)
    except Exception as e:
        print(f"[T7S GATE] BTC daily series unreadable, staying off: {e}")
        return False


def rev7s_new_check_signal(symbol, btc_ret, eng):
    """T7 SHORT - short the relative-strength laggards, bear regimes only.

    Bull half was measured fragile (top-3 coins = 187% of bull PnL), so the slow EMA200 gate
    is deliberate here even though the rest of this section is ungated."""
    if T7S_BEAR_ONLY and not _btc_below_ema200_daily():
        return None
    rev7_refresh_ranking()
    if _rev7_rank.get("short_cut") is None:
        return None
    rs = _rev7_rs(symbol)
    if rs is None or rs > _rev7_rank["short_cut"]:
        return None
    f = get_funding_rate(symbol)
    if f is None or f >= 0:
        return None
    setup = _short_entry_setup(symbol, T7S_KATR, atrp_min=T7S_ATRP_MIN)
    if setup is None:
        return None
    px, a = setup
    R = T7S_KATR * a
    print(f"[TIGHT 7 SHORT] {symbol} SELL rs={rs:+.4f} cut={_rev7_rank['short_cut']:+.4f} "
          f"funding={f:+.5f} close={px} sl={round(px + R, 8)}")
    return ("SELL", px, round(px + R, 10), round(px - R, 10))


def _pump_short(symbol, eng):
    """Shared body for the four SPARE engines: coin pinned at the top of its own range,
    negative funding, then a confirmed down-close. Disabled by default - see the header."""
    win = eng["_pos_win"]
    candles = get_candles(symbol, limit=win + 40 + REV_CANDLE_BUFFER, interval="15m")
    if not candles:
        return None
    t = _bar_ms(candles[-1])
    if t and (t % 900000) != 0:
        candles = candles[:-1]
    if len(candles) < win + 5:
        return None
    seg = candles[-(win + 1):-1]                 # the window BEFORE the confirmation bar
    hi_ = max(h(c) for c in seg)
    lo_ = min(l(c) for c in seg)
    ref = cl(candles[-2])
    if hi_ <= lo_ or ref <= 0:
        return None
    pos = (ref - lo_) / (hi_ - lo_)
    if pos < eng["_pos_thr"]:
        return None
    if eng["_need_funding"]:
        f = get_funding_rate(symbol)
        if f is None or f >= eng["_funding_max"]:
            return None
    setup = _short_entry_setup(symbol, eng["_katr"], atrp_min=eng["_atrp_min"])
    if setup is None:
        return None
    px, a = setup
    R = eng["_katr"] * a
    print(f"[{eng['name']}] {symbol} SELL pos{win}={pos:.4f} close={px} sl={round(px + R, 8)}")
    return ("SELL", px, round(px + R, 10), round(px - R, 10))


def _short_desc(tag, name, fn, katr, hold_s, enabled, extra=None):
    """One descriptor shape for every engine in this section.

    short_tp_r = 1.0 makes the fill path place the exchange TP exactly 1R from the REAL
    ATR stop (it computes risk = sl - fill), which is what keeps a variable-width stop and
    a 1R target consistent. dstop_pct is only a representative width for the margin and
    sl-cap maths - the true stop always comes from the signal."""
    d = {
        "name": name, "tag": tag, "signal_fn": fn, "side_only": "SELL",
        "ret_thr": 0.0, "vol_mult": 0.0, "vol_mult_max": 0.0,
        "atrp_max": 0.0, "atrp_min": 0.0,
        "pos_window": 0, "range_window": 0, "extreme": 0.0,
        "regime_min_btc": None, "range_regime": None,
        "cvd_filter": False, "flow_gate": False,
        "long_sl_atr": 0.0, "long_tp_r": 0.0, "short_sl_atr": 0.0, "short_tp_r": 1.0,
        "dstop_pct": 0.15, "trail_arm": 0.0, "trail_give": 0.0,
        "sl_cap_pct": 0.35,
        "risk_usdt": SHORT_RISK_USDT,
        "leverage": SHORT_LEVERAGE,
        "max_concurrent": SHORT_MAX_CONCURRENT if enabled else 0,
        "max_margin": SHORT_MAX_MARGIN,
        "cooldown_s": int(os.environ.get("SHORT_COOLDOWN_SECONDS", 24 * 3600)),
        "hold_seconds": hold_s,
        "min_quote_vol": SHORT_MIN_QUOTE_VOL,
        "max_symbols": int(os.environ.get("SHORT_MAX_SYMBOLS", 600)),
        "_enabled": enabled, "_katr": katr,
    }
    if extra:
        d.update(extra)
    return d


T3S_LOW_DAYS = int(os.environ.get("T3S_LOW_DAYS", 10))
T3S_KATR     = float(os.environ.get("T3S_KATR", 10.0))
T3S_HOLD     = int(os.environ.get("T3S_HOLD_SECONDS", 48 * 3600))
T5S_LOW_DAYS = int(os.environ.get("T5S_LOW_DAYS", 30))
T5S_KATR     = float(os.environ.get("T5S_KATR", 8.0))
T5S_HOLD     = int(os.environ.get("T5S_HOLD_SECONDS", 4 * 24 * 3600))
T7S_KATR     = float(os.environ.get("T7S_KATR", 8.0))
T7S_HOLD     = int(os.environ.get("T7S_HOLD_SECONDS", 4 * 24 * 3600))
T7S_ATRP_MIN = float(os.environ.get("T7S_ATRP_MIN", 0.012))
T7S_BEAR_ONLY = os.environ.get("T7S_BEAR_ONLY", "0") == "1"   # 2026-10-02: gate removed (better in all samples)


# ---------------------------------------------------------------------------
# WIRE-UP. The three chosen engines REPLACE what used to sit in the T3 / T5 / T7-short
# slots, keeping the same tags, books and /t3_ /t5_ /t7_ commands so nothing downstream
# changes. What changed is the logic: 15m bars instead of daily, ATR stops instead of a
# fixed 30%, and NO regime gate on T3/T5.
# ---------------------------------------------------------------------------
REV_T3 = _short_desc("t3", "TIGHT 3", rev3s_check_signal, T3S_KATR, T3S_HOLD, True,
                     extra={"open": rev3_open_trades, "pending": rev3_pending,
                            "last_fire": rev3_last_fire})
REV_T5B = _short_desc("t5", "TIGHT 5", rev5s_check_signal, T5S_KATR, T5S_HOLD, True,
                      extra={"open": rev5_open_trades, "pending": rev5_pending,
                             "last_fire": rev5_last_fire})
REV_T7S = _short_desc("t7s", "TIGHT 7 SHORT", rev7s_new_check_signal, T7S_KATR, T7S_HOLD, True,
                      extra={"open": rev7s_open_trades, "pending": rev7s_pending,
                             "last_fire": rev7s_last_fire,
                             "atrp_min_note": T7S_ATRP_MIN})
REV_T7S["short_tp_r"] = float(os.environ.get("T7S_TP_R", 2.0))   # 2026-10-02: RR 1:2
REV_T7S["tp_limit"] = True

# ---------------------------------------------------------------------------
# THE FOUR SPARES. Coded now, OFF now. Each needs its own books so that turning one on
# later is a pure env change with no code push. max_concurrent is forced to 0 while
# disabled, which is belt-and-braces on top of the loop guard.
# ---------------------------------------------------------------------------
t1s_open_trades, t1s_pending, t1s_last_fire = {}, {}, {}
t2s_open_trades, t2s_pending, t2s_last_fire = {}, {}, {}
t4s_open_trades, t4s_pending, t4s_last_fire = {}, {}, {}
t6s_open_trades, t6s_pending, t6s_last_fire = {}, {}, {}

REV_T1S_ENABLED = os.environ.get("REV_T1S_ENABLED", "0") == "1"
REV_T2S_ENABLED = os.environ.get("REV_T2S_ENABLED", "0") == "1"
REV_T4S_ENABLED = os.environ.get("REV_T4S_ENABLED", "0") == "1"
REV_T6S_ENABLED = os.environ.get("REV_T6S_ENABLED", "0") == "1"


def rev_t1s_signal(symbol, btc_ret, eng): return _pump_short(symbol, eng)
def rev_t2s_signal(symbol, btc_ret, eng): return _pump_short(symbol, eng)
def rev_t4s_signal(symbol, btc_ret, eng): return _pump_short(symbol, eng)
def rev_t6s_signal(symbol, btc_ret, eng): return _pump_short(symbol, eng)


# T1S  pos96>=0.99 + ATR%>=1.2%, no funding filter, 5xATR, 48h
#      bear 13.6 tr/wk 55.2% +$7.12 | bull 5.3 tr/wk 53.5% +$0.51
REV_T1S = _short_desc("t1s", "SHORT SPARE 1", rev_t1s_signal, 5.0, 48 * 3600, REV_T1S_ENABLED,
                      extra={"open": t1s_open_trades, "pending": t1s_pending,
                             "last_fire": t1s_last_fire,
                             "_pos_win": 96, "_pos_thr": 0.99, "_need_funding": False,
                             "_funding_max": 0.0, "_atrp_min": 0.012})
# T2S  pos96>=0.98 + funding<0, 8xATR, 4d
#      bear 9.8 tr/wk 61.4% +$12.44 | bull 2.7 tr/wk 53.1% +$1.91   <- turn on first
REV_T2S = _short_desc("t2s", "SHORT SPARE 2", rev_t2s_signal, 8.0, 4 * 24 * 3600, REV_T2S_ENABLED,
                      extra={"open": t2s_open_trades, "pending": t2s_pending,
                             "last_fire": t2s_last_fire,
                             "_pos_win": 96, "_pos_thr": 0.98, "_need_funding": True,
                             "_funding_max": 0.0, "_atrp_min": 0.006})
# T4S  pos48>=0.97 + ATR%>=1.2% + funding<-0.01%, 8xATR, 4d
#      bear 6.7 tr/wk 64.6% +$14.31 | bull 0.9 tr/wk 50.0% +$0.26
REV_T4S = _short_desc("t4s", "SHORT SPARE 4", rev_t4s_signal, 8.0, 4 * 24 * 3600, REV_T4S_ENABLED,
                      extra={"open": t4s_open_trades, "pending": t4s_pending,
                             "last_fire": t4s_last_fire,
                             "_pos_win": 48, "_pos_thr": 0.97, "_need_funding": True,
                             "_funding_max": -0.0001, "_atrp_min": 0.012})
# T6S  pos48>=0.98 + ATR%>=1.2% + funding<0, 8xATR, 4d
#      bear 3.5 tr/wk 64.3% +$7.80 | bull 0.9 tr/wk 65.3% +$2.80
REV_T6S = _short_desc("t6s", "SHORT SPARE 6", rev_t6s_signal, 8.0, 4 * 24 * 3600, REV_T6S_ENABLED,
                      extra={"open": t6s_open_trades, "pending": t6s_pending,
                             "last_fire": t6s_last_fire,
                             "_pos_win": 48, "_pos_thr": 0.98, "_need_funding": True,
                             "_funding_max": 0.0, "_atrp_min": 0.012})

SHORT_SPARES = [REV_T1S, REV_T2S, REV_T4S, REV_T6S]
SHORT_SCAN_SECONDS = int(os.environ.get("SHORT_SCAN_SECONDS", 300))


def short_spare_loop(eng):
    """One loop per spare. Exits immediately unless its env flag is set."""
    if not eng.get("_enabled"):
        print(f"[REV] {eng['name']} disabled - loop idle (set its *_ENABLED=1 to run)")
        return
    _rev_engine_loop(eng, lambda: True, SHORT_SCAN_SECONDS)


# ============================================================================
# 2026-09-20  ENGINE L — SIGNAL-ONLY (2026-09-19/20 decision, see [[t7-relative-strength]])
#
# L is the OLD relative-strength engine (leader long, top 5% RS4h + BTC-4h-down, rally
# gate). Faisal trades manually on another platform off this bot's signals, so L now
# places NO exchange order at all - it only sends a Telegram message. He wants EVERY
# signal, uncapped, and will pick which ones to take himself ("shob diba. ame bachbo").
# ~150 signals/week uncapped at win ~48% (BEFORE he filters) vs ~10/week at win 57% if
# capped at 3 - that trade-off is his to make by eye, not this code's to make for him.
#
# A third Telegram channel, separate from the trade and journal channels he already has.
# L_TG_TOKEN / L_TG_CHAT_ID fall back to the existing signal channel if either is unset,
# so this is safe to deploy before he finishes setting the new bot up.
# ============================================================================
L_TG_TOKEN = os.environ.get("L_TG_TOKEN") or TG_TOKEN
L_TG_CHAT_ID = os.environ.get("L_TG_CHAT_ID") or "1035800369"   # Faisal's DM with @fazzsignal_bot
L_SCAN_SECONDS = int(os.environ.get("L_SCAN_SECONDS", 300))
L_COOLDOWN_SECONDS = int(os.environ.get("L_COOLDOWN_SECONDS", 24 * 3600))   # dedup 24h per coin
L_POS_MAX = float(os.environ.get("L_POS_MAX", 0.01))       # close in bottom 1% of 96-bar range
L_ATRP_MIN = float(os.environ.get("L_ATRP_MIN", 0.012))    # ATR% >= 1.2%
L_KATR = float(os.environ.get("L_KATR", 8.0))              # reference stop 8 x ATR
L_TRAIL_ARM = float(os.environ.get("L_TRAIL_ARM", 0.08))
L_TRAIL_GIVE = float(os.environ.get("L_TRAIL_GIVE", 0.01))
L_HOLD_SECONDS = int(os.environ.get("L_HOLD_SECONDS", 4 * 24 * 3600))

l_signal_log = {}
l_paper_book = {}
l_paper_closed = []
_L_AUTO = os.environ.get("L_AUTO_START", "1") == "1"   # signals survive a restart
l_auto_enabled = _L_AUTO
l2_auto_enabled = _L_AUTO
smcs_auto_enabled = _L_AUTO
SMCS_ALERT_S = int(os.environ.get("SMCS_ALERT_SECONDS", 4 * 3600))
_smcs_alerted = {}


def send_l_signal(msg):
    """L's own Telegram destination. No orders anywhere in L - message only."""
    try:
        requests.post(f"https://api.telegram.org/bot{L_TG_TOKEN}/sendMessage",
                      json={"chat_id": L_TG_CHAT_ID, "text": msg}, timeout=10)
    except Exception as e:
        print(f"[L] telegram send failed: {e}")


def l_check_signal(symbol, use_cooldown=True, candles=None, atrp_min=None):
    """2026-09-20 L = DEEP-DIP signal (his spec): the PREVIOUS closed 15m bar sits in the
    bottom 1% of its own 96-bar range, the LATEST closed bar closes above that bar's high
    (confirmation - never buy the falling bar), and ATR% >= 1.2%. Returns (px, atr, pos)
    or None. Places no order."""
    if use_cooldown and time.time() - l_signal_log.get(symbol, 0) < L_COOLDOWN_SECONDS:
        return None
    if candles is None:
        candles = get_candles(symbol, limit=130 + REV_CANDLE_BUFFER, interval="15m")
    if not candles:
        return None
    t = _bar_ms(candles[-1])
    if t and (t % 900000) != 0:
        candles = candles[:-1]
    if len(candles) < 100:
        return None
    sig, conf = candles[-2], candles[-1]
    win = candles[-97:-1]                     # 96 bars ending at the signal bar
    hi_ = max(h(c) for c in win); lo_ = min(l(c) for c in win)
    if hi_ <= lo_:
        return None
    pos = (cl(sig) - lo_) / (hi_ - lo_)
    if pos > L_POS_MAX:
        return None
    px = cl(conf)
    if px <= 0 or px <= h(sig):
        return None
    atrs = atr_series([h(c) for c in candles], [l(c) for c in candles],
                      [cl(c) for c in candles], REV_ATR_LEN)
    if not atrs or not atrs[-1] or atrs[-1] <= 0:
        return None
    a = atrs[-1]
    if a / px < (L_ATRP_MIN if atrp_min is None else atrp_min):
        return None
    return (px, a, pos)


def _closed_15m(symbol, n=130):
    """Fetch once, drop the still-forming bar (same convention as every engine here)."""
    c = get_candles(symbol, limit=n + REV_CANDLE_BUFFER, interval="15m")
    if not c:
        return None
    t = _bar_ms(c[-1])
    if t and (t % 900000) != 0:
        c = c[:-1]
    return c


def _atr14(c):
    trs = [max(h(c[j]) - l(c[j]), abs(h(c[j]) - cl(c[j - 1])), abs(l(c[j]) - cl(c[j - 1])))
           for j in range(len(c) - 14, len(c))]
    return sum(trs) / 14.0


def l2_check_signal(symbol, c):
    """L2 rally-momentum long, SIGNAL ONLY. Bear-off via revl_gate_open()."""
    if not revl_gate_open() or c is None or len(c) < 35:
        return None
    if sum(cl(x) * v(x) for x in c[-96:]) < L2_MIN_QV:
        return None
    c0, px = cl(c[-17]), cl(c[-1])
    if c0 <= 0:
        return None
    bar, r, atr = int(c[-1]["time"]), px / c0 - 1.0, _atr14(c)
    prev = _l2_note(bar, r)
    if prev is None or atr <= 0:
        return None
    br = sum(1 for z in prev if z > 0) / len(prev)
    thr = prev[min(len(prev) - 1, int(len(prev) * (1.0 - L2_TOP_PCT)))]
    b = _l2_btc_ret(bar)
    if b is None or b <= L2_BTC_MIN or br <= L2_BREADTH or r < thr:
        return None
    sl = px - L2_SL_ATR * atr
    if sl <= 0 or time.time() - _l2_alerted.get(symbol, 0) < L2_ALERT_S:
        return None
    _l2_alerted[symbol] = time.time()
    return px, sl, px + L2_TP_R * (px - sl), r, b, br


def smcs_check_signal(symbol, c):
    """SMC SHORT, SIGNAL ONLY: coin up >= 20% in 24h sweeps its 48-bar high by >= 0.7 ATR,
    closes back below it on a red bar with body >= 1x the 20-bar average, ATR% >= 2%.
    Stop 10xATR, TP 0.75R, 24h. Validated bull+bear 2026-09-23 (win 71-79%)."""
    if c is None or len(c) < 110:
        return None
    k = c[-1]; px = cl(k)
    if px <= 0 or px >= o(k):
        return None
    hi48 = max(h(x) for x in c[-49:-1])
    atr = _atr14(c)
    if atr <= 0 or atr / px < 0.02 or h(k) < hi48 + 0.7 * atr or px >= hi48:
        return None
    bavg = sum(abs(cl(x) - o(x)) for x in c[-21:-1]) / 20.0
    if abs(px - o(k)) < bavg:
        return None
    r24 = px / cl(c[-97]) - 1.0
    if r24 < 0.20 or sum(cl(x) * v(x) for x in c[-96:]) < 1_000_000:
        return None
    if time.time() - _smcs_alerted.get(symbol, 0) < SMCS_ALERT_S:
        return None
    _smcs_alerted[symbol] = time.time()
    sl = px + 10 * atr
    return px, sl, px - 0.75 * (sl - px), r24


def l_scan_once():
    if not (l_auto_enabled or l2_auto_enabled or smcs_auto_enabled):
        return
    try:
        syms = get_futures_symbols() or []
    except Exception as e:
        print(f"[L] symbol list unavailable: {e}")
        return
    for sym in syms:
        try:
            c = _closed_15m(sym)
            if l2_auto_enabled:
                x = l2_check_signal(sym, c)
                if x:
                    px2, sl2, tp2, r2, b2, br2 = x
                    send_l_signal(f"[L2 SIGNAL] {sym} LONG\nEntry: {px2}\nStop ({L2_SL_ATR:.0f}xATR): "
                                  f"{round(sl2, 8)}  ({(px2 - sl2) / px2 * 100:.1f}% away)\n"
                                  f"TP ({L2_TP_R:.1f}R): {round(tp2, 8)}\nHold: 24h\n"
                                  f"4h: {r2 * 100:+.1f}% | BTC 4h: {b2 * 100:+.1f}% | breadth: {br2 * 100:.0f}%\n"
                                  f"(signal only - no order placed)")
            if smcs_auto_enabled:
                x = smcs_check_signal(sym, c)
                if x:
                    px3, sl3, tp3, r3 = x
                    send_l_signal(f"[SMC SHORT SIGNAL] {sym} SHORT\nEntry: {px3}\nStop (10xATR): "
                                  f"{round(sl3, 8)}  ({(sl3 - px3) / px3 * 100:.1f}% away)\n"
                                  f"TP (0.75R): {round(tp3, 8)}\nHold: 24h\n24h move: {r3 * 100:+.1f}%\n"
                                  f"(signal only - no order placed)")
            hit = l_check_signal(sym, candles=c) if (l_auto_enabled and c) else None
        except Exception as e:
            print(f"[L] {sym} check failed: {e}")
            continue
        if hit is None:
            continue
        px, a, pos = hit
        l_signal_log[sym] = time.time()
        sl = px - L_KATR * a
        msg = (f"[L1 SIGNAL] {sym} LONG\n"
               f"Entry: {px}\n"
               f"Stop ({L_KATR:.0f}xATR): {round(sl, 8)}  ({(px - sl) / px * 100:.1f}% away)\n"
               f"Trail: arm +{L_TRAIL_ARM*100:.0f}% / give {L_TRAIL_GIVE*100:.0f}%\n"
               f"Time stop: {L_HOLD_SECONDS // 86400}d\n"
               f"Dip depth pos96: {pos:.4f}\n"
               f"ATR%: {a / px * 100:.2f}%\n"
               f"(signal only - no order placed)")
        print(f"[L] {sym} signal sent pos={pos:.4f}")
        send_l_signal(msg)
        l_paper_book[sym] = {"entry": px, "sl": sl, "peak": px, "armed": False, "ts": time.time()}
        time.sleep(0.1)


def l_track_paper():
    """Advances the paper book on the same trail/stop logic as the retired live L
    engine, purely for /l_status out-of-sample comparison against the backtest. No
    orders, no margin, no exchange calls beyond a price read."""
    if not l_paper_book:
        return
    for sym in list(l_paper_book.keys()):
        t = l_paper_book[sym]
        try:
            px = get_last_price(sym)
        except Exception:
            continue
        if not px or px <= 0:
            continue
        if px <= t["sl"]:
            pnl_pct = (px - t["entry"]) / t["entry"]
            l_paper_closed.append({"symbol": sym, "result": "SL", "pnl_pct": pnl_pct})
            del l_paper_book[sym]
            continue
        t["peak"] = max(t["peak"], px)
        if not t["armed"] and t["peak"] >= t["entry"] * (1 + L_TRAIL_ARM):
            t["armed"] = True
        if t["armed"] and px <= t["peak"] * (1 - L_TRAIL_GIVE):
            pnl_pct = (px - t["entry"]) / t["entry"]
            l_paper_closed.append({"symbol": sym, "result": "trail", "pnl_pct": pnl_pct})
            del l_paper_book[sym]
            continue
        if time.time() - t["ts"] >= L_HOLD_SECONDS:
            pnl_pct = (px - t["entry"]) / t["entry"]
            l_paper_closed.append({"symbol": sym, "result": "time", "pnl_pct": pnl_pct})
            del l_paper_book[sym]


def l_loop():
    print("[L] signal-only engine loop starting")
    while True:
        try:
            l_scan_once()
            l_track_paper()
        except Exception as e:
            print(f"[L] loop error: {e}")
        time.sleep(L_SCAN_SECONDS)


def l_status_text():
    closed = l_paper_closed[-200:]
    n = len(closed)
    if n == 0:
        return (f"L (signal-only)\n"
                f"Status: {'ON' if l_auto_enabled else 'OFF'}\n"
                f"Open paper signals: {len(l_paper_book)}\n"
                f"Closed: 0 (no data yet)")
    wins = sum(1 for c in closed if c["pnl_pct"] > 0)
    win_pct = wins / n * 100
    avg_pct = sum(c["pnl_pct"] for c in closed) / n * 100
    return (f"L (signal-only)\n"
            f"Status: {'ON' if l_auto_enabled else 'OFF'}\n"
            f"Open paper signals: {len(l_paper_book)}\n"
            f"Closed (last {n}): win {win_pct:.1f}%  avg {avg_pct:+.2f}% per signal\n"
            f"(paper only - no real orders, no real margin)")




# ============================================================================
# LONG LEGS for T3 / T4 / T5 / T6 (2026-09-07). All four run on DAILY bars built
# from 15m klines, all four share one exit shape, and all four share two ideas that
# were the only things to survive testing on both halves of the data.
#
# WHY THESE EXIST: every engine in this bot was SHORT and every one was mean-reversion.
# On a shallow dip they all entered together and on the pump back they all lost
# together - that is how the account went $400 -> $80. These are the long side.
#
# THE BENCHMARK THAT EXPLAINS THE DESIGN: over Jan2024-Jul2025, BTC was +162% while
# the equal-weighted alt universe was **-37%**. Alts fell as a class during a BTC bull.
# So a long with no selection is fighting a falling asset class - which is why ~23 long
# families died and why every survivor below selects hard on a QUIET BASE.
#
# SHARED EXIT (measured better than fixed TP and better than any time-close):
#   hard stop -30%; once more than TRAIL_ARM in profit, trail TRAIL_GIVE from the peak.
#   T6 additionally caps a winner at +100% - see its note.
# SHARED GATE: entries are only taken while the market-wide long gate is open
#   (BTC above EMA50 and EMA50 above EMA200, AND >50% of coins above their own EMA50).
#   Measured on the long portfolio: win 47.2% -> 61.0%, maxDD -26.0% -> -5.6%,
#   TEST -95 -> +371. Loosening breadth below 50% collapses it (at 40%: TEST +6,
#   maxDD doubles). The gate is only open ~23% of days - that is expected, not a bug;
#   the shorts run the other 77%.
#
# PER-ENGINE, all Binance daily 2024-01..2025-07, 30bps, per-trade basis:
#   T4L  "L-E v2"  quiet base -> 3 consecutive higher closes -> above EMA20
#        54.2 tr/wk, win 59.0%, +2,832 bps, TRAIN +3,529 / TEST +2,134,
#        holdout +2,142/+3,509, top-3 23% over 273 coins, still +2,742 at 120bps.
#        THE STRONGEST LONG FOUND. Load-bearing filter is the base-range < 30%:
#        loosen it and TEST goes negative in every grid cell.
#   T5L  "N2"  quiet base + volume >= 2x + green close + above EMA20
#        9.0 tr/wk, win 59.4%, +2,519 bps, TRAIN +3,760 / TEST +1,283.
#   T6L  "V4"  beta vs BTC < 0.9 + quiet base + above EMA50, winner capped at +100%
#        27.7 tr/wk, win 73.8%, +3,207 bps, TRAIN +4,642 / TEST +1,773, top-3 48%.
#        The +100% cap is what fixed it: uncapped it was TRAIN +8,034 / TEST +1,727
#        with 62% of PnL in three coins. Capping cut TRAIN 42% and RAISED TEST.
#   T3L  "30d-high break" + volume >= 2x + calm + 60d run-up < 25%
#        2.8 tr/wk, win 50.3%, +1,564 bps, TRAIN +1,583 / TEST +1,546.
#        The volume filter is MANDATORY here - without it TEST collapses in all
#        12 SL/trail cells. n=173 is small; this is the weakest of the four.
#
# HONEST LIMITS, repeat them whenever quoting the numbers above:
#   - Those are PER-TRADE. In portfolio form with a real cap the whole long book is
#     ~3.6 tr/wk, win 64.4%, +1.53%/wk at 1x with maxDD -6.3%. The per-trade figures
#     assume concurrency that cannot actually be held.
#   - Binance daily only. No BingX confirmation, and BingX lists a different coin set.
#   - DO NOT RETRY: 4H versions of these (6-7 tr/wk, TRAIN ~0); cross-sectional
#     momentum (90 configs, 3% positive); EMA pullbacks, EMA200 reclaim, RS-vs-BTC
#     flip, higher-low structure, capitulation reversal - all TEST-negative.
# ============================================================================
REVL_DSTOP_PCT        = float(os.environ.get("REVL_DSTOP_PCT", 0.30))
REVL_MIN_QUOTE_VOL    = float(os.environ.get("REVL_MIN_QUOTE_VOL", 5_000_000))
REVL_FRESH_SECONDS    = int(os.environ.get("REVL_FRESH_SECONDS", 6 * 3600))
REVL_BREADTH_MIN      = float(os.environ.get("REVL_BREADTH_MIN", 0.50))
REVL_GATE_TTL         = int(os.environ.get("REVL_GATE_TTL", 3600))
REVL_BREADTH_WARM_N   = int(os.environ.get("REVL_BREADTH_WARM_N", 45))   # coins sampled to warm the breadth deque
REVL_BREADTH_BARS     = int(os.environ.get("REVL_BREADTH_BARS", 400))    # 4h bars per coin (~66 days); BingX caps a request at 1440

# ---- 2026-09-09 shared long trail. CORRECTS the 21d/12% shipped on 2026-09-08, which was
# picked WITHOUT a concurrency cap in the sim and is TRAIN-NEGATIVE once the cap is applied.
# Portfolio form, Binance daily 2024-01..2025-07 (404 coins), 30bps, trend-gated,
# liquidity-ranked, all four legs sharing one slot pool:
#   shipped 09-08  cap 20 / hold 21d / arm+trail 12% -> 2.9 tr/wk +103 bps win 53.4% TRAIN -184 / TEST +395
#   NEW            cap 100 / hold 90d / arm 15% / trail 20% -> 6.5 tr/wk +385 bps win 61.1% TRAIN +166 / TEST +616
# THE LEVER NOBODY HAD TOUCHED: arm and give-back were always the SAME number. Arming at
# 15% while still giving back 20% lifts the win rate - the trail protects sooner without
# cutting the runners any tighter.
REVL_TRAIL_ARM      = float(os.environ.get("REVL_TRAIL_ARM", 0.15))
REVL_TRAIL_GIVE     = float(os.environ.get("REVL_TRAIL_GIVE", 0.20))

# market-wide long gate, recomputed at most once an hour
_revl_gate = {"open": False, "state": "UNKNOWN", "reason": "not evaluated yet",
               "ts": 0, "breadth": None, "btc_up": None}
# rolling cross-sectional samples, filled by the coins these engines already scan
_revl_above_ema50 = deque(maxlen=400)


def _revl_note_breadth(above):
    _revl_above_ema50.append(1 if above else 0)


def _revl_ema(vals, span):
    k = 2.0 / (span + 1.0); e = vals[0]
    for x in vals[1:]:
        e = x * k + e * (1 - k)
    return e


def _revl_daily_from_4h(candles):
    """Collapse 4h bars to one close per UTC day. 15m cannot serve this job: BingX
    caps a klines request at 1,440 bars, which is only ~15 days of 15m but ~240 days
    of 4h - and the EMA50 breadth test needs 60 daily closes."""
    daily = {}
    for x in candles or []:
        t = _bar_ms(x); p = cl(x)
        if t and p > 0:
            daily[t // 86400000] = p
    return [daily[k] for k in sorted(daily)]


def _revl_warm_breadth():
    """Fill the breadth sample from the gate itself.

    2026-09-15 - THE DEADLOCK THIS EXISTS TO BREAK. The sample used to be fed only
    from _revl_common(), which returns early when the gate is not open. So: gate shut
    -> long engines never scan -> sample never fills -> gate shut. Once closed for ANY
    reason (and it starts closed after every restart, since the deque is in memory) it
    could never reopen, whatever the market did.

    2026-09-15 SECOND PASS - the first version of this asked for 5,952 15m bars per
    coin. BingX caps a klines request at 1,440, so every single call errored, nothing
    was sampled ("breadth sample 0/40 after warm-up" on his /status) and 80 consecutive
    errors tripped the exchange's 109429 rate-limit backoff. Now: 4h bars, a request
    size that is actually legal, a small coin count, and a hard stop if the API is
    already backed off.
    """
    if api_backoff_active():
        print("[LONG GATE] breadth warm-up skipped - API backoff active")
        return 0
    try:
        syms = get_futures_symbols() or []
    except Exception as e:
        print(f"[LONG GATE] breadth warm-up could not list symbols: {e}")
        return 0
    n = errs = 0
    # 2026-10-06: BingX now lists non-crypto perps first (NC... forex/commodities, short
    # histories). They used to count as errors, 5 of them stopped the warm-up, the gate
    # sat at UNKNOWN after every restart and ALL long engines stood down. Skip them, do
    # not count "too little history" as an error, and look past the first 45 symbols.
    tried = 0
    for sym in syms:
        if len(_revl_above_ema50) >= 60 or tried >= REVL_BREADTH_WARM_N * 4:
            break
        if str(sym).startswith("NC"):
            continue
        if errs >= 5 or api_backoff_active():
            print(f"[LONG GATE] breadth warm-up stopped early after {errs} errors")
            break
        tried += 1
        try:
            candles = get_candles(sym, limit=REVL_BREADTH_BARS, interval="4h")
            if not candles:
                errs += 1
                continue
            cls = _revl_daily_from_4h(candles)
            if len(cls) < 60:
                continue                     # young coin: not an error, just not usable
            _revl_note_breadth(cls[-1] > _revl_ema(cls[-60:], 50))
            n += 1
        except Exception:
            errs += 1
            continue
        time.sleep(0.15)
    print(f"[LONG GATE] breadth warm-up sampled {n} coins ({errs} errors), "
          f"deque now {len(_revl_above_ema50)}")
    return n


def _revl_btc_daily_closes():
    """Daily BTC closes for the EMA50/EMA200 test, with a fallback.

    interval="1d" is asked for first. If it comes back thin - which is what the two
    silent gate failures looked like - the series is rebuilt from 4h bars, the same
    trick _revl_daily_series already uses with 15m. Returns [] if neither works, and
    the caller then reports UNKNOWN rather than pretending the answer is "no rally".
    """
    try:
        c = get_candles("BTC-USDT", limit=480, interval="1d") or []
        closes = [cl(x) for x in c if cl(x) > 0]
        if len(closes) >= 210:
            return closes
        print(f"[LONG GATE] daily BTC klines thin ({len(closes)}), falling back to 4h")
    except Exception as e:
        print(f"[LONG GATE] daily BTC fetch failed ({e}), falling back to 4h")
    try:
        c = get_candles("BTC-USDT", limit=1440, interval="4h") or []
        return _revl_daily_from_4h(c)
    except Exception as e:
        print(f"[LONG GATE] 4h BTC fallback failed: {e}")
        return []


def revl_gate_state():
    """Three-state market gate: "OPEN" / "SHUT" / "UNKNOWN".

    2026-09-15 FIX. This used to return a bare bool, and False meant BOTH "no rally"
    and "could not read the market". That single value was consumed in opposite
    directions:
        * long book and the RS pair trade only when True  -> they went idle
        * T4 stands down only when True                   -> it traded flat out
    So an unreadable gate gave the worst possible pairing - every long engine asleep
    while the range-extreme short ran unchecked through a rally. Splitting UNKNOWN
    out of SHUT is the fix; UNKNOWN now means nobody trades.

    OPEN    = BTC above daily EMA50, EMA50 above EMA200, AND breadth > REVL_BREADTH_MIN
    SHUT    = that test was evaluated and came out false (a real non-rally reading)
    UNKNOWN = it could not be evaluated (BTC series unavailable, breadth not warm)
    Every UNKNOWN path logs its reason; two of the three used to be silent.
    """
    now = time.time()
    if now - _revl_gate["ts"] < REVL_GATE_TTL:
        return _revl_gate["state"]
    _revl_gate["ts"] = now

    def _set(state, reason=""):
        _revl_gate["state"] = state
        _revl_gate["open"] = (state == "OPEN")
        _revl_gate["reason"] = reason
        if state == "UNKNOWN":
            print(f"[LONG GATE] UNKNOWN - {reason} (T4 and T7 both stand down)")
        else:
            print(f"[LONG GATE] {state} - {reason}")
        return state

    closes = _revl_btc_daily_closes()
    if len(closes) < 210:
        return _set("UNKNOWN", f"BTC daily series thin: {len(closes)}/210")
    try:
        e50 = _revl_ema(closes[-210:], 50); e200 = _revl_ema(closes[-210:], 200)
        btc_up = closes[-1] > e50 and e50 > e200
    except Exception as e:
        return _set("UNKNOWN", f"BTC ema failed: {e}")

    if len(_revl_above_ema50) < 40:
        _revl_warm_breadth()
    if len(_revl_above_ema50) < 40:
        _revl_gate["btc_up"] = btc_up
        return _set("UNKNOWN", f"breadth sample {len(_revl_above_ema50)}/40 after warm-up")

    br = sum(_revl_above_ema50) / len(_revl_above_ema50)
    _revl_gate["breadth"] = br
    _revl_gate["btc_up"] = btc_up
    if btc_up and br > REVL_BREADTH_MIN:
        return _set("OPEN", f"btc_up=1 breadth={br:.2f}")
    return _set("SHUT", f"btc_up={int(btc_up)} breadth={br:.2f}")


def revl_gate_open():
    """True ONLY on a confirmed rally. UNKNOWN is not a rally."""
    return revl_gate_state() == "OPEN"


def revl_gate_shut():
    """True ONLY on a confirmed non-rally. UNKNOWN is NOT shut, so anything that
    keys off this stands down instead of guessing the market is falling."""
    return revl_gate_state() == "SHUT"


def _revl_daily_series(symbol, eng, need_days):
    """Closed daily bars for a symbol as (highs, lows, closes, qvols, last_close_ms)."""
    # 2026-09-29 BUGFIX: this asked for min(need_days*96+96, 1400) 15m bars = ~14 days,
    # but T3L/T6L need 70 daily bars, so len(cls) < need_days on every call and both
    # engines could NEVER fire. Daily bars are now built from 4h candles (6 per day,
    # only complete days), which fits inside BingX's 1,440-bar request cap.
    lim = min(need_days * 6 + 24, 1400)
    candles = get_candles(symbol, limit=lim, interval="4h")
    if not candles:
        _rev_log_thin(symbol, eng, 0, need_days * 6)
        return None
    now_ms = time.time() * 1000.0
    days = {}
    for x in candles:
        t = _bar_ms(x)
        if not t or t % 14400000 != 0 or t + 14400000 > now_ms:
            continue                      # skip the still-forming 4h bar
        days.setdefault(t // 86400000, []).append(x)
    hs, ls, cs, qs = [], [], [], []
    last_close = 0
    for k in sorted(days):
        grp = sorted(days[k], key=_bar_ms)
        if len(grp) < 6:
            continue                      # partial day - never read as closed
        hs.append(max(h(x) for x in grp)); ls.append(min(l(x) for x in grp))
        cs.append(cl(grp[-1])); qs.append(sum(cl(x) * v(x) for x in grp))
        last_close = (k + 1) * 86400000
    if len(cs) < 5:
        _rev_log_thin(symbol, eng, len(cs), need_days)
        return None
    return (hs, ls, cs, qs, last_close)


def _revl_common(symbol, eng, need_days):
    """Shared preamble: gate, daily bars, freshness, liquidity, breadth sample.

    Returns (highs, lows, closes, qvols, i, q7) or None.
    """
    if not revl_gate_open():
        return None
    d = _revl_daily_series(symbol, eng, need_days)
    if d is None:
        return None
    hi, lo, cls, qv, last_close = d
    if len(cls) < need_days:
        return None
    if last_close:
        age = time.time() - (last_close / 1000.0)
        if age < 0 or age > eng.get("fresh_seconds", REVL_FRESH_SECONDS):
            return None
    i = len(cls) - 1
    # feed the breadth sample from data already fetched
    if len(cls) >= 60:
        try:
            _revl_note_breadth(cls[i] > _revl_ema(cls[-60:], 50))
        except Exception:
            pass
    q7 = sum(qv[i - 6:i + 1]) / 7.0
    if q7 < eng.get("min_quote_vol", REVL_MIN_QUOTE_VOL):
        return None
    return hi, lo, cls, qv, i, q7


def _revl_base_range(cls, i, win=30):
    seg = cls[i - win:i]
    if not seg:
        return None
    mx, mn = max(seg), min(seg)
    return (mx / mn - 1.0) if mn > 0 else None


def _revl_pack(eng, px):
    dstop = eng.get("dstop_pct", REVL_DSTOP_PCT)
    sl = px * (1.0 - dstop)
    tp = px * (1.0 + dstop * 3.0)     # out of reach on purpose; the trail is the exit
    return ("BUY", px, sl, tp)



# ---------------- T4 LONG = L2 rally momentum (2026-09-23) ----------------
# Replaces L-E v2. Bear-off: trades only while revl_gate_open() is True.
# Entry: BTC 4h > +2%, breadth > 60%, coin in top 25% by 4h return (cross-section of the
# previous scanned bar), 24h qv >= $1M. Exit: 8xATR stop, 2R TP, 24h hold. Every signal is
# also sent to the L Telegram chat, including when the cap is full (manual trading).
REV4L_BASE_RANGE = float(os.environ.get("REV4L_BASE_RANGE", 0.30))   # unused, kept for status text
REV4L_TRAIL_ARM  = 0.0
REV4L_TRAIL_GIVE = 0.0
L2_BTC_MIN    = float(os.environ.get("L2_BTC_MIN", 0.02))
L2_BREADTH    = float(os.environ.get("L2_BREADTH", 0.60))
L2_TOP_PCT    = float(os.environ.get("L2_TOP_PCT", 0.25))
L2_SL_ATR     = float(os.environ.get("L2_SL_ATR", 8.0))
L2_TP_R       = float(os.environ.get("L2_TP_R", 2.0))
L2_RISK_USDT  = float(os.environ.get("L2_RISK_USDT", 0.6))    # ~$10 notional at a typical 8xATR stop
L2_MAX_CONC   = int(os.environ.get("L2_MAX_CONCURRENT", 25))
L2_MAX_MARGIN = float(os.environ.get("L2_MAX_MARGIN_USDT", 5))  # per trade, caps notional at $15 (3x)
L2_LEVERAGE   = int(os.environ.get("L2_LEVERAGE", 3))
L2_MIN_QV     = float(os.environ.get("L2_MIN_QUOTE_VOL", 1_000_000))
L2_ALERT_S    = int(os.environ.get("L2_ALERT_DEDUP_SECONDS", 4 * 3600))

_l2_xs = {"bar": None, "rets": [], "prev": None}
_l2_btc = {"bar": None, "ret": None}
_l2_alerted = {}


def _l2_ret4h(symbol):
    cs = get_candles(symbol, limit=40, interval="15m")
    if len(cs) < 35:
        return None
    k = cs[:-1]                      # closed bars only
    c0, c1 = cl(k[-17]), cl(k[-1])
    if c0 <= 0:
        return None
    trs = [max(h(k[j]) - l(k[j]), abs(h(k[j]) - cl(k[j - 1])), abs(l(k[j]) - cl(k[j - 1])))
           for j in range(len(k) - 14, len(k))]
    return int(k[-1]["time"]), c1 / c0 - 1.0, c1, sum(trs) / 14.0


def _l2_note(bar, r):
    if _l2_xs["bar"] != bar:
        if _l2_xs["bar"] is not None and len(_l2_xs["rets"]) >= 30:
            _l2_xs["prev"] = sorted(_l2_xs["rets"])
        _l2_xs["bar"], _l2_xs["rets"] = bar, []
    _l2_xs["rets"].append(r)
    return _l2_xs["prev"]


def _l2_btc_ret(bar):
    if _l2_btc["bar"] != bar:
        x = _l2_ret4h("BTC-USDT")
        _l2_btc["bar"], _l2_btc["ret"] = bar, (x[1] if x else None)
    return _l2_btc["ret"]


SMCL_RISK_USDT = float(os.environ.get("SMCL_RISK_USDT", 6))     # stop >= 20% -> notional <= $50
SMCL_MAX_CONC  = int(os.environ.get("SMCL_MAX_CONCURRENT", 20))
SMCL_MAX_MARGIN = float(os.environ.get("SMCL_MAX_MARGIN_USDT", 10))
SMCL_LEVERAGE  = int(os.environ.get("SMCL_LEVERAGE", 5))
SMCL_ATRP_MIN  = float(os.environ.get("SMCL_ATRP_MIN", 0.006))
SMCL_BTC4H_MAX = float(os.environ.get("SMCL_BTC4H_MAX", -0.006))
SMCL_SL_ATR    = float(os.environ.get("SMCL_SL_ATR", 6.0))
SMCL_TP_R      = float(os.environ.get("SMCL_TP_R", 2.0))     # 2026-10-02: RR 1:2


def rev4l_check_signal(symbol, btc_ret, eng):
    """T4 LONG = SMC dip-sweep LONG (2026-09-23). Coin down >= 20% in 24h sweeps its 20-bar
    low and closes back above it on a green bar with body >= 1x the 20-bar average,
    ATR% >= 2%, close below its 4h EMA200 (15m EMA800). Stop 10xATR, TP 1.5R, 24h.
    Validated bull (win 68%) and bear (win 80%) at cap 20. No regime gate."""
    c = _closed_15m(symbol)
    if c is None or len(c) < 110:
        return None
    k = c[-1]; px = cl(k)
    if px <= 0 or px <= o(k):
        return None
    lo20 = min(l(x) for x in c[-21:-1])
    if not (l(k) < lo20 < px):
        return None
    atr = _atr14(c)
    # 2026-09-29 SMC FIX (harness-measured on 3 datasets): ATR% floor 2% -> 0.6%,
    # EMA800 filter dropped, BTC 4h <= -0.6% required, stop 10 -> 6 ATR, TP 1.5 -> 0.75R.
    # The old stop/TP were never reached in 24h (83-92% of exits were time-outs).
    if atr <= 0 or atr / px < SMCL_ATRP_MIN:
        return None
    bavg = sum(abs(cl(x) - o(x)) for x in c[-21:-1]) / 20.0
    if px - o(k) < bavg or px / cl(c[-97]) - 1.0 > -0.20:
        return None
    r4 = _t7a_btc4h(int(k["time"]))
    if r4 is None or r4 > SMCL_BTC4H_MAX:
        return None
    sl = px - SMCL_SL_ATR * atr
    if sl <= 0 or (px - sl) / px > 0.18:
        return None
    print(f"[T4L/SMC] {symbol} BUY sweep lo20={lo20:.6g} r24={(px / cl(c[-97]) - 1) * 100:+.1f}% btc4h={r4*100:+.2f}% sl={sl:.6g}")
    return ("BUY", px, sl, px + SMCL_TP_R * (px - sl))


# ---------------- T5 LONG = "N2", quiet base + volume expansion ----------------
REV5L_BASE_RANGE = float(os.environ.get("REV5L_BASE_RANGE", 0.30))
REV5L_VOL_MULT   = float(os.environ.get("REV5L_VOL_MULT", 2.0))
REV5L_TRAIL_ARM  = float(os.environ.get("REV5L_TRAIL_ARM", REVL_TRAIL_ARM))
REV5L_TRAIL_GIVE = float(os.environ.get("REV5L_TRAIL_GIVE", REVL_TRAIL_GIVE))


RD_RISK_USDT = float(os.environ.get("RD_RISK_USDT", 6))
RD_MAX_CONC  = int(os.environ.get("RD_MAX_CONCURRENT", 20))
RD_LEVERAGE  = int(os.environ.get("RD_LEVERAGE", 5))
RD_POS_MAX   = float(os.environ.get("RD_POS_MAX", 0.05))
RD_BREADTH   = float(os.environ.get("RD_BREADTH", 0.60))
RD_BTC7_MIN  = float(os.environ.get("RD_BTC7_MIN", 0.03))
_rd_xs = {"bar": None, "n": 0, "up": 0, "prev": None}
_rd_btc = {"bar": None, "r7": None}


def _rd_btc7(bar):
    if _rd_btc["bar"] != bar:
        c = get_candles("BTC-USDT", limit=700, interval="15m")
        r7 = None
        if c and len(c) >= 674:
            r7 = cl(c[-2]) / cl(c[-674]) - 1.0
        _rd_btc["bar"], _rd_btc["r7"] = bar, r7
    return _rd_btc["r7"]


def rev5l_check_signal(symbol, btc_ret, eng):
    """T5 LONG = Rally Dip (2026-09-27). In a broad rally (>60% of coins up over 4h AND
    BTC up >3% over 7 days), buy a coin whose previous closed bar sat in the bottom 5% of
    its 24h range and whose latest closed bar closed above that bar's high, ATR% >= 1.2%.
    Stop 8xATR, trail arm +8% / give 1%, 4-day time-stop. Silent outside a rally."""
    c = _closed_15m(symbol, 120)
    if c is None or len(c) < 100:
        return None
    bar = int(c[-1]["time"])
    up = cl(c[-1]) > cl(c[-17])
    if _rd_xs["bar"] != bar:
        if _rd_xs["bar"] is not None and _rd_xs["n"] >= 30:
            _rd_xs["prev"] = _rd_xs["up"] / _rd_xs["n"]
        _rd_xs.update(bar=bar, n=0, up=0)
    _rd_xs["n"] += 1; _rd_xs["up"] += int(up)
    br = _rd_xs["prev"]
    if br is None or br <= RD_BREADTH:
        return None
    sig, k = c[-2], c[-1]
    w = c[-97:-1]
    hi, lo = max(h(x) for x in w), min(l(x) for x in w)
    if hi <= lo or (cl(sig) - lo) / (hi - lo) > RD_POS_MAX or cl(k) <= h(sig):
        return None
    px = cl(k); atr = _atr14(c)
    if atr <= 0 or atr / px < 0.012:
        return None
    b7 = _rd_btc7(bar)
    if b7 is None or b7 <= RD_BTC7_MIN:
        return None
    sl = px - 8.0 * atr
    if sl <= 0:
        return None
    print(f"[T5L/RALLY-DIP] {symbol} BUY breadth={br:.2f} btc7={b7 * 100:+.1f}% sl={round(sl, 8)}")
    return ("BUY", px, sl, px * 1.60)


# ---------------- T6 LONG = "V4", low-beta quiet base, winner capped ----------------
REV6L_BASE_RANGE = float(os.environ.get("REV6L_BASE_RANGE", 0.30))
REV6L_BETA_MAX   = float(os.environ.get("REV6L_BETA_MAX", 0.90))
REV6L_TRAIL_ARM  = float(os.environ.get("REV6L_TRAIL_ARM", REVL_TRAIL_ARM))
REV6L_TRAIL_GIVE = float(os.environ.get("REV6L_TRAIL_GIVE", REVL_TRAIL_GIVE))
REV6L_TP_CAP     = float(os.environ.get("REV6L_TP_CAP", 1.00))   # close a winner at +100%
_rev6l_btc = {"closes": None, "ts": 0}


def _rev6l_btc_daily():
    """BTC daily closes, cached 1h - needed for the beta calculation."""
    if time.time() - _rev6l_btc["ts"] < 3600 and _rev6l_btc["closes"]:
        return _rev6l_btc["closes"]
    try:
        c = get_candles("BTC-USDT", limit=200, interval="1d") or []
        closes = [cl(x) for x in c if cl(x) > 0]
        if len(closes) < 70:
            closes = _revl_btc_daily_closes() or []   # 2026-09-29: 4h fallback if 1d is thin
        if len(closes) >= 70:
            _rev6l_btc["closes"] = closes; _rev6l_btc["ts"] = time.time()
            return closes
    except Exception as e:
        print(f"[T6L] btc daily fetch failed: {e}")
    return None


def rev6l_check_signal(symbol, btc_ret, eng):
    """Beta vs BTC < 0.9 + quiet 30d base + above EMA50."""
    c = _revl_common(symbol, eng, 70)
    if c is None:
        return None
    hi, lo, cls, qv, i, q7 = c
    if i < 62:
        return None
    br = _revl_base_range(cls, i, 30)
    if br is None or br >= eng.get("base_range", REV6L_BASE_RANGE):
        return None
    if cls[i] <= _revl_ema(cls[-60:], 50):
        return None
    b = _rev6l_btc_daily()
    if not b or len(b) < 61:
        return None
    n = min(60, len(cls) - 1, len(b) - 1)
    cr = [cls[k] / cls[k - 1] - 1.0 for k in range(len(cls) - n, len(cls)) if cls[k - 1] > 0]
    br_ = [b[k] / b[k - 1] - 1.0 for k in range(len(b) - n, len(b)) if b[k - 1] > 0]
    m = min(len(cr), len(br_))
    if m < 40:
        return None
    cr, br_ = cr[-m:], br_[-m:]
    mb = sum(br_) / m; mc = sum(cr) / m
    var = sum((x - mb) ** 2 for x in br_) / max(1, m - 1)
    if var <= 0:
        return None
    cov = sum((cr[k] - mc) * (br_[k] - mb) for k in range(m)) / max(1, m - 1)
    beta = cov / var
    if beta >= eng.get("beta_max", REV6L_BETA_MAX):
        return None
    print(f"[T6L] {symbol} BUY beta={beta:.2f} base={br:.2f} close={cls[i]}")
    return _revl_pack(eng, cls[i])


# ---------------- T3 LONG = 30-day-high break, volume-confirmed ----------------
REV3L_VOL_MULT   = float(os.environ.get("REV3L_VOL_MULT", 2.0))
REV3L_RUN60_MAX  = float(os.environ.get("REV3L_RUN60_MAX", 0.25))
REV3L_TRAIL_ARM  = float(os.environ.get("REV3L_TRAIL_ARM", REVL_TRAIL_ARM))
REV3L_TRAIL_GIVE = float(os.environ.get("REV3L_TRAIL_GIVE", REVL_TRAIL_GIVE))


def rev3l_check_signal(symbol, btc_ret, eng):
    """First close above the 30d high, on >=2x volume, not already extended."""
    c = _revl_common(symbol, eng, 70)
    if c is None:
        return None
    hi, lo, cls, qv, i, q7 = c
    if i < 62 or q7 <= 0:
        return None
    prior_hi = max(cls[i - 30:i])
    prev_hi  = max(cls[i - 31:i - 1])
    if not (cls[i] > prior_hi and cls[i - 1] <= prev_hi):
        return None
    if qv[i] < eng.get("vol_mult_l", REV3L_VOL_MULT) * q7:
        return None
    if cls[i - 60] > 0 and (cls[i] / cls[i - 60] - 1.0) >= eng.get("run60_max", REV3L_RUN60_MAX):
        return None
    print(f"[T3L] {symbol} BUY 30d-high break vol {qv[i]/q7:.1f}x close={cls[i]}")
    return _revl_pack(eng, cls[i])



# ---- long-leg books. Separate from the short books so a slot can hold both sides
#      at once (BingX hedge mode is on, so opposite positions in one coin coexist). ----
rev3l_open_trades = {}; rev3l_pending = {}; rev3l_last_fire = {}
rev4l_open_trades = {}; rev4l_pending = {}; rev4l_last_fire = {}
rev5l_open_trades = {}; rev5l_pending = {}; rev5l_last_fire = {}
rev6l_open_trades = {}; rev6l_pending = {}; rev6l_last_fire = {}

rev3l_auto_enabled = AUTO_RESUME_ON_START
rev4l_auto_enabled = AUTO_RESUME_ON_START
rev5l_auto_enabled = AUTO_RESUME_ON_START
rev6l_auto_enabled = AUTO_RESUME_ON_START

REVL_ENGINE_ENABLED = os.environ.get("REVL_ENGINE_ENABLED", "1") == "1"
REVL_NOTIONAL_USDT  = float(os.environ.get("REVL_NOTIONAL_USDT", 75))   # legacy, no longer used for sizing
# 2026-10-04: T3L/T6L were sized as $75 notional x 30% stop = $22.5 risk ($25 margin at 3x).
# Now risk-based like every other live engine: qty = risk / stop distance.
REVL_RISK_USDT      = float(os.environ.get("REVL_RISK_USDT", 6.0))
REVL_LEVERAGE       = int(os.environ.get("REVL_LEVERAGE", 3))    # a 30% stop must sit inside liquidation
# 2026-09-09: 20 -> 100. Nearby cells, all TRAIN>0 and TEST>0: cap40/90d 3.0 tr/wk +536 bps
# win 62.9% | cap60/90d 4.3 tr/wk +519 win 61.7%. cap 200 is where it BREAKS - 11 tr/wk but
# win 43-48% and TEST negative, because the extra slots admit the weak tail. 100 is the ceiling.
# The gate opens on only ~28% of days in the bull sample and NEVER opened in the bear sample,
# so a silent long book is the gate working, not a fault.
# Revert: REVL_MAX_CONCURRENT=20 REVL_HOLD_SECONDS=1814400 REVL_TRAIL_ARM=0.12 REVL_TRAIL_GIVE=0.12
REVL_MAX_CONCURRENT = int(os.environ.get("REVL_MAX_CONCURRENT", 100))
REVL_MAX_MARGIN     = float(os.environ.get("REVL_MAX_MARGIN_USDT", 200))
REVL_SCAN_SECONDS   = int(os.environ.get("REVL_SCAN_SECONDS", 900))
REVL_COOLDOWN_S     = int(os.environ.get("REVL_COOLDOWN_SECONDS", 24 * 3600))
REVL_HOLD_SECONDS   = int(os.environ.get("REVL_HOLD_SECONDS", 90 * 24 * 3600))   # 2026-09-09: 180d -> 90d
REVL_MAX_SYMBOLS    = int(os.environ.get("REVL_MAX_SYMBOLS", 600))


def _revl_desc(tag, name, fn, books, extra):
    d = {
        "name": name, "tag": tag, "signal_fn": fn, "side_only": "BUY",
        "ret_thr": 0.0, "vol_mult": 0.0, "vol_mult_max": 0.0,
        "atrp_max": 0.0, "atrp_min": 0.0,
        "pos_window": 0, "range_window": 0, "extreme": 0.0,
        "regime_min_btc": None, "range_regime": None,
        "cvd_filter": False, "flow_gate": False,
        "long_sl_atr": 0.0, "long_tp_r": 0.0, "short_sl_atr": 0.0, "short_tp_r": 0.0,
        "min_quote_vol": REVL_MIN_QUOTE_VOL,
        "fresh_seconds": REVL_FRESH_SECONDS,
        "dstop_pct": REVL_DSTOP_PCT,
        "sl_cap_pct": max(REVL_DSTOP_PCT * 1.5, REV_SL_CAP_PCT),
        "risk_usdt": REVL_RISK_USDT,   # 2026-10-04: $6 risk, was $75 x 30% = $22.5
        "leverage": REVL_LEVERAGE,
        "max_concurrent": REVL_MAX_CONCURRENT, "max_margin": REVL_MAX_MARGIN,
        "cooldown_s": REVL_COOLDOWN_S, "hold_seconds": REVL_HOLD_SECONDS,
        "max_symbols": REVL_MAX_SYMBOLS,
        "open": books[0], "pending": books[1], "last_fire": books[2],
    }
    d.update(extra)
    return d


REV_T3L = _revl_desc("t3l", "TIGHT 3 LONG", rev3l_check_signal,
                     (rev3l_open_trades, rev3l_pending, rev3l_last_fire),
                     {"vol_mult_l": REV3L_VOL_MULT, "run60_max": REV3L_RUN60_MAX,
                      "trail_arm": REV3L_TRAIL_ARM, "trail_give": REV3L_TRAIL_GIVE})
REV_T4L = _revl_desc("t4l", "TIGHT 4 LONG", rev4l_check_signal,
                     (rev4l_open_trades, rev4l_pending, rev4l_last_fire),
                     {"trail_arm": 0.0, "trail_give": 0.0, "risk_usdt": SMCL_RISK_USDT,
                      "max_concurrent": SMCL_MAX_CONC, "max_margin": SMCL_MAX_MARGIN,
                      "leverage": SMCL_LEVERAGE, "hold_seconds": 24 * 3600,
                      "cooldown_s": 4 * 3600, "min_quote_vol": 1_000_000,
                      "exclude_top_n": 0, "sl_cap_pct": 0.18,
                      # 2026-09-29: long_tp_r was 0.0 here, so the fill path placed NO TP
                      # at all and the signal's TP was silently dropped. Now 0.75R, LIMIT.
                      "long_tp_r": SMCL_TP_R, "tp_limit": True})
REV_T4L["hold_seconds"] = 48 * 3600   # 2026-10-02: 2R target needs 48h
REV_T5L = _revl_desc("t5l", "TIGHT 5 LONG", rev5l_check_signal,
                     (rev5l_open_trades, rev5l_pending, rev5l_last_fire),
                     {"trail_arm": 0.08, "trail_give": 0.01, "risk_usdt": RD_RISK_USDT,
                      "max_concurrent": RD_MAX_CONC, "max_margin": 20, "leverage": RD_LEVERAGE,
                      "hold_seconds": 4 * 24 * 3600, "cooldown_s": 24 * 3600,
                      "min_quote_vol": 2_000_000, "exclude_top_n": 0, "sl_cap_pct": 0.45})
REV_T6L = _revl_desc("t6l", "TIGHT 6 LONG", rev6l_check_signal,
                     (rev6l_open_trades, rev6l_pending, rev6l_last_fire),
                     {"base_range": REV6L_BASE_RANGE, "beta_max": REV6L_BETA_MAX,
                      "trail_arm": REV6L_TRAIL_ARM, "trail_give": REV6L_TRAIL_GIVE,
                      "tp_cap": REV6L_TP_CAP})


def rev3l_loop():
    if not REVL_ENGINE_ENABLED:
        print("Long legs disabled at build level (REVL_ENGINE_ENABLED=0)"); return
    _rev_engine_loop(REV_T3L, lambda: rev3l_auto_enabled, REVL_SCAN_SECONDS)


def rev4l_loop():
    if not REVL_ENGINE_ENABLED: return
    _rev_engine_loop(REV_T4L, lambda: rev4l_auto_enabled, REVL_SCAN_SECONDS)


def rev5l_loop():
    # 2026-09-27: T5 LONG = Rally Dip. Runs even if the old long book is build-disabled.
    _rev_engine_loop(REV_T5L, lambda: rev5l_auto_enabled, REVL_SCAN_SECONDS)


def rev6l_loop():
    if not REVL_ENGINE_ENABLED: return
    _rev_engine_loop(REV_T6L, lambda: rev6l_auto_enabled, REVL_SCAN_SECONDS)


def rev_in_cooldown(symbol, eng):
    cd = eng.get("cooldown_s", REV_COOLDOWN_SECONDS)
    return (time.time() - eng["last_fire"].get(symbol, 0)) < cd


import threading as _threading
_rev_claim_lock = _threading.Lock()
rev_claimed = set()   # coins a rev engine is mid-placing (T1 & T2 run in parallel threads;
                      # this makes the claim atomic so both can't open the SAME coin at once,
                      # which is exactly what doubled PENDLE 2026-08-20).


def rev_try_claim(symbol):
    """Atomically reserve a coin for a rev order. Returns True if we got it, False if
    another rev engine already holds/reserved it."""
    with _rev_claim_lock:
        if (symbol in rev_claimed or symbol in all_open_symbols()
                or symbol in rev_pending or symbol in rev2_pending
                or symbol in rev4_pending or symbol in rev5_pending
                or symbol in rev6_pending or symbol in rev3_pending
                or symbol in rev7l_pending or symbol in rev7s_pending
                or symbol in rev3l_pending or symbol in rev4l_pending
                or symbol in rev5l_pending or symbol in rev6l_pending):
            return False
        rev_claimed.add(symbol)
        return True


def rev_release_claim(symbol):
    with _rev_claim_lock:
        rev_claimed.discard(symbol)


def rev_symbol_busy(symbol, eng):
    # A coin held/pending/claimed by ANY engine is off-limits (prevents T1 and T2 both grabbing it).
    return (symbol in all_open_symbols() or symbol in eng["pending"]
            or symbol in rev_pending or symbol in rev2_pending
            or symbol in rev4_pending or symbol in rev5_pending
            or symbol in rev6_pending or symbol in rev3_pending
            or symbol in rev7l_pending or symbol in rev7s_pending
            or symbol in rev3l_pending or symbol in rev4l_pending
            or symbol in rev5l_pending or symbol in rev6l_pending
            or symbol in rev_claimed)


def rev_btc_24h():
    """BTC 24h return. Used by T5's excess-drop rule. None means skip, never guess."""
    try:
        candles = get_candles("BTC-USDT", limit=96 + 5, interval="15m")
        if not candles or len(candles) < 97:
            return None
        closes = [cl(c) for c in candles]
        past = closes[-97]
        if past <= 0:
            return None
        return closes[-1] / past - 1.0
    except Exception as e:
        print(f"[REV BTC24] {e}")
        return None


def rev_btc_regime():
    """BTC 4-day return. Returns None if it can't be read (then we skip, not guess)."""
    try:
        candles = get_candles("BTC-USDT", limit=REV_BTC_WINDOW + 5, interval="15m")
        if not candles or len(candles) < REV_BTC_WINDOW + 1:
            return None
        closes = [cl(c) for c in candles]
        past, now_px = closes[-(REV_BTC_WINDOW + 1)], closes[-1]
        if past <= 0:
            return None
        return now_px / past - 1.0
    except Exception as e:
        print(f"[REV BTC] {e}")
        return None


# ---------------------------------------------------------------------------
# ORDER-FLOW GATE  (2026-08-27)
#
# WHAT IT MEASURES. Over the last hour, how much volume hit the ASK (aggressive
# buying) versus the BID (aggressive selling). BingX's public trades endpoint
# marks each print with isBuyerMaker: True means the buyer was the maker, so the
# SELLER was the aggressor. flow = (buy_vol - sell_vol) / total, in [-1, +1].
# Only the SIGN is used - coin-normalising it (z-score vs the coin's own 30d
# flow) was measured and is WORSE (+0.111 vs +0.176).
#
# WHY IT HELPS, AND WHY THE DIRECTION DIFFERS PER ENGINE.
#   T1 / T2 are REVERSION bets: we want the flow to OPPOSE the move. Price up
#     6-8% but sellers are the aggressors = the rally is being distributed into,
#     so the short is good. Flow agreeing = near-zero edge (+0.026, TRAIN -0.014).
#   T3 is a CONTINUATION bet: we want the flow to CONFIRM the break. Flow
#     opposing the break is a real loser (-0.160), not just a weak trade.
# The anti-condition failing on all three engines is why this is believed to be
# a real effect rather than a fitted one.
#
# MEASURED (Binance 12mo Aug2025-Jul2026, 220-225 coins, 20bps, flat $5,
# maker limit entry, strict sim - flow came from taker-buy volume in the klines):
#   T1  +0.057 -> +0.263 meanR | 5.7 trades/wk | +$778 | monthly 9/12
#   T2  +0.021 -> +0.169 meanR | 5.0 trades/wk | +$438 | monthly 9/12
#   T3  +0.056 -> +0.186 meanR | 4.6 trades/wk | +$222 | monthly 8/12
# SKIPPING the bad trades beat down-SIZING them ($7 good/$3 bad) on every
# engine. Do not re-introduce sizing.
#
# WINDOW IS NARROW - 1 HOUR. Measured on T1: 15m +0.058 | 30m +0.055 |
# 1h +0.147 | 2h -0.032 | 24h +0.064. Do not drift off 1h.
#
# FAIL-OPEN BY DESIGN. The backtest used Binance's complete per-bar volume; live
# we get BingX's recent-trades list, which covers a different span per coin. If
# the call fails, or the trades returned span less than FLOW_MIN_COVER_S, we
# return None and the caller TAKES the trade (today's behaviour). The gate can
# only ever remove trades it is confident about. Every fill logs the flow value
# and the seconds covered so the live good/bad split can be checked after 3-4
# weeks - if coverage is short on most coins, turn the gate off.
# ---------------------------------------------------------------------------
FLOW_WINDOW_S    = 3600     # the measured-optimal 1h window
FLOW_MIN_COVER_S = 1800     # need >=30min of real trades or we do not judge
FLOW_MIN_TRADES  = 40
FLOW_TRADE_LIMIT = 500      # BingX max per call
_flow_cache = {}            # symbol -> (unix_ts, flow, covered_seconds)


def get_flow(symbol):
    """Return (flow, covered_seconds) or (None, 0) if we cannot judge.
    Cached for one 15m bar so a scan pass costs at most one call per symbol."""
    now = time.time()
    hit = _flow_cache.get(symbol)
    if hit and now - hit[0] < 900:
        return hit[1], hit[2]
    try:
        url = BASE_URL + "/openApi/swap/v2/quote/trades"
        r = requests.get(url, params={"symbol": symbol, "limit": FLOW_TRADE_LIMIT},
                         timeout=8).json()
        data = r.get("data") or []
        if not isinstance(data, list) or len(data) < FLOW_MIN_TRADES:
            _flow_cache[symbol] = (now, None, 0)
            return None, 0
        cutoff_ms = (now - FLOW_WINDOW_S) * 1000
        buy = sell = 0.0
        oldest = None
        newest = None
        for t in data:
            try:
                ts_ms = float(t.get("time") or t.get("T") or 0)
                qty   = float(t.get("qty") or t.get("q") or 0)
                price = float(t.get("price") or t.get("p") or 0)
            except Exception:
                continue
            if qty <= 0 or price <= 0 or ts_ms <= 0:
                continue
            if ts_ms < cutoff_ms:
                continue
            notional = qty * price
            maker = t.get("buyerMaker")
            if maker is None:
                maker = t.get("isBuyerMaker")
            if maker is None:
                maker = t.get("m")
            # buyerMaker True  -> the SELLER crossed the spread -> aggressive sell
            if maker in (True, "true", "True", 1, "1"):
                sell += notional
            else:
                buy += notional
            oldest = ts_ms if oldest is None else min(oldest, ts_ms)
            newest = ts_ms if newest is None else max(newest, ts_ms)
        total = buy + sell
        if total <= 0 or oldest is None:
            _flow_cache[symbol] = (now, None, 0)
            return None, 0
        covered = (newest - oldest) / 1000.0
        if covered < FLOW_MIN_COVER_S:
            _flow_cache[symbol] = (now, None, covered)
            return None, covered
        flow = (buy - sell) / total
        _flow_cache[symbol] = (now, flow, covered)
        return flow, covered
    except Exception as e:
        print(f"[FLOW {symbol}] {e}")
        _flow_cache[symbol] = (now, None, 0)
        return None, 0


# ============================================================================
# ============ CVD DIVERGENCE + RANGE-REGIME FILTERS (2026-08-30) =============
# Two filters measured on 12 months / 459 coins / 20bps. Applied together they
# took the portfolio from meanR +0.146 to +0.248 and the drawdown from 35.9R to
# 22.6R, i.e. the account needed for a given weekly target fell ~45%.
#
# 1) CVD DIVERGENCE (reversion engines only: T1, T2, T4)
#    CVD = cumulative sum of signed volume, signed by taker side. Over the last
#    24 closed 15m bars: BEARISH divergence = this bar printed the window's HIGH
#    while CVD did NOT print its window max (buyers pushed price up but the tape
#    did not follow). BULLISH is the mirror at the window low.
#    Take a SHORT only on bearish divergence, a LONG only on bullish.
#    Measured per engine (uncapped, 20bps): T1 +0.132 -> +0.196, T2 +0.263 ->
#    +0.316, T4 +0.131 -> +0.185, losing only 10-13% of trades. The removed
#    trades are strongly NEGATIVE (T1 -0.310, T4 -0.365), i.e. it cuts losers,
#    not trades at random. TRAIN and TEST both improve, which is the opposite of
#    an overfit signature.
#    NOT applied to T3/T5: T3 is a continuation bet and loses 88% of its trades
#    with TEST collapsing +0.146 -> +0.034; T5 enters on crashes, which never
#    print a new high, so the flag can never fire.
#
#    WHY BINANCE KLINES AND NOT BingX: this needs 24 bars (6 HOURS) of signed
#    volume. BingX klines carry no taker-buy field, and get_flow() below reads
#    /quote/trades which only reaches back ~1 hour - it cannot build this series.
#    Binance's public futures klines DO carry taker_buy_volume, need no API key,
#    and are exactly what the backtest used. So the FILTER reads Binance; the
#    TRADE still executes on BingX. Symbols map by stripping the dash
#    (ADA-USDT -> ADAUSDT). If Binance has no such symbol or the call fails we
#    TAKE the trade and log it - same fail-open policy as the flow gate, so a
#    Binance outage can never silently stop the bot.
#
# 2) RANGE REGIME (all five engines, direction depends on the bet type)
#    Per coin: 96-bar range as a fraction of price, versus its own trailing
#    480-bar 75th percentile. Above it = WIDE (volatile), else CALM.
#    Reversion engines (T1, T4) trade CALM only; continuation engines (T3, T5)
#    trade WIDE only; T2 is unfiltered (every variant hurt it).
#    Measured: T4 +0.131 -> +0.306 in calm and -0.045 in wide; T5 +0.266 ->
#    +0.368 in wide; T3 +0.143 -> +0.199 in wide. Mechanically sensible: in a
#    volatile tape price does not revert to the extreme it came from, and in a
#    calm tape breakouts die.
#    Computed from 1h candles (120 x 1h = the 480 x 15m window, 24 x 1h = the
#    96 x 15m window) so it costs ONE extra call per coin per bar, cached.
#
# Both windows/quantiles were swept (CVD 12/24/48 bars x range quantile
# 40/50/60/75) and 24 + 75 is the best cell by a clear margin - do not retune.
# ============================================================================

BINANCE_FAPI        = "https://fapi.binance.com"
CVD_WINDOW_BARS     = 24        # swept 12/24/48 - 24 wins
CVD_ENABLED         = os.environ.get("CVD_FILTER_ENABLED", "1") == "1"
RANGE_Q             = 0.75      # swept 0.40/0.50/0.60/0.75 - 0.75 wins
RANGE_WIN_1H        = 24        # 24 x 1h == 96 x 15m
RANGE_LOOKBACK_1H   = 120       # 120 x 1h == 480 x 15m
RANGE_ENABLED       = os.environ.get("RANGE_REGIME_ENABLED", "1") == "1"

_cvd_cache   = {}   # symbol -> (unix_ts, "BEAR"/"BULL"/"NONE"/None)
_range_cache = {}   # symbol -> (unix_ts, "WIDE"/"CALM"/None)


def _binance_symbol(symbol):
    return symbol.replace("-", "").upper()


def get_cvd_divergence(symbol):
    """Return 'BEAR', 'BULL', 'NONE' (no divergence this bar), or None (unknown).
    None means we could not judge -> callers FAIL OPEN and take the trade."""
    now = time.time()
    hit = _cvd_cache.get(symbol)
    if hit and now - hit[0] < 900:
        return hit[1]
    try:
        r = requests.get(BINANCE_FAPI + "/fapi/v1/klines",
                         params={"symbol": _binance_symbol(symbol), "interval": "15m",
                                 "limit": CVD_WINDOW_BARS + 2},
                         timeout=8)
        if r.status_code != 200:
            _cvd_cache[symbol] = (now, None)
            return None
        data = r.json()
        if not isinstance(data, list) or len(data) < CVD_WINDOW_BARS + 1:
            _cvd_cache[symbol] = (now, None)
            return None
        # Binance kline: [open_time, o, h, l, c, volume, close_time, quote_volume,
        #                 trades, taker_buy_base, taker_buy_quote, ignore]
        # Drop the last element: it is the still-forming bar.
        rows = data[:-1][-CVD_WINDOW_BARS:]
        if len(rows) < CVD_WINDOW_BARS:
            _cvd_cache[symbol] = (now, None)
            return None
        highs, lows, cvd, run = [], [], [], 0.0
        for k in rows:
            hi = float(k[2]); lo = float(k[3])
            qv = float(k[7]); tb = float(k[10])
            # signed volume = taker buy minus taker sell = 2*taker_buy - total
            run += (2.0 * tb - qv)
            highs.append(hi); lows.append(lo); cvd.append(run)
        cur_h, cur_l, cur_cvd = highs[-1], lows[-1], cvd[-1]
        out = "NONE"
        if cur_h >= max(highs) and cur_cvd < max(cvd):
            out = "BEAR"
        elif cur_l <= min(lows) and cur_cvd > min(cvd):
            out = "BULL"
        _cvd_cache[symbol] = (now, out)
        return out
    except Exception as e:
        print(f"[CVD {symbol}] {e}")
        _cvd_cache[symbol] = (now, None)
        return None


def cvd_allows(symbol, side, label=""):
    """True if the CVD divergence agrees with `side`. Fails OPEN on unknown."""
    if not CVD_ENABLED:
        return True, None
    d = get_cvd_divergence(symbol)
    if d is None:
        print(f"[CVD{label}] {symbol} unavailable - taking trade (fail-open)")
        return True, None
    want = "BEAR" if side in ("SELL", "SHORT") else "BULL"
    return (d == want), d


def get_range_regime(symbol):
    """'WIDE', 'CALM', or None if unknown (callers fail OPEN)."""
    now = time.time()
    hit = _range_cache.get(symbol)
    if hit and now - hit[0] < 900:
        return hit[1]
    try:
        candles = get_candles(symbol, limit=RANGE_LOOKBACK_1H + RANGE_WIN_1H + 5,
                              interval="1h")
        need = RANGE_LOOKBACK_1H + RANGE_WIN_1H
        if not candles or len(candles) < need:
            _range_cache[symbol] = (now, None)
            return None
        hs = [h(c) for c in candles]
        ls = [l(c) for c in candles]
        cs = [cl(c) for c in candles]
        rngs = []
        for i in range(RANGE_WIN_1H, len(candles)):
            w_hi = max(hs[i - RANGE_WIN_1H:i + 1])
            w_lo = min(ls[i - RANGE_WIN_1H:i + 1])
            px = cs[i]
            if px > 0 and w_hi > w_lo:
                rngs.append((w_hi - w_lo) / px)
        if len(rngs) < 30:
            _range_cache[symbol] = (now, None)
            return None
        cur = rngs[-1]
        hist = sorted(rngs[:-1])
        thr = hist[min(len(hist) - 1, int(RANGE_Q * len(hist)))]
        out = "WIDE" if cur > thr else "CALM"
        _range_cache[symbol] = (now, out)
        return out
    except Exception as e:
        print(f"[RANGE {symbol}] {e}")
        _range_cache[symbol] = (now, None)
        return None


def range_allows(symbol, want, label=""):
    """want is 'CALM', 'WIDE' or None (no filter). Fails OPEN on unknown."""
    if not want or not RANGE_ENABLED:
        return True, None
    reg = get_range_regime(symbol)
    if reg is None:
        print(f"[RANGE{label}] {symbol} unavailable - taking trade (fail-open)")
        return True, None
    return (reg == want), reg


def flow_allows(symbol, side, want_opposing, label=""):
    """side is 'BUY'/'LONG' or 'SELL'/'SHORT'.
    want_opposing=True  -> reversion engines: flow must be AGAINST the trade's
                           direction of travel, i.e. flow must AGREE with our side.
                           We short a pumped coin, so we want sellers aggressive
                           (flow < 0) -> for a SELL we require flow < 0.
    want_opposing=False -> T3 continuation: flow must back the break, so a LONG
                           needs flow > 0 and a SHORT needs flow < 0.
    Both cases reduce to the same test; they are named separately because the
    MEANING differs and the two engines were validated independently.
    Returns (ok, flow, covered). Fails OPEN: unknown flow -> ok=True."""
    flow, covered = get_flow(symbol)
    if flow is None:
        return True, None, covered
    is_long = side in ("BUY", "LONG")
    # a dead-flat book is no evidence either way -> do not block on it
    if abs(flow) < 0.01:
        return True, flow, covered
    ok = (flow > 0) if is_long else (flow < 0)
    if not ok:
        print(f"[FLOW SKIP]{label} {symbol} {side} flow={flow:+.3f} covered={int(covered)}s")
    return ok, flow, covered


REV_CANDLE_BUFFER = 15   # 2026-08-28: extra candles requested over the strict minimum.
                         # See the note in rev_check_signal - a zero-margin request was
                         # silently starving all three rev engines. Surplus is never read.

_rev_thin_logged = {}    # symbol -> last time we complained it had too few candles

def _rev_log_thin(symbol, eng, got, need):
    """Say it out loud when an engine skips a coin for want of candles, throttled to
    once per symbol per 10 min so a market-wide API problem is visible in the Render
    log without flooding it. Silence here is exactly what hid the bug above."""
    now = time.time()
    if now - _rev_thin_logged.get(symbol, 0) < 600:
        return
    _rev_thin_logged[symbol] = now
    print(f"[REV THIN] {eng['tag'].upper()} {symbol} skipped - got {got} candles, needs {need}")


_rev_diag_last = 0

def _rev_candle_diag():
    """Print, at most every 30 min, whether BingX's newest 15m candle is a CLOSED bar
    or a still-forming one. This exists to SETTLE that question with evidence instead
    of inference - the conditional drop in rev_check_signal was written without being
    able to verify it from the dev container. Read this line in the Render log:
      last_bar aligned=True  -> BingX returns closed bars; nothing is being dropped
      last_bar aligned=False -> the live bar was being used as if closed; now dropped
    Cost is one BTC candle fetch per half hour."""
    global _rev_diag_last
    now = time.time()
    if now - _rev_diag_last < 1800:
        return
    _rev_diag_last = now
    try:
        cs = get_candles("BTC-USDT", limit=3, interval="15m")
        if not cs:
            print("[REV DIAG] no BTC candles returned")
            return
        t = _bar_ms(cs[-1])
        aligned = bool(t) and (t % 900000 == 0)
        age_s = int(now - t / 1000) if t else -1
        print(f"[REV DIAG] last_bar ts={t} aligned={aligned} age={age_s}s "
              f"-> {'closed bar' if aligned else 'FORMING bar (dropped)'}")
    except Exception as e:
        print(f"[REV DIAG] failed: {e}")


def rev_check_signal(symbol, btc_ret, eng):
    """Return (side, entry_px, sl_px, tp_px) or None. side 'BUY' (long) / 'SELL' (short).
    Config-driven so Tight 1 (wide) and Tight 2 (ceiling filters) share one code path."""
    # 2026-08-28: windows are engine-configurable so T4 can use a 4h (16-bar) window
    # while T1/T2 keep 24h (96 bars). Engines that don't set them fall back to the globals.
    ret_win   = eng.get("ret_window", REV_RET_WINDOW)
    range_win = eng.get("range_window", REV_RANGE_WINDOW)
    need = max(ret_win, range_win) + REV_ATR_LEN + 5
    # 2026-08-28 BUGFIX - this line is why the engines could scan 148 coins and fire 0.
    # It used to request EXACTLY `need` and then reject on `len < need`, i.e. zero
    # margin: BingX returning even ONE candle fewer than asked killed the signal, on
    # every coin, every cycle, silently. Caught in the Render log as
    #   [CANDLES SHORT] PENGU-USDT 15m requested=35 got=34
    # for T4 (need=35). T1/T2 (need=115) had the same hole but never logged it - the
    # old log threshold only fired under 50 candles, so a 114-of-115 came back clean.
    # Fix is to ask for a cushion and keep requiring `need`. Asking for extra is free:
    # every calculation below indexes from the END (closes[-1], closes[-(ret_win+1)],
    # highs[-(range_win+1):]), so surplus leading candles are simply never read.
    candles = get_candles(symbol, limit=need + REV_CANDLE_BUFFER, interval="15m")
    # 2026-08-28: work on CLOSED bars only. The backtest that produced every number for
    # T1/T2/T4 measured closed 15m bars, but this function was reading candles[-1]
    # directly. If BingX includes the still-forming bar, that mismatch is severe:
    #   - vols[-1] is a PARTIAL bar's volume compared against a median of FULL bars.
    #     Scanning every 5 min on a 15m bar means ~1/3 of the volume has printed, so a
    #     1.3x filter really demands ~3.9x. On the T4 backtest signals that alone cuts
    #     1078 -> 244, i.e. ~77% of signals never fire.
    #   - pos >= 0.999 compares the live price against a window whose high includes the
    #     forming bar's own running high, so it asks "is price within 0.1% of this bar's
    #     high at this instant" instead of "did the bar CLOSE at its high".
    # Every other engine in this file already guards this (see candles[:-1] "closed
    # candles only" in get_btc_direction and the T1 daily logic); the rev path never did.
    #
    # CONDITIONAL BY DESIGN. I could not verify from here whether BingX returns the
    # forming bar, so this does not assume it. A real kline open_time is always a
    # multiple of the interval; the forming bar in Faisal's PENGU log carried a
    # non-aligned timestamp (10:46:40, 100s past the boundary). So drop the last bar
    # ONLY when its timestamp proves it is unclosed. If BingX already returns closed
    # bars, nothing is dropped and behaviour is unchanged - correct either way.
    if candles:
        _t = _bar_ms(candles[-1])
        if _t and (_t % 900000) != 0:
            candles = candles[:-1]
    if not candles or len(candles) < need:
        _rev_log_thin(symbol, eng, len(candles) if candles else 0, need)
        return None
    closes = [cl(c) for c in candles]
    highs  = [h(c)  for c in candles]
    lows   = [l(c)  for c in candles]
    vols   = [v(c)  for c in candles]

    px = closes[-1]
    if px <= 0 or px < 0.001:
        return None

    past = closes[-(ret_win + 1)]
    if past <= 0:
        return None
    ret = px / past - 1.0

    # 2026-08-25 BUGFIX #2 REVERSED: the 2026-08-20 note below was WRONG. Reproduction
    # check settles it - the filed backtest (12.5 trades/wk) only reproduces with the
    # HIGH/LOW range (12.0/wk); the CLOSE range gives 71/wk. A close-range is far
    # narrower so pos>=0.999 fires ~6x too often and the extra 5/6 have no edge.
    # Measured 8mo @20bps cap5: close = 71.0/wk meanR -0.010 -$132
    #                           high/low = 12.0/wk meanR +0.151 win 35% +$312
    # August 2026 week 33 alone: close 123 trades -$170 vs high/low 14 trades +$37.
    # 2026-08-20 BUGFIX #3: window sizing now matches backtest exactly.
    # Backtest used rolling(97) for the range (97 bars INCLUDING current) and a
    # volume median SHIFTED by 1 (the prior 96 bars, EXCLUDING current). Live was
    # off-by-one on the range window and included current volume in its own median
    # (a big current-bar volume was inflating the very median it's compared against,
    # making vr>=1.3 harder to reach). Both now match the backtest precisely.
    win_hi = max(highs[-(range_win + 1):])
    win_lo = min(lows[-(range_win + 1):])
    if win_hi <= win_lo:
        return None
    pos = (px - win_lo) / (win_hi - win_lo)

    vol_window = vols[-(range_win + 1):-1]   # prior N bars, excludes current
    if len(vol_window) < range_win:
        return None
    med_vol = sorted(vol_window)[len(vol_window) // 2]
    if med_vol <= 0:
        return None
    vr = vols[-1] / med_vol
    if vr < eng["vol_mult"]:
        return None
    # per-leg volume floors are checked after `side` is known, further down
    # T2 ceiling: reject FOMO-continuation volume spikes (vr>3x measured NEGATIVE). T1 leaves this off (max=0).
    if eng["vol_mult_max"] > 0 and vr > eng["vol_mult_max"]:
        return None

    atr = atr_series(highs, lows, closes, REV_ATR_LEN)
    if not atr:
        return None
    atr_now = atr[-1]
    if atr_now is None or atr_now <= 0:
        return None

    # T2 ceiling: skip high-volatility coins (ATR%>3% was OOS-negative). T1 leaves this off (max=0).
    if eng["atrp_max"] > 0 and (atr_now / px) > eng["atrp_max"]:
        return None

    side = None
    # 2026-08-20 BUGFIX: was `pos >= 1.0` / `pos <= 0.0` (EXACT match to the 96-bar
    # high/low) - the close price essentially never equals the running extreme exactly,
    # so this fired almost never. The backtest that produced every number in this file
    # used 0.999/0.001 (near-extreme, not exact) - this is that same threshold, restored.
    # 2026-09-03 RETUNE: the two legs no longer share one threshold. Gridded with the
    # cap applied and a HARD both-coin-group holdout gate; the pos extreme, the volume
    # multiple and the move measure all differ per leg (see the engine dict).
    _pos_s = eng.get("pos_extreme_short", 0.999)
    _pos_l = eng.get("pos_extreme_long", 0.001)
    _thr_s = eng.get("ret_thr_short", eng["ret_thr"])
    _thr_l = eng.get("ret_thr_long", eng["ret_thr"])
    if ret >= _thr_s and pos >= _pos_s:
        side = "SELL"
    elif ret <= -_thr_l and pos <= _pos_l:
        side = "BUY"
    if side is None:
        return None

    # ---- 2026-09-03 PER-LEG GATES ----
    # move measured in ATR UNITS, not percent. A 4% threshold silently selects
    # low-ATR coins; in ATR units the same number means the same degree of
    # overextension on every coin. This is the single change that fixed the
    # coin-holdout failure on the short leg.
    _mv_atr = abs(px - past) / atr_now if atr_now > 0 else 0.0
    _need_mv = eng.get("mv_atr_short", 0.0) if side == "SELL" else eng.get("mv_atr_long", 0.0)
    if _need_mv > 0 and _mv_atr < _need_mv:
        return None
    _need_vr = eng.get("vol_mult_short", 0.0) if side == "SELL" else eng.get("vol_mult_long", 0.0)
    if _need_vr > 0 and vr < _need_vr:
        return None
    # ATR% floor. Cost in R = slippage / stop distance, and the stop is a multiple of
    # ATR, so a higher ATR% floor makes the same 20bps cost a smaller fraction of R.
    # It also thins out the low-ATR names that crowd the concurrency cap without an edge.
    _atrp_min = eng.get("atrp_min_short", 0.0) if side == "SELL" else eng.get("atrp_min_long", 0.0)
    if _atrp_min > 0 and (atr_now / px) < _atrp_min:
        return None

    # 2026-08-28: T4 is SHORT-ONLY. Its long leg measured negative in EVERY regime
    # (bear -0.101, flat -0.101, bull +0.024) so it is skipped, not down-sized.
    # T1/T2 leave side_only unset and keep both legs.
    if eng.get("side_only") and side != eng["side_only"]:
        return None

    # 2026-08-30 RANGE-REGIME ROUTER. Reversion engines (T1, T4) only trade CALM
    # ranges, continuation engines trade WIDE. T2 sets nothing and is unfiltered
    # (every range variant measured worse for it). Fails OPEN if unreadable.
    # 2026-09-03: per-leg. The CALM filter was the single biggest blocker on the LONG
    # leg (turning it off took T1 long from 3.3 to 63 tr/wk) while the SHORT leg keeps it.
    _want_reg = eng.get("range_regime_short" if side == "SELL" else "range_regime_long",
                        eng.get("range_regime"))
    if _want_reg:
        _ok, _reg = range_allows(symbol, _want_reg, label=" " + eng["tag"].upper())
        if not _ok:
            return None

    # 2026-08-30 CVD DIVERGENCE. Reversion engines only. Requires the tape to
    # DISAGREE with the price extreme we are fading. Fails OPEN if unreadable.
    _want_cvd = eng.get("cvd_filter_short" if side == "SELL" else "cvd_filter_long",
                        eng.get("cvd_filter"))
    if _want_cvd:
        _ok, _dv = cvd_allows(symbol, side, label=" " + eng["tag"].upper())
        if not _ok:
            return None

    if btc_ret is not None:
        if side == "BUY" and btc_ret < -REV_BTC_THR:
            return None
        if side == "SELL" and btc_ret > REV_BTC_THR:
            return None
        # 2026-08-28 REGIME GATE (T4 only): the 4h-reversion short is a BULL/FLAT
        # engine. Measured over 12mo: BULL +$421, FLAT +$121, BEAR only +$41. In bear
        # T3's clean-break engine takes over instead. Cutoff -3% was picked on the
        # TRAIN half and held on TEST (+0.181/+0.069 at >=-3%), so it is not fitted
        # to one period. Engines without regime_min_btc are unaffected.
        rmin = eng.get("regime_min_btc")
        if rmin is not None and btc_ret < rmin:
            return None

    if side == "BUY":
        sl = px - eng["long_sl_atr"] * atr_now
        risk = px - sl
        tp = px + risk * eng["long_tp_r"]
    else:
        sl = px + eng["short_sl_atr"] * atr_now
        risk = sl - px
        tp = px - risk * eng["short_tp_r"]

    if risk <= 0 or risk / px > eng["sl_cap_pct"]:
        return None

    # ORDER-FLOW GATE (reversion): only take it if the aggressors are on OUR side.
    ok, flow, covered = flow_allows(symbol, side, True, label=" " + eng["name"])
    if not ok:
        return None
    eng["last_flow"] = flow
    eng["last_flow_cover"] = covered
    return side, px, sl, tp


def place_rev_limit(symbol, side, entry, sl, tp, eng):
    """RESTING LIMIT entry at the signal close (maker, no slippage). Notifies Telegram on
    resting, and on a margin/depth skip (so a blocked trade is never silent)."""
    name = eng["name"]
    try:
        precision = symbol_precision.get(symbol, 4)
        risk_dist = abs(sl - entry)
        if risk_dist <= 0:
            return None
        # 2026-10-04: leverage is chosen PER TRADE so the liquidation price always sits
        # beyond the stop. Before this, T7 SHORT (stops up to 30%) ran 5x and T4 LONG
        # (stops up to 18%) ran 5x, so a trade could be liquidated before its SL.
        lev = safe_leverage(symbol, eng["leverage"], risk_dist / entry)
        set_leverage_api(symbol, lev)
        risk_qty       = eng["risk_usdt"] / risk_dist
        margin_cap_qty = (eng["max_margin"] * lev) / entry
        qty = round(min(risk_qty, margin_cap_qty), precision)
        if qty <= 0:
            _skip_note(eng, symbol, "qty0", f"qty rounds to 0 (risk ${eng['risk_usdt']}, stop {risk_dist / entry * 100:.1f}%)")
            return None
        if not depth_ok(symbol, entry, sl, qty, side):
            print(f"[REV DEPTH SKIP] {name} {symbol} {side}")
            _skip_note(eng, symbol, "depth", f"order book too thin for qty {qty}")
            return "DEPTH_SKIP"

        pos_side   = "LONG" if side == "BUY" else "SHORT"
        close_side = "SELL" if side == "BUY" else "BUY"

        required_margin = qty * entry / lev
        avail = get_available_margin()
        if avail is not None and avail < required_margin * 1.05:
            print(f"[REV MARGIN SKIP] {name} {symbol} need ~${required_margin:.2f}, have ${avail:.2f}")
            _skip_note(eng, symbol, "margin", f"need ~${required_margin:.2f}, free ${avail:.2f}")
            return "MARGIN_SKIP"
        # 2026-08-25 shared budget: stops one engine (T2 cap 20) eating everything and
        # starving the others - and removes the long/short asymmetry that killed longs.
        if not rev_margin_allows(required_margin, get_balance()):
            print(f"[REV BUDGET SKIP] {name} {symbol} need ~${required_margin:.2f}, "
                  f"in use ${rev_margin_in_use():.2f}")
            _bal = get_balance()
            _skip_note(eng, symbol, "budget",
                       f"need ~${required_margin:.2f}, bot margin in use ${rev_margin_in_use():.2f} "
                       f"of budget ${((_bal or 0) * REV_MARGIN_BUDGET_PCT):.2f} ({int(REV_MARGIN_BUDGET_PCT * 100)}% of ${(_bal or 0):.2f})")
            return "MARGIN_SKIP"

        url = BASE_URL + "/openApi/swap/v2/trade/order"
        params = build_signed_params({
            "symbol": symbol, "side": side, "positionSide": pos_side,
            "type": "LIMIT", "price": px_round(symbol, entry), "quantity": qty,
            "timeInForce": "GTC",
        })
        r = requests.post(url, params=params, headers={"X-BX-APIKEY": API_KEY}, timeout=10).json()
        oid = r.get("data", {}).get("order", {}).get("orderId", "N/A")
        if oid == "N/A":
            print(f"[REV LIMIT FAIL] {name} {symbol} {side} qty={qty} px={entry} - BingX: {r}")
            _skip_note(eng, symbol, "rejected", f"BingX rejected the order: {str(r)[:160]}")
            return None

        eng["pending"][symbol] = {
            "order_id": oid, "symbol": symbol, "side": side, "pos_side": pos_side,
            "close_side": close_side, "entry": entry, "sl": sl, "tp": tp,
            "qty": qty, "placed_ts": time.time(),
            "margin_used": required_margin, "risk_usdt": eng["risk_usdt"], "leverage": lev,
        }
        print(
            f"\u23f3 {name} {symbol} {pos_side} LIMIT RESTING\n"
            f"Entry: {round(entry, 6)} | SL: {round(sl, 6)} | TP: {round(tp, 6)}\n"
            f"Risk: ${eng['risk_usdt']} | Lev: {lev}x | Margin: ${required_margin:.2f} | cancels in {eng.get("fill_bars", REV_FILL_BARS) * 15}m"
        )
        return oid
    except Exception as e:
        print(f"[REV ORDER {symbol}] {e}")
        _skip_note(eng, symbol, "error", str(e)[:160])
        return None


def rev_track_pending(eng):
    """Resting limits: promote to a live trade once filled (notify), cancel + notify (margin
    released) after eng.get("fill_bars", REV_FILL_BARS) if never filled."""
    pend = eng["pending"]
    if not pend:
        return
    name = eng["name"]
    now = time.time()
    for sym, p in list(pend.items()):
        try:
            status = check_order_status(p["order_id"], sym)
        except Exception as e:
            print(f"[REV PEND {sym}] {e}")
            continue

        if status == "FILLED":
            _st(eng, "fills")
            fill = get_fill_price(p["order_id"], sym, fallback=p["entry"])
            # ---- 2026-09-01 BUGFIX: do NOT rebuild the TP from the R multiple for
            # engines whose TP is a flat percentage of price (T4's no-stop design).
            # T4 has short_tp_r = 0.0, so the old line put the TP exactly on the
            # entry and every position closed at breakeven within minutes.
            _tpm = eng.get("tp_mult")
            _ds  = eng.get("dstop_pct")
            _tpr = eng["long_tp_r"] if p["side"] == "BUY" else eng["short_tp_r"]
            # ---- 2026-09-15 BUGFIX, THE SAME DEFECT AS 2026-09-01 BUT IN EIGHT MORE ENGINES.
            # An engine whose design has NO fixed take-profit (exit is trailing give-back +
            # time-stop) carries tp_r = 0.0. The elif branch below then computes
            # tp = fill + risk * 0.0 = fill, i.e. a TAKE_PROFIT_MARKET order sitting exactly
            # ON the entry, so the position closed at breakeven within minutes and the journal
            # printed "Result: TP | PnL 0.0". Proven against a live fill: MINA-USDT entry
            # 0.08245 -> formula predicted TP 0.082450 -> journal exit 0.08247.
            # Affected: T7-LONG, T7-SHORT, T3-SHORT, T3-LONG, T4-LONG, T5-LONG, T6-LONG, T5B.
            # T4 was patched in isolation on 2026-09-01 via tp_mult; the class was never swept.
            # tp_r is KEPT in every descriptor (eng["long_tp_r"] is hard-indexed elsewhere) -
            # what changes is that no TP ORDER is placed when there is no real target.
            _no_tp = (not _tpm) and (not _tpr)
            if _no_tp:
                risk = abs(fill - p["sl"])
                tp   = None
            elif _tpm and _ds:
                risk = abs(p["sl"] - fill)
                tp   = fill * (1.0 + _ds * _tpm) if p["side"] == "BUY" else fill * (1.0 - _ds * _tpm)
            elif p["side"] == "BUY":
                risk = fill - p["sl"]
                tp   = fill + risk * eng["long_tp_r"]
            else:
                risk = p["sl"] - fill
                tp   = fill - risk * eng["short_tp_r"]
            sl_id = place_sl_guarded(sym, p["close_side"], p["pos_side"], p["sl"], p["qty"])
            if sl_id is None:
                # SL could not be placed on BOTH attempts -> NEVER leave the position naked.
                # Market-close it immediately and alert, rather than run without a stop.
                try:
                    place_market_order(sym, p["close_side"], p["qty"], p["pos_side"])
                except Exception as _e:
                    print(f"[REV SL-FAIL emergency close {sym}] {_e}")
                send_tg(f"\u26a0\ufe0f {name} {sym} {p['pos_side']} SL placement FAILED - "
                        f"position emergency-closed (no naked risk).")
                eng["last_fire"][sym] = now
                pend.pop(sym, None)
                continue
            if tp is None:
                tp_id = "N/A"          # no fixed target by design: trail + time-stop only
                print(f"[{name}] {sym} no exchange TP by design (trail/time exit)")
            else:
                if eng.get("tp_limit"):
                    tp_id = place_tp_limit_guarded(sym, p["close_side"], p["pos_side"], tp, p["qty"], label=name)
                else:
                    tp_id = place_tp_guarded(sym, p["close_side"], p["pos_side"], tp, p["qty"], label=name)
            eng["open"][p["order_id"]] = {
                "symbol": sym, "side": p["side"], "pos_side": p["pos_side"],
                "close_side": p["close_side"], "entry": p["entry"], "entry_fill": fill,
                "sl": p["sl"], "tp": tp, "no_tp": tp is None,
                "total_qty": p["qty"], "qty": p["qty"],
                "risk_usdt": eng["risk_usdt"], "margin_used": p.get("margin_used", 0),
                "sl_id": sl_id, "tp_id": tp_id, "open_ts": now, "gone_strikes": 0,
                "label": name, "eng_tag": eng["tag"],
            }
            eng["last_fire"][sym] = now
            pend.pop(sym, None)
            slip = abs(fill - p["entry"]) / p["entry"] * 100 if p["entry"] else 0
            send_tg(
                f"\u2705 {name} {sym} {p['pos_side']} FILLED (trade executed)\n"
                f"Entry: {fill} (limit {round(p['entry'], 6)}, slip {slip:.2f}%)\n"
                f"SL: {round(p['sl'], 6)} | TP: {(round(tp, 6) if tp is not None else 'none (trail/time exit)')} | Risk: ${eng['risk_usdt']}"
            )
            continue

        if now - p["placed_ts"] > eng.get("fill_bars", REV_FILL_BARS) * 15 * 60:
            try:
                cancel_order(sym, p["order_id"])
            except Exception as e:
                print(f"[REV CANCEL {sym}] {e}")
            pend.pop(sym, None)
            _st(eng, "unfilled")
            print(f"[REV] {name} {sym} limit unfilled after {eng.get("fill_bars", REV_FILL_BARS)} bars - cancelled")
            print(
                f"\u274e {name} {sym} {p['pos_side']} LIMIT CANCELLED (unfilled {eng.get("fill_bars", REV_FILL_BARS) * 15}m) "
                f"- margin released"
            )


def rev_track_trades(eng):
    """Time-stop + reconcile closed positions, then journal. Two-strike exchange
    confirmation before declaring a position closed (no phantom closes)."""
    trades = eng["open"]
    _owner_map_note(eng)          # 2026-09-09: remember who owns what, for the adopt path
    if not trades:
        return
    name = eng["name"]
    now = time.time()
    for oid, t in list(trades.items()):
        sym = t["symbol"]

        # ---- SIGNAL-INVALIDATION EXIT (2026-09-07) ----
        # These engines short because price closed at the very top of its N-hour range.
        # The logical reason to leave is that it is no longer at the top - not a clock
        # and not a fixed %. Measured on BingX (bear) and Binance (bull), 15m bars,
        # replacing the plain time-close with "exit when pos falls back below X":
        #   T4 (pos48, exit<0.70, disaster 15%->5%): bull win 49.9% -> 62.7%,
        #      bps -67.9 -> -11.5, worst week -325,450 -> -117,392 (-64%),
        #      total -549,671 -> -92,836 (-83%). Bear stays positive, TEST +20.
        #   T1 (pos96, exit<0.50, disaster 5%): win 60.3% -> 66.6%,
        #      bull $/wk -23.9 -> -9.7, bear worst week -52,632 -> -27,257.
        # Both engines still lose in a bull regime - this shrinks the bleed, it does
        # not reverse it. The regime gate is the separate fix for that.
        # Set exit_pos to 0 to disable and fall back to the pure time-close.
        # ---- S1 TRAILING GIVE-BACK (2026-09-07, T5 only) ----
        # Arm once the trade is trail_arm in profit, then close when it hands back
        # trail_give of PRICE from its best point. Measured better than a fixed TP
        # (which cuts PnL to a third) and than a 60d time-close (which is bull-tuned).
        # ---- WINNER CAP (T6 long only). Uncapped, three coins carried 62% of PnL and
        # TRAIN/TEST was +8,034/+1,727; capping a winner at +100% cut TRAIN 42% and
        # RAISED TEST to +1,773 while leaving win rate and ex-top-3 untouched. ----
        _cap = eng.get("tp_cap", 0.0)
        if _cap:
            try:
                _efc = t.get("entry_fill", t.get("entry", 0)) or 0
                _pxc = get_current_price(sym)
                if _efc > 0 and _pxc:
                    _favc = ((_pxc - _efc) / _efc) if t["side"] == "BUY" else ((_efc - _pxc) / _efc)
                    if _favc >= _cap:
                        place_market_order(sym, t["close_side"], t["total_qty"], t["pos_side"])
                        for _k in ("sl_id", "tp_id"):
                            if t.get(_k) and t[_k] != "N/A":
                                try:
                                    cancel_order(sym, t[_k])
                                except Exception:
                                    pass
                        _rdc = abs(_efc - t["sl"]); _pnlc = None
                        if _rdc > 0:
                            _pnlc = _favc * _efc / _rdc * eng["risk_usdt"]
                        send_tg(f"\U0001f3af {name} {sym} CAP EXIT at +{_favc*100:.0f}%\n"
                                f"Entry: {_efc} | Exit: {_pxc} | "
                                f"PnL: {('$' + format(_pnlc, '.2f')) if _pnlc is not None else 'n/a'}")
                        try:
                            journal_closed_trade({"label": name, "symbol": sym,
                                                  "side": t["pos_side"], "entry": _efc,
                                                  "result": "cap-exit",
                                                  "pnl": round(_pnlc, 2) if _pnlc is not None else 0,
                                                  "exit_r": round(_favc * _efc / _rdc, 2) if _rdc > 0 else None})
                        except Exception:
                            pass
                        eng["last_fire"][sym] = time.time()
                        eng["open"].pop(oid, None)
                        continue
            except Exception as _e:
                print(f"[{eng.get('tag','?').upper()} CAP {sym}] {_e}")

        _ta = eng.get("trail_arm", 0.0); _tg2 = eng.get("trail_give", 0.0)
        if _ta and _tg2:
            try:
                _ef2 = t.get("entry_fill", t.get("entry", 0)) or 0
                _px2 = get_current_price(sym)
                if _ef2 > 0 and _px2:
                    _fav2 = ((_ef2 - _px2) / _ef2) if t["side"] == "SELL" else ((_px2 - _ef2) / _ef2)
                    _pk2 = max(t.get("peak_fav", 0.0), _fav2)
                    t["peak_fav"] = _pk2
                    if _pk2 >= _ta and _fav2 <= (_pk2 - _tg2):
                        place_market_order(sym, t["close_side"], t["total_qty"], t["pos_side"])
                        for _k in ("sl_id", "tp_id"):
                            if t.get(_k) and t[_k] != "N/A":
                                try:
                                    cancel_order(sym, t[_k])
                                except Exception:
                                    pass
                        _rd2 = abs(_ef2 - t["sl"]); _pnl2 = None; _er2 = None
                        if _rd2 > 0:
                            _pnl2 = _fav2 * _ef2 / _rd2 * eng["risk_usdt"]
                            _er2 = round(_fav2 * _ef2 / _rd2, 2)
                        send_tg(
                            f"\U0001f501 {name} {sym} TRAIL EXIT "
                            f"(gave back {_tg2*100:.0f}% from peak {_pk2*100:.1f}%)\n"
                            f"Entry: {_ef2} | Exit: {_px2} | "
                            f"PnL: {('$' + format(_pnl2, '.2f')) if _pnl2 is not None else 'n/a'}"
                        )
                        try:
                            journal_closed_trade({
                                "label": name, "symbol": sym, "side": t["pos_side"],
                                "entry": _ef2, "result": "trail-exit",
                                "pnl": round(_pnl2, 2) if _pnl2 is not None else 0,
                                "exit_r": _er2,
                            })
                        except Exception:
                            pass
                        eng["last_fire"][sym] = time.time()
                        eng["open"].pop(oid, None)
                        continue
            except Exception as _e:
                print(f"[{eng.get('tag','?').upper()} TRAIL {sym}] {_e}")

        _xp = eng.get("exit_pos", 0.0)
        if _xp and _xp > 0:
            try:
                _w = eng.get("exit_pos_window", eng.get("pos_window", 192))
                _c = get_candles(sym, limit=_w + REV_CANDLE_BUFFER, interval="15m")
                if _c:
                    _tms = _bar_ms(_c[-1])
                    if _tms and (_tms % 900000) != 0:
                        _c = _c[:-1]
                if _c and len(_c) >= _w:
                    _seg = _c[-_w:]
                    _hi = max(h(x) for x in _seg); _lo = min(l(x) for x in _seg)
                    if _hi > _lo:
                        _px_now = cl(_c[-1])
                        _pos = (_px_now - _lo) / (_hi - _lo)
                        # SELL entries leave when pos drops back below the threshold;
                        # BUY entries mirror it (pos climbs back above 1 - threshold).
                        _done = (_pos <= _xp) if t["side"] == "SELL" else (_pos >= (1.0 - _xp))
                        if _done:
                            place_market_order(sym, t["close_side"], t["total_qty"], t["pos_side"])
                            for _k in ("sl_id", "tp_id"):
                                if t.get(_k) and t[_k] != "N/A":
                                    try:
                                        cancel_order(sym, t[_k])
                                    except Exception:
                                        pass
                            _ef = t.get("entry_fill", t.get("entry", 0))
                            _pnl = None; _er = None
                            if _ef:
                                _rd = abs(_ef - t["sl"])
                                if _rd > 0:
                                    _d = (_px_now - _ef) if t["side"] == "BUY" else (_ef - _px_now)
                                    _pnl = _d / _rd * eng["risk_usdt"]
                                    _er = round(_d / _rd, 2)
                            send_tg(
                                f"\U0001f504 {name} {sym} SIGNAL EXIT "
                                f"(pos back to {_pos:.2f}, threshold {_xp})\n"
                                f"Entry: {_ef} | Exit: {_px_now} | "
                                f"PnL: {('$' + format(_pnl, '.2f')) if _pnl is not None else 'n/a'}"
                            )
                            try:
                                journal_closed_trade({
                                    "label": name, "symbol": sym, "side": t["pos_side"],
                                    "entry": _ef, "result": "signal-exit",
                                    "pnl": round(_pnl, 2) if _pnl is not None else 0,
                                    "exit_r": _er,
                                })
                            except Exception:
                                pass
                            eng["last_fire"][sym] = time.time()
                            eng["open"].pop(oid, None)
                            continue
            except Exception as _e:
                print(f"[{eng.get('tag','?').upper()} SIGEXIT {sym}] {_e}")

        if now - t.get("open_ts", now) > eng.get("hold_seconds", REV_HOLD_SECONDS):
            try:
                place_market_order(sym, t["close_side"], t["total_qty"], t["pos_side"])
                for k in ("sl_id", "tp_id"):
                    if t.get(k) and t[k] != "N/A":
                        try:
                            cancel_order(sym, t[k])
                        except Exception:
                            pass
                ef = t.get("entry_fill", t.get("entry", 0))
                px = get_current_price(sym)
                pnl = None
                if px and ef:
                    risk_dist = abs(ef - t["sl"])
                    if risk_dist > 0:
                        d = (px - ef) if t["side"] == "BUY" else (ef - px)
                        pnl = d / risk_dist * eng["risk_usdt"]
                exit_r = None
                if px and ef:
                    rd = abs(ef - t["sl"])
                    if rd > 0:
                        exit_r = round(((px - ef) if t["side"] == "BUY" else (ef - px)) / rd, 2)
                send_tg(f"\u23f1\ufe0f {name} {sym} {t['pos_side']} time-stop closed | entry {ef}"
                        + (f" | {'+' if pnl >= 0 else '-'}${abs(round(pnl, 2))}" if pnl is not None else ""))
                journal_closed_trade({
                    "label": name, "symbol": sym, "side": t["pos_side"], "entry": ef,
                    "result": "time-stop", "pnl": round(pnl, 2) if pnl is not None else 0,
                    "exit_r": exit_r if exit_r is not None else 0,
                })
            except Exception as e:
                print(f"[REV TIMESTOP {sym}] {e}")
            eng["last_fire"][sym] = now
            trades.pop(oid, None)
            continue

        gone = exchange_has_position(sym)
        if gone is None or gone:
            t["gone_strikes"] = 0
            continue
        t["gone_strikes"] = t.get("gone_strikes", 0) + 1
        if t["gone_strikes"] < 2:
            print(f"[REV] {name} {sym} looks gone (strike 1/2) - waiting for confirmation")
            continue

        ef = t.get("entry_fill", t.get("entry", 0))
        t.setdefault("symbol", sym)
        t.setdefault("risk_usdt", eng["risk_usdt"])
        result, pnl, exit_r, exit_px = resolve_exit(t, t["side"], ef)
        for k in ("sl_id", "tp_id"):
            if t.get(k) and t[k] != "N/A":
                try:
                    cancel_order(sym, t[k])
                except Exception:
                    pass
        emoji = "\u2705" if result == "TP" else ("\u274c" if result == "SL" else "\u2139\ufe0f")
        held_min = int((now - t.get("open_ts", now)) / 60)
        send_tg(f"{emoji} {name} {sym} {t['pos_side']} {result} | entry {ef} | held {held_min}m")
        journal_closed_trade({
            "label": name, "symbol": sym, "side": t["pos_side"], "entry": ef,
            "result": result, "pnl": round(pnl, 2), "exit_r": exit_r,
            "exit_px": round(exit_px, 8) if exit_px else 0,
        })
        eng["last_fire"][sym] = now
        trades.pop(oid, None)


def _rev_engine_loop(eng, is_enabled_fn, scan_seconds):
    """Shared scan/track loop for a rev engine descriptor."""
    name = eng["name"]
    # 2026-08-28: was hardcoded "24h-reversion" for every engine, which mislabelled T4
    # (a 4h window) in the Render log. Describe the engine actually starting.
    _win_h = eng.get("range_window", REV_RANGE_WINDOW) * 15 // 60
    _sides = eng.get("side_only") or "both sides"
    print(f"{name} loop started - {_win_h}h range-extreme reversion, {_sides}, "
          f"resting-limit entry")
    while True:
        try:
            rev_track_pending(eng)
            rev_track_trades(eng)

            if not is_enabled_fn():
                time.sleep(30)
                continue
            if api_backoff_active():
                time.sleep(60)
                continue

            open_slots = eng["max_concurrent"] - (len(eng["open"]) + len(eng["pending"]))
            if open_slots <= 0 and not eng.get("scan_when_full"):
                time.sleep(scan_seconds)
                continue

            all_syms = get_futures_symbols()
            # 2026-08-29: the floor is per-engine now. It used to be REV_MIN_QUOTE_VOL for
            # everyone, so lowering it for T4 would silently have moved T1 and T2 too -
            # and neither of those was tested at a lower floor. Engines that don't set
            # min_quote_vol keep the shared $2M default, i.e. T1/T2 are untouched.
            symbols = get_liquid_symbols(
                all_syms, min_quote_vol=eng.get("min_quote_vol", REV_MIN_QUOTE_VOL),
                max_n=eng.get("max_symbols", REV_MAX_SYMBOLS),
                exclude_top_n=eng.get("exclude_top_n", REV_EXCLUDE_TOP_N),
            )
            btc_ret = rev_btc_regime()
            _rev_candle_diag()
            scanned = fired = 0
            for sym in symbols:
                if open_slots <= 0 and not eng.get("scan_when_full"):
                    break
                if rev_in_cooldown(sym, eng) or rev_symbol_busy(sym, eng):
                    continue
                if is_tokenized(sym) or coin_too_young(sym):
                    continue
                scanned += 1
                try:
                    sig = eng.get("signal_fn", rev_check_signal)(sym, btc_ret, eng)
                except Exception as e:
                    print(f"[REV SIG {sym}] {e}")
                    continue
                if not sig:
                    continue
                side, entry, sl, tp = sig
                # Atomically claim the coin so the other rev engine (parallel thread) can't
                # also open it this cycle. If we can't claim, skip.
                if not rev_try_claim(sym):
                    continue
                res = place_rev_limit(sym, side, entry, sl, tp, eng)
                # Once it's resting in eng["pending"] the pending-check covers it, so release
                # the short-lived claim. If placement failed/skipped, also release.
                rev_release_claim(sym)
                if res and res not in ("DEPTH_SKIP", "MARGIN_SKIP"):
                    fired += 1
                    open_slots -= 1
                time.sleep(0.3)

            btc_str = f"{btc_ret * 100:+.1f}%" if btc_ret is not None else "n/a"
            print(f"[{eng['tag'].upper()} SCAN] open={len(eng['open'])}/{eng['max_concurrent']} "
                  f"pending={len(eng['pending'])} on={is_enabled_fn()} scanned={scanned} "
                  f"fired={fired} btc4d={btc_str}")
        except Exception as e:
            print(f"[REV LOOP {name}] {e}")
        time.sleep(scan_seconds)


def rev_loop():
    if not REV_ENGINE_ENABLED:
        print("[REV] Tight 1 disabled by env REV_ENGINE_ENABLED=0 - loop idle")
        return
    _rev_engine_loop(REV_T1, lambda: rev_auto_enabled, REV_SCAN_SECONDS)


def rev2_loop():
    if not REV2_ENGINE_ENABLED:
        print("[REV] Tight 2 disabled by env REV2_ENGINE_ENABLED=0 - loop idle")
        return
    _rev_engine_loop(REV_T2, lambda: rev2_auto_enabled, REV2_SCAN_SECONDS)


def rev4_loop():
    if not REV4_ENGINE_ENABLED:
        print("[REV] Tight 4 disabled by env REV4_ENGINE_ENABLED=0 - loop idle")
        return
    _rev_engine_loop(REV_T4, lambda: rev4_auto_enabled, REV4_SCAN_SECONDS)


def rev6_loop():
    if not REV6_ENGINE_ENABLED:
        print("Tight 6 disabled at build level (REV6_ENGINE_ENABLED=0)")
        return
    _rev_engine_loop(REV_T6, lambda: rev6_auto_enabled, REV6_SCAN_SECONDS)


def rev5_loop():
    if not REV5_ENGINE_ENABLED:
        print("[REV] Tight 5 disabled by env REV5_ENGINE_ENABLED=0 - loop idle")
        return
    # 2026-09-07: T5 slot now runs S1 (30d-low breakdown short). The old
    # crash-continuation descriptor REV_T5 is left in the file, unused, for reference.
    _rev_engine_loop(REV_T5B, lambda: rev5_auto_enabled, SHORT_SCAN_SECONDS)


# ============================================================================
# /ema_alert - DAILY EMA40 CROSS NOTIFIER (2026-09-13). NOTIFICATION ONLY, NO TRADING.
#
# His own chart observation: on the 1d timeframe, when a candle closes above the EMA40
# it often keeps going, and below it often keeps falling. He asked for the crossing
# coins to be pushed to him so he can look at them himself.
#
# ⚠️ THIS DELIBERATELY PLACES NO TRADES, and that is the honest reason why. Backtested
# as a mechanical rule across 459 coins it does NOT carry an edge on its own - raw
# forward returns after a bullish cross are positive only 39-47% of the time at
# +5/+10/+30 days, and splitting by how decisively price broke the line or how strong
# the candle was does not change that. With a trailing exit it DOES work on the
# 2024-25 bull data (82 tr/wk, +33 bps, win 50.9%, TRAIN +22 / TEST +44, side-flip
# -71, coin holdout +40/+26) but it COLLAPSES on the 2025-26 bear data (-29 bps,
# win 41%, TRAIN -87), and four separate regime filters failed to separate the two
# (market breadth gate, BTC-uptrend-only, the coin's own EMA100, and an alt-season
# proxy - the last one came out backwards). The real switch is probably BTC dominance,
# which cannot be built from these futures files. Until that exists this stays a
# notifier and he applies his own judgement - which is what he is actually doing live.
#
# COST: one scan a day, ~43 daily closes per coin held only inside the function.
# Daily candles close 00:00 UTC = noon NZ (1pm once NZ daylight saving starts).
# ============================================================================
EMA_ALERT_ENABLED   = os.environ.get("EMA_ALERT_ENABLED", "1") == "1"
EMA_ALERT_SPAN      = int(os.environ.get("EMA_ALERT_SPAN", 40))
EMA_ALERT_MIN_QV    = float(os.environ.get("EMA_ALERT_MIN_QV", 5_000_000))
EMA_ALERT_HOUR_UTC  = int(os.environ.get("EMA_ALERT_HOUR_UTC", 0))      # run just after the daily close
EMA_ALERT_MINUTE    = int(os.environ.get("EMA_ALERT_MINUTE", 8))
EMA_ALERT_MAX_LIST  = int(os.environ.get("EMA_ALERT_MAX_LIST", 40))
ema_alert_auto = True
_ema_alert_last_run = {"day": None}


def _ema_alert_scan():
    """Return (ups, downs) - coins whose last CLOSED daily candle crossed the EMA."""
    ups, downs = [], []
    span = EMA_ALERT_SPAN
    need_days = span + 5
    try:
        syms = get_liquid_symbols(get_futures_symbols(),
                                  min_quote_vol=EMA_ALERT_MIN_QV,
                                  max_n=REV_MAX_SYMBOLS, exclude_top_n=0)
    except Exception as e:
        print(f"[EMA ALERT] symbol list failed: {e}")
        return ups, downs
    for sym in syms:
        try:
            series = _revl_daily_series(sym, {}, need_days)
            if not series:
                continue
            closes = series[2]
            if len(closes) < span + 2:
                continue
            e = _revl_ema(closes[-(span + 2):], span)
            e_prev = _revl_ema(closes[-(span + 3):-1], span)
            if e is None or e_prev is None:
                continue
            c_now, c_prev = closes[-1], closes[-2]
            if c_now > e and c_prev <= e_prev:
                ups.append((sym, c_now, e))
            elif c_now < e and c_prev >= e_prev:
                downs.append((sym, c_now, e))
        except Exception:
            continue
        time.sleep(0.05)
    return ups, downs


def _ema_alert_message(ups, downs):
    def fmt(rows):
        out = []
        for sym, c, e in rows[:EMA_ALERT_MAX_LIST]:
            pct = (c / e - 1.0) * 100.0 if e else 0.0
            out.append(f"{sym}  {c:g}  ({pct:+.1f}% vs EMA{EMA_ALERT_SPAN})")
        if len(rows) > EMA_ALERT_MAX_LIST:
            out.append(f"...and {len(rows) - EMA_ALERT_MAX_LIST} more")
        return "\n".join(out) if out else "none"
    return ("DAILY EMA" + str(EMA_ALERT_SPAN) + " CROSSES\n"
            "-------------------------------\n"
            "CLOSED ABOVE (bullish) - " + str(len(ups)) + "\n" + fmt(ups) + "\n\n"
            "CLOSED BELOW (bearish) - " + str(len(downs)) + "\n" + fmt(downs) + "\n"
            "-------------------------------\n"
            "Notification only - no trades are placed from this.")


def ema_alert_loop():
    """Fire once per UTC day shortly after the daily candle closes."""
    if not EMA_ALERT_ENABLED:
        print("[EMA ALERT] disabled by env EMA_ALERT_ENABLED=0")
        return
    print(f"EMA{EMA_ALERT_SPAN} daily-cross notifier started - fires at "
          f"{EMA_ALERT_HOUR_UTC:02d}:{EMA_ALERT_MINUTE:02d} UTC")
    while True:
        try:
            now = datetime.now(timezone.utc)
            key = now.strftime("%Y-%m-%d")
            due = (now.hour == EMA_ALERT_HOUR_UTC and now.minute >= EMA_ALERT_MINUTE)
            if ema_alert_auto and due and _ema_alert_last_run["day"] != key:
                _ema_alert_last_run["day"] = key
                ups, downs = _ema_alert_scan()
                send_tg(_ema_alert_message(ups, downs))
                print(f"[EMA ALERT] sent - {len(ups)} up, {len(downs)} down")
        except Exception as e:
            print(f"[EMA ALERT LOOP] {e}")
        time.sleep(60)


def rev7l_loop():
    """T7 LONG - relative-strength leaders, rally-gated. See the REV_T7L block."""
    if not REV7_ENGINE_ENABLED:
        print("[REV] Tight 7 disabled by env REV7_ENGINE_ENABLED=0 - loop idle")
        return
    _rev_engine_loop(REV_T7L, lambda: rev7l_auto_enabled, REV7_SCAN_SECONDS)


def rev7s_loop():
    """T7 SHORT - relative-strength laggards. 2026-09-17: gated to BTC below its DAILY
    EMA200 (a slow bear gate inside the signal), not to the fast rally gate."""
    if not REV7_ENGINE_ENABLED:
        return
    _rev_engine_loop(REV_T7S, lambda: rev7s_auto_enabled, SHORT_SCAN_SECONDS)


def rev3_loop():
    """T3 slot = 10-day-low breakdown SHORT on 15m bars, ATR stop, NO regime gate.
    2026-09-17: the bear gate was REMOVED here deliberately - gating this engine is what
    silenced the shorts through the fall that cost him the account."""
    if not REV3_ENGINE_ENABLED:
        print("[REV] Tight 3 disabled by env REV3_ENGINE_ENABLED=0 - loop idle")
        return
    _rev_engine_loop(REV_T3, lambda: rev3_auto_enabled, SHORT_SCAN_SECONDS)

# ==================== END TIGHT 1 (24h-reversion) ====================


# ============================================================================
# ==================== OI COLLECTOR (add-on, 2026-08-10) =====================
# Standalone open-interest logger -> Supabase. Own thread. Reads the symbol list
# and writes to Supabase only; touches no trading engine. Needs two Render env
# vars: SUPABASE_URL and SUPABASE_SERVICE_KEY. Table oi_history must exist.
# ============================================================================
def get_open_interest(symbol):
    """BingX public open interest for one symbol (no key/signature). float or None."""
    try:
        url = BASE_URL + "/openApi/swap/v2/quote/openInterest"
        r = requests.get(url, params={"symbol": symbol}, timeout=10).json()
        if r.get("code") == 0:
            oi = r.get("data", {}).get("openInterest")
            if oi is not None:
                return float(oi)
    except Exception as e:
        print(f"[OI FETCH ERROR] {symbol}: {e}")
    return None


def supabase_insert_oi(rows):
    if not rows:
        return
    if not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        print("[OI SUPABASE] SUPABASE_URL / SUPABASE_SERVICE_KEY not set - skipping insert")
        return
    try:
        url = SUPABASE_URL + "/rest/v1/oi_history"
        headers = {
            "apikey": SUPABASE_SERVICE_KEY,
            "Authorization": "Bearer " + SUPABASE_SERVICE_KEY,
            "Content-Type": "application/json",
            "Prefer": "return=minimal",
        }
        resp = requests.post(url, headers=headers, json=rows, timeout=15)
        if resp.status_code not in (200, 201, 204):
            print(f"[OI SUPABASE] insert failed {resp.status_code}: {resp.text[:200]}")
    except Exception as e:
        print(f"[OI SUPABASE ERROR] {e}")


def oi_collector_loop():
    """Every OI_SCAN_INTERVAL_SECONDS: pull OI for all futures symbols, compute USD
    value (OI x price), batch-insert into Supabase. Respects the global API backoff."""
    print(f"OI collector started - logging open interest for all symbols every {OI_SCAN_INTERVAL_SECONDS // 60} min to Supabase")
    all_symbols = []
    while True:
        try:
            if api_backoff_active():
                time.sleep(30)
                continue
            if not all_symbols:
                all_symbols = get_futures_symbols() or []
            now_ms = int(time.time() * 1000)
            rows = []
            logged = 0
            for sym in all_symbols:
                if api_backoff_active():
                    break
                oi = get_open_interest(sym)
                if oi is not None:
                    price = get_current_price(sym)
                    oi_value = oi * price if price and price > 0 else 0.0
                    rows.append({"symbol": sym, "ts": now_ms, "open_interest": oi, "oi_value": oi_value})
                    logged += 1
                    if len(rows) >= OI_BATCH_INSERT:
                        supabase_insert_oi(rows)
                        rows = []
                time.sleep(OI_REQUEST_PAUSE)
            if rows:
                supabase_insert_oi(rows)
            print(f"[OI COLLECTOR] logged OI for {logged} symbols at {datetime.now(timezone.utc).strftime('%H:%M UTC')}")
        except Exception as e:
            print(f"[OI COLLECTOR ERROR] {e}")
        time.sleep(OI_SCAN_INTERVAL_SECONDS)
# ==================== END OI COLLECTOR ====================



# ---- 2026-10-02: T2 SHORT = Funding Squeeze Short (RR 1:2), wired after all helpers exist ----
if os.environ.get("REV2_FS_ON", "1") == "1":
    REV_T2["signal_fn"] = fs_check_signal
    REV_T2["side_only"] = "SELL"
    REV_T2["short_tp_r"] = FS_TP_R
    REV_T2["sl_cap_pct"] = FS_SL_CAP
    REV_T2["hold_seconds"] = 96 * 3600
    REV_T2["cooldown_s"] = 8 * 3600
    REV_T2["risk_usdt"] = float(os.environ.get("FS_RISK_USDT", 6.0))
    REV_T2["max_concurrent"] = int(os.environ.get("FS_MAX_CONCURRENT", 60))
    REV_T2["leverage"] = int(os.environ.get("FS_LEVERAGE", 3))   # a 25% stop must sit inside liquidation
    REV_T2["tp_limit"] = True
    REV_T2["cvd_filter"] = False
    REV_T2["range_regime"] = None

# ---- 2026-10-02: T3 LONG execution OFF; T5 LONG signal-only ----
if os.environ.get("REV3L_EXEC_ON", "0") != "1":
    REV_T3L["max_concurrent"] = 0
_t5l_sent = {}
def _t5l_signal_only(symbol, btc_ret, eng):
    sig = rev5l_check_signal(symbol, btc_ret, eng)
    if sig:
        now = time.time()
        if now - _t5l_sent.get(symbol, 0) > 24 * 3600:
            _t5l_sent[symbol] = now
            side, px, sl, tp = sig
            send_l_signal(f"T5 LONG signal (no order) {symbol} BUY entry {px} SL {round(sl, 8)} TP {round(tp, 8)}")
    return None
if os.environ.get("RD_EXEC_ON", "0") != "1":
    REV_T5L["signal_fn"] = _t5l_signal_only


# ---- 2026-10-02: engines that tested NEGATIVE are OFF (no new entries; open positions are still managed).
# Each can be turned back on with its env var set to 1.
for _name, _eng, _env in (("T1 (both legs)", "REV_T1", "T1_EXEC_ON"), ("T3 SHORT", "REV_T3", "T3S_EXEC_ON"),
                          ("T4 SHORT", "REV_T4", "T4S_EXEC_ON"), ("T5 SHORT", "REV_T5", "T5S_EXEC_ON"),
                          ("T5B SHORT", "REV_T5B", "T5B_EXEC_ON"), ("T6 SHORT", "REV_T6", "T6S_EXEC_ON")):
    if os.environ.get(_env, "0") != "1" and isinstance(globals().get(_eng), dict):
        globals()[_eng]["max_concurrent"] = 0

# ==================== 2026-10-05: FINAL SLOT MAP - only T1/T2/T3 trade ====================
# LONG : T1 = old T6 LONG (quiet base), T2 = old T7 LONG + BTC 24h <= -3% (TP 1R), T3 = old T4 LONG (SMC)
# SHORT: T1 = old T7 SHORT + fix C,      T2 = Funding Squeeze,                    T3 = S1 (Binance top-trader crowding)
# Everything else is OFF. Engines keep their internal tags/books/commands; only names and logic change.
SLOTMAP_ON = os.environ.get("SLOTMAP_ON", "1") == "1"

_orig_rev_symbol_busy = rev_symbol_busy
def _all_engine_dicts():
    return [v for k, v in list(globals().items())
            if k.startswith("REV_") and isinstance(v, dict) and isinstance(v.get("open"), dict)
            and isinstance(v.get("pending"), dict)]
def rev_symbol_busy(symbol, eng):
    """Cross-engine coin block over EVERY engine book (incl. spares and redefined descriptors)."""
    if _orig_rev_symbol_busy(symbol, eng):
        return True
    for e in _all_engine_dicts():
        if symbol in e["open"] or symbol in e["pending"]:
            return True
    return False

# ---- T2 LONG = T7 LONG Tier A + BTC 24h <= -3%, TP 1R ----
T2L_BTC24_MAX = float(os.environ.get("T2L_BTC24_MAX", -0.03))
T2L_TP_R      = float(os.environ.get("T2L_TP_R", 1.0))
_rev7l_tierA = REV_T7L["signal_fn"]
def rev7l_slot2_signal(symbol, btc_ret, eng):
    b24 = rev_btc_24h()
    if b24 is None or b24 > T2L_BTC24_MAX:          # only real dumps, not small 4h dips in a rally
        return None
    sig = _rev7l_tierA(symbol, btc_ret, eng)
    if not sig:
        return None
    side, px, sl, tp = sig
    return (side, px, sl, px + T2L_TP_R * (px - sl))

# ---- T1 SHORT = T7 SHORT + fix C ----
T1S_ATRP_MIN    = float(os.environ.get("T1S_ATRP_MIN", 0.015))
T1S_ENTRY_ATR   = float(os.environ.get("T1S_ENTRY_ATR", 0.5))    # limit 0.5xATR above the close
T1S_TP_R        = float(os.environ.get("T1S_TP_R", 3.0))
T1S_BREADTH_MAX = float(os.environ.get("T1S_BREADTH_MAX", 0.5))
_breadth_cache = {"ts": 0.0, "v": None}
def market_breadth_24h():
    """Share of liquid BingX perps (24h quote vol >= $2M) whose 24h change is positive. One ticker
    call, cached 10 min. None = unreadable (caller then skips, never guesses)."""
    now = time.time()
    if now - _breadth_cache["ts"] < 600:
        return _breadth_cache["v"]
    v = None
    try:
        r = requests.get(BASE_URL + "/openApi/swap/v2/quote/ticker", timeout=10).json()
        t = r.get("data", []) if isinstance(r, dict) else []
        up = n = 0
        for x in t if isinstance(t, list) else []:
            try:
                if float(x.get("quoteVolume", 0)) < 2e6:
                    continue
                n += 1
                up += 1 if float(x.get("priceChangePercent", 0)) > 0 else 0
            except Exception:
                continue
        v = up / n if n >= 20 else None
    except Exception as e:
        print(f"[BREADTH] {e}")
    _breadth_cache.update(ts=now, v=v)
    return v
_rev7s_base = REV_T7S["signal_fn"]
def rev7s_slot1_signal(symbol, btc_ret, eng):
    b24 = rev_btc_24h()
    if b24 is None or b24 < 0:                       # never short laggards while BTC is falling
        return None
    if not _btc_below_ema200_daily():                # bull regime: only when most coins are red
        br = market_breadth_24h()
        if br is None or br > T1S_BREADTH_MAX:
            return None
    sig = _rev7s_base(symbol, btc_ret, eng)
    if not sig:
        return None
    side, px, sl, tp = sig
    R = sl - px
    a = R / T7S_KATR if T7S_KATR else 0
    if a <= 0 or a / px < T1S_ATRP_MIN:
        return None
    lim = px + T1S_ENTRY_ATR * a                     # resting sell limit above the close
    return ("SELL", lim, lim + R, lim - T1S_TP_R * R)

# ---- T3 SHORT = S1: top-trader account crowding on a coin at the top of its range ----
S1_RATIO_MIN = float(os.environ.get("S1_RATIO_MIN", 2.96))
S1_POS_MIN   = float(os.environ.get("S1_POS_MIN", 0.767))
S1_ATRP_MIN  = float(os.environ.get("S1_ATRP_MIN", 0.0179))
S1_KATR      = float(os.environ.get("S1_KATR", 8.0))
S1_TP_R      = float(os.environ.get("S1_TP_R", 2.0))
_s1_cache = {}
def binance_top_account_ratio(symbol):
    """Binance USD-M top-trader ACCOUNT long/short ratio (5m). Public endpoint, cached 5 min."""
    bn = symbol.replace("-", "")
    c = _s1_cache.get(bn)
    if c and time.time() - c[0] < 300:
        return c[1]
    v = None
    try:
        r = requests.get("https://fapi.binance.com/futures/data/topLongShortAccountRatio",
                         params={"symbol": bn, "period": "5m", "limit": 1}, timeout=8).json()
        if isinstance(r, list) and r:
            v = float(r[-1]["longShortRatio"])
    except Exception as e:
        print(f"[S1 RATIO] {symbol} {e}")
    _s1_cache[bn] = (time.time(), v)
    return v
def s1_check_signal(symbol, btc_ret, eng):
    c = _closed_15m(symbol, 130)
    if c is None or len(c) < 110:
        return None
    px = cl(c[-1])
    w = c[-97:]
    hi_, lo_ = max(h(x) for x in w), min(l(x) for x in w)
    if px <= 0 or hi_ <= lo_ or (px - lo_) / (hi_ - lo_) < S1_POS_MIN:
        return None
    atrs = atr_series([h(x) for x in c], [l(x) for x in c], [cl(x) for x in c], REV_ATR_LEN)
    if not atrs or not atrs[-1] or atrs[-1] <= 0:
        return None
    a = atrs[-1]
    if a / px < S1_ATRP_MIN:
        return None
    if sum(cl(x) * v(x) for x in c[-96:]) < 2e6:
        return None
    ratio = binance_top_account_ratio(symbol)        # last, so Binance is only hit for real candidates
    if ratio is None or ratio < S1_RATIO_MIN:
        return None
    R = S1_KATR * a
    if R / px > 0.35:
        return None
    print(f"[TIGHT 3 SHORT/S1] {symbol} SELL ratio={ratio:.2f} pos={(px - lo_) / (hi_ - lo_):.2f} atrp={a / px * 100:.2f}%")
    return ("SELL", px, px + R, px - S1_TP_R * R)

if SLOTMAP_ON:
    # LONG slots
    REV_T6L["name"] = "TIGHT 1 LONG"
    REV_T7L["name"] = "TIGHT 2 LONG"
    REV_T7L["signal_fn"] = rev7l_slot2_signal
    REV_T7L["long_tp_r"] = T2L_TP_R
    REV_T4L["name"] = "TIGHT 3 LONG"
    # SHORT slots
    REV_T7S["name"] = "TIGHT 1 SHORT"
    REV_T7S["signal_fn"] = rev7s_slot1_signal
    REV_T7S["short_tp_r"] = T1S_TP_R
    REV_T7S["hold_seconds"] = 48 * 3600
    REV_T7S["fill_bars"] = int(os.environ.get("T1S_FILL_BARS", 16))   # resting limit lives 4h
    REV_T7S["tp_limit"] = True
    REV_T2["name"] = "TIGHT 2 SHORT"
    REV_T1S["name"] = "TIGHT 3 SHORT"
    REV_T1S["signal_fn"] = s1_check_signal
    REV_T1S["_enabled"] = os.environ.get("S1_ON", "1") == "1"
    REV_T1S["max_concurrent"] = int(os.environ.get("S1_MAX_CONCURRENT", 15)) if REV_T1S["_enabled"] else 0
    REV_T1S["risk_usdt"] = float(os.environ.get("S1_RISK_USDT", 3.0))
    REV_T1S["short_tp_r"] = S1_TP_R
    REV_T1S["hold_seconds"] = 48 * 3600
    REV_T1S["sl_cap_pct"] = 0.35
    REV_T1S["tp_limit"] = True
    # everything else OFF (no new entries; open positions are still managed)
    for _e in ("REV_T1", "REV_T3", "REV_T4", "REV_T5", "REV_T5B", "REV_T6", "REV_T3L", "REV_T5L"):
        if isinstance(globals().get(_e), dict):
            globals()[_e]["max_concurrent"] = 0
    REV_T5L["signal_fn"] = lambda symbol, btc_ret, eng: None    # T5 LONG signal-only messages also stop
    # disabled engines get an OFF label so their leftover positions are never confused with the new slots
    for _e in ("REV_T1", "REV_T3", "REV_T4", "REV_T5", "REV_T5B", "REV_T6", "REV_T3L", "REV_T5L"):
        if isinstance(globals().get(_e), dict) and not str(globals()[_e]["name"]).startswith("OFF"):
            globals()[_e]["name"] = "OFF " + str(globals()[_e]["name"])
    for _sp in (REV_T2S, REV_T4S, REV_T6S):
        _sp["_enabled"] = False
        _sp["max_concurrent"] = 0
    print("[SLOTMAP] LONG T1=quiet-base T2=crash-bounce(BTC24h<=-3%,TP1R) T3=SMC | "
          "SHORT T1=laggard-C T2=funding-squeeze T3=S1 | all other engines off")


# ==================== 2026-10-06: T4 LONG = OI Rally Long (runs on spare slot t2s) ====================
# Broad rally day (>= 84% of liquid coins green on 24h), coin open interest up >= 3% in 4h
# (from his own Supabase oi_history collector), quiet coin (ATR% <= 0.53%). LONG, SL 8xATR,
# TP 2R limit, 48h, cap 10, risk $3. When more coins qualify than free slots, the ones whose
# OI rose most go first. Measured Aug 10-Oct 4 2026: BingX 10.4/wk 77% +$64/wk at $6 risk.
T4O_BREADTH_MIN = float(os.environ.get("T4O_BREADTH_MIN", 0.84))
T4O_OI4H_MIN    = float(os.environ.get("T4O_OI4H_MIN", 0.03))
T4O_ATRP_MAX    = float(os.environ.get("T4O_ATRP_MAX", 0.0053))
T4O_KATR        = float(os.environ.get("T4O_KATR", 8.0))
T4O_TP_R        = float(os.environ.get("T4O_TP_R", 2.0))
_t4o = {"bucket": None, "top": {}}
def supabase_oi_change_4h(symbol):
    """OI value now vs ~4h ago from oi_history. None if the collector has no data."""
    if not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return None
    try:
        now_ms = int(time.time() * 1000)
        r = requests.get(SUPABASE_URL + "/rest/v1/oi_history",
                         headers={"apikey": SUPABASE_SERVICE_KEY, "Authorization": "Bearer " + SUPABASE_SERVICE_KEY},
                         params={"symbol": "eq." + symbol, "ts": "gte." + str(now_ms - 5 * 3600 * 1000),
                                 "select": "ts,oi_value", "order": "ts.asc"}, timeout=10)
        rows = r.json() if r.status_code == 200 else []
        rows = [x for x in rows if x.get("oi_value")]
        if len(rows) < 2:
            return None
        last = rows[-1]
        if now_ms - int(last["ts"]) > 3600 * 1000:
            return None
        past = [x for x in rows if int(x["ts"]) <= now_ms - 4 * 3600 * 1000]
        if not past:
            return None
        return float(last["oi_value"]) / float(past[-1]["oi_value"]) - 1.0
    except Exception as e:
        print(f"[T4 OI] {symbol} {e}")
        return None
def _t4o_refresh(eng):
    cands = []
    try:
        syms = get_liquid_symbols(get_futures_symbols(), min_quote_vol=REV_MIN_QUOTE_VOL, max_n=REV_MAX_SYMBOLS)
    except Exception as e:
        print(f"[T4 LONG] symbol list failed: {e}")
        return {}
    for sym in syms:
        if str(sym).startswith("NC") or rev_symbol_busy(sym, eng) or is_tokenized(sym) or coin_too_young(sym):
            continue
        c = _closed_15m(sym, 40)
        if c is None or len(c) < 30:
            continue
        px = cl(c[-1])
        atrs = atr_series([h(x) for x in c], [l(x) for x in c], [cl(x) for x in c], REV_ATR_LEN)
        if px <= 0 or not atrs or not atrs[-1] or atrs[-1] / px > T4O_ATRP_MAX:
            continue
        ch = supabase_oi_change_4h(sym)
        if ch is None or ch < T4O_OI4H_MIN:
            continue
        cands.append((ch, sym, px, atrs[-1]))
        time.sleep(0.05)
    cands.sort(reverse=True)
    free = max(0, eng["max_concurrent"] - len(eng["open"]) - len(eng["pending"]))
    top = {s: (p, a, ch) for ch, s, p, a in cands[:free]}
    print(f"[T4 LONG] rally day: {len(cands)} candidates, taking {len(top)}")
    return top
def t4o_check_signal(symbol, btc_ret, eng):
    br = market_breadth_24h()
    if br is None or br < T4O_BREADTH_MIN:
        return None
    bucket = int(time.time() // 900)
    if _t4o["bucket"] != bucket:
        _t4o["bucket"] = bucket
        _t4o["top"] = _t4o_refresh(eng)
    x = _t4o["top"].pop(symbol, None)
    if not x:
        return None
    px, a, ch = x
    R = T4O_KATR * a
    print(f"[TIGHT 4 LONG] {symbol} BUY oi4h={ch * 100:+.1f}% atrp={a / px * 100:.2f}% breadth={br:.2f}")
    return ("BUY", px, px - R, px + T4O_TP_R * R)

def slotmap_startup_report():
    time.sleep(180)
    try:
        for _ in range(3):
            g = revl_gate_state()
            if g != "UNKNOWN":
                break
            time.sleep(60)
        br = market_breadth_24h()
        bn = binance_top_account_ratio("BTC-USDT")
        oi = supabase_oi_change_4h("BTC-USDT")
        send_tg("\U0001F9ED SLOT MAP STATUS\n"
                f"Long gate: {g} (breadth sample {len(_revl_above_ema50)})\n"
                f"Market 24h green share: {('%.0f%%' % (br * 100)) if br is not None else 'n/a'}\n"
                f"Binance top-trader feed (T3 SHORT): {'OK' if bn is not None else 'NOT REACHABLE - T3 SHORT will not trade'}\n"
                f"Supabase OI feed (T4 LONG): {'OK' if oi is not None else 'NO DATA - T4 LONG will not trade'}\n"
                "LONG: T1 quiet-base | T2 crash-bounce | T3 SMC | T4 OI rally\n"
                "SHORT: T1 laggard | T2 funding squeeze | T3 S1")
    except Exception as e:
        print(f"[SLOTMAP REPORT] {e}")

if SLOTMAP_ON:
    REV_T2S["name"] = "TIGHT 4 LONG"
    REV_T2S["side_only"] = "BUY"
    REV_T2S["signal_fn"] = t4o_check_signal
    REV_T2S["_enabled"] = os.environ.get("T4O_ON", "1") == "1"
    REV_T2S["max_concurrent"] = int(os.environ.get("T4O_MAX_CONCURRENT", 10)) if REV_T2S["_enabled"] else 0
    REV_T2S["risk_usdt"] = float(os.environ.get("T4O_RISK_USDT", 3.0))
    REV_T2S["long_tp_r"] = T4O_TP_R
    REV_T2S["hold_seconds"] = 48 * 3600
    REV_T2S["sl_cap_pct"] = 0.10
    REV_T2S["tp_limit"] = True


# ==================== 2026-10-07: ZERO-TRADE FIX PACK ====================
# 1. Long-gate deadlock: the breadth sample was fed only by T1 LONG's own scans, which
#    run only while the gate is OPEN. One SHUT reading froze the sample and the gate
#    stayed SHUT until the next restart. The sample is now rebuilt every hour from a
#    fixed spread of liquid coins, independent of the gate and of any engine.
# 2. Every skipped / rejected order reaches Telegram (was Render log only).
# 3. 6-hourly "why no trades" report + /why on demand; /status shows the slot map.
# 4. T3 SHORT gets the Binance top-trader ratio through the Supabase Edge Function
#    `binance-ratio`, region picked automatically (Render's IP is blocked by Binance).
# 5. Adopted positions carry real margin and go back to their own engine book.
from collections import defaultdict as _dd

# ---------- counters ----------
_eng_stats = _dd(lambda: _dd(int))
_eng_stats_since = {"ts": time.time()}

def _st(eng, key, n=1):
    try:
        _eng_stats[eng.get("tag", "?") if isinstance(eng, dict) else str(eng)][key] += n
    except Exception:
        pass

_skip_sent = {}
_skip_hour = {"ts": 0.0, "n": 0}
SKIP_TG_REPEAT_S = int(os.environ.get("SKIP_TG_REPEAT_SECONDS", 6 * 3600))
SKIP_TG_MAX_PER_HOUR = int(os.environ.get("SKIP_TG_MAX_PER_HOUR", 12))

def _skip_note(eng, symbol, reason, detail):
    """Count the skip and tell Telegram (same coin+reason at most once per 6h, max 12/h)."""
    _st(eng, "skip_" + reason)
    try:
        now = time.time()
        k = (eng.get("tag", "?"), symbol, reason)
        if now - _skip_sent.get(k, 0) < SKIP_TG_REPEAT_S:
            return
        if now - _skip_hour["ts"] > 3600:
            _skip_hour.update(ts=now, n=0)
        if _skip_hour["n"] >= SKIP_TG_MAX_PER_HOUR:
            return
        _skip_sent[k] = now
        _skip_hour["n"] += 1
        send_tg(f"⛔ {eng.get('name', '?')} {symbol} NOT PLACED - {reason}\n{detail}")
    except Exception as e:
        print(f"[SKIP NOTE] {e}")

def _wrap_signal_counter(eng):
    f = eng.get("signal_fn")
    if f is None or getattr(f, "_counted", False):
        return
    def _w(symbol, btc_ret, e, _f=f):
        _st(e, "scanned")
        try:
            s = _f(symbol, btc_ret, e)
        except Exception:
            _st(e, "sig_errors")
            raise
        if s:
            _st(e, "signals")
        return s
    _w._counted = True
    eng["signal_fn"] = _w

# ---------- live slot map ----------
_SLOTS = [
    ("LONG T1",  "quiet base (beta<0.9, 30d base, >EMA50)",  "REV_T6L", "rev6l_auto_enabled"),
    ("LONG T2",  "crash bounce (BTC 24h <= -3%)",            "REV_T7L", "rev7l_auto_enabled"),
    ("LONG T3",  "SMC dip sweep",                            "REV_T4L", "rev4l_auto_enabled"),
    ("LONG T4",  "OI rally (>=84% green, OI 4h >= +3%)",     "REV_T2S", None),
    ("SHORT T1", "laggard C",                                "REV_T7S", "rev7s_auto_enabled"),
    ("SHORT T2", "funding squeeze (bear gate)",              "REV_T2",  "rev2_auto_enabled"),
    ("SHORT T3", "S1 top-trader crowding (Binance ratio)",   "REV_T1S", None),
]

def _slot_engines():
    out = []
    for slot, desc, g, flag in _SLOTS:
        e = globals().get(g)
        if isinstance(e, dict):
            on = bool(globals().get(flag, True)) if flag else True
            out.append((slot, desc, e, on))
    return out

for _s_slot, _s_desc, _s_eng, _s_on in _slot_engines():
    _wrap_signal_counter(_s_eng)

def _adopt_engine(tag, is_long, entry, sl):
    """Engine that should manage a re-adopted position. Owner-map tag first (live engine
    preferred on tag clashes); else a LONG with a >=20% stop can only be T1 LONG (30%
    stop); else None -> generic adopt tracker."""
    if tag:
        cands = [e for e in _all_engine_dicts() if e.get("tag") == tag]
        cands.sort(key=lambda e: 0 if e.get("max_concurrent", 0) > 0 else 1)
        if cands:
            return cands[0]
    try:
        if is_long and entry > 0 and abs(entry - sl) / entry >= 0.20:
            return REV_T6L
    except Exception:
        pass
    return None

# ---------- 1. long-gate breadth: hourly rebuild, gate-independent ----------
REVL_BREADTH_REFRESH = int(os.environ.get("REVL_BREADTH_REFRESH_SECONDS", 3600))
REVL_BREADTH_SAMPLE = int(os.environ.get("REVL_BREADTH_SAMPLE", 150))
_breadth_meta = {"ts": 0.0, "n": 0, "errs": 0, "tried": 0}
_breadth_lock = _threading.Lock()

def _revl_note_breadth(above):
    """No-op since 2026-10-07: engine scans no longer feed the sample (that feed is what
    froze the gate shut). The hourly rebuild owns the sample."""
    return None

def _revl_rebuild_breadth():
    """Share of liquid coins whose last daily close is above their daily EMA50, from an
    even spread of up to REVL_BREADTH_SAMPLE liquid coins (not just the first listed)."""
    if not _breadth_lock.acquire(blocking=False):
        return _breadth_meta["n"]
    global _revl_above_ema50
    try:
        if api_backoff_active():
            print("[LONG GATE] breadth rebuild skipped - API backoff active")
            return 0
        syms = get_liquid_symbols(get_futures_symbols() or [], min_quote_vol=REV_MIN_QUOTE_VOL,
                                  max_n=600, exclude_top_n=0) or []
        syms = [s for s in syms if not str(s).startswith("NC") and not is_tokenized(s)]
        if len(syms) > REVL_BREADTH_SAMPLE:
            step = len(syms) / float(REVL_BREADTH_SAMPLE)
            syms = [syms[int(i * step)] for i in range(REVL_BREADTH_SAMPLE)]
        vals, errs = [], 0
        for s in syms:
            if api_backoff_active():
                break
            try:
                c = get_candles(s, limit=REVL_BREADTH_BARS, interval="4h")
                if not c:
                    errs += 1
                    continue
                cls = _revl_daily_from_4h(c)
                if len(cls) < 60:
                    continue
                vals.append(1 if cls[-1] > _revl_ema(cls[-60:], 50) else 0)
            except Exception:
                errs += 1
            time.sleep(0.2)
        _breadth_meta.update(ts=time.time(), n=len(vals), errs=errs, tried=len(syms))
        if len(vals) >= 40:
            _revl_above_ema50 = deque(vals, maxlen=400)     # atomic swap, readers never see it empty
            _revl_gate["ts"] = 0                            # re-evaluate the gate on next read
        print(f"[LONG GATE] breadth rebuilt from {len(vals)}/{len(syms)} coins ({errs} errors), "
              f"above EMA50 = {sum(vals) / len(vals) * 100 if vals else 0:.0f}%")
        return len(vals)
    finally:
        _breadth_lock.release()

def _revl_warm_breadth():
    return _revl_rebuild_breadth()

def breadth_refresh_loop():
    time.sleep(60)
    while True:
        try:
            _revl_rebuild_breadth()
        except Exception as e:
            print(f"[LONG GATE] breadth rebuild failed: {e}")
        time.sleep(REVL_BREADTH_REFRESH)

# ---------- 4. Binance top-trader ratio through Supabase ----------
S1_RATIO_FN = os.environ.get("S1_RATIO_FN", "binance-ratio")
S1_REGIONS = [r.strip() for r in os.environ.get(
    "S1_REGIONS", "eu-central-1,ap-southeast-1,eu-west-3,eu-west-2,ap-northeast-1,ap-southeast-2").split(",") if r.strip()]
S1_ROUTE_RECHECK_S = int(os.environ.get("S1_ROUTE_RECHECK_SECONDS", 6 * 3600))
_s1r = {"mode": None, "region": None, "ts": 0.0, "errors": {}}
_s1fn_cache = {}
_binance_ratio_direct = binance_top_account_ratio

def _s1_direct_probe():
    try:
        r = requests.get("https://fapi.binance.com/futures/data/topLongShortAccountRatio",
                         params={"symbol": "BTCUSDT", "period": "5m", "limit": 1}, timeout=8)
        if r.status_code != 200:
            return None, f"HTTP {r.status_code}"
        j = r.json()
        if isinstance(j, list) and j:
            return float(j[-1]["longShortRatio"]), None
        return None, "empty"
    except Exception as e:
        return None, str(e)[:60]

def _s1_fn_get(symbols, region):
    """-> ({BNSYMBOL: ratio}, error). ({}, err) if every symbol failed, (None, err) on HTTP failure."""
    try:
        url = SUPABASE_URL + "/functions/v1/" + S1_RATIO_FN
        h = {"apikey": SUPABASE_SERVICE_KEY, "Authorization": "Bearer " + SUPABASE_SERVICE_KEY,
             "x-region": region}
        r = requests.get(url, params={"symbols": ",".join(symbols)}, headers=h, timeout=15)
        if r.status_code != 200:
            return None, f"HTTP {r.status_code} {r.text[:60]}"
        j = r.json()
        out, errs = {}, []
        for d in j.get("data", []) or []:
            if d.get("ratio") is not None:
                out[str(d.get("symbol"))] = float(d["ratio"])
            else:
                errs.append(f"Binance {d.get('status')} {str(d.get('error', ''))[:50]}")
        return out, (errs[0] if errs and not out else None)
    except Exception as e:
        return None, str(e)[:60]

def s1_pick_route():
    errs = {}
    v, e = _s1_direct_probe()
    if v is not None:
        _s1r.update(mode="direct", region=None, ts=time.time(), errors={})
        print("[S1 ROUTE] Binance reachable directly")
        return
    errs["direct"] = e
    if not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        errs["supabase"] = "SUPABASE_URL / SUPABASE_SERVICE_KEY not set"
    else:
        for reg in S1_REGIONS:
            out, e2 = _s1_fn_get(["BTCUSDT"], reg)
            if out and out.get("BTCUSDT") is not None:
                _s1r.update(mode="fn", region=reg, ts=time.time(), errors=errs)
                print(f"[S1 ROUTE] Binance ratio via Supabase {reg}")
                return
            errs[reg] = e2 or "no ratio"
    _s1r.update(mode=None, region=None, ts=time.time(), errors=errs)
    print(f"[S1 ROUTE] Binance ratio NOT reachable: {errs}")

def s1_route_text():
    if _s1r["mode"] == "direct":
        return "OK (direct)"
    if _s1r["mode"] == "fn":
        return f"OK (via Supabase {_s1r['region']})"
    if not _s1r["ts"]:
        return "not checked yet"
    errs = "; ".join(f"{k}: {v}" for k, v in _s1r["errors"].items())
    return "NOT REACHABLE - T3 SHORT will not trade (" + errs[:400] + ")"

def binance_top_account_ratio(symbol):
    """Binance USD-M top-trader ACCOUNT long/short ratio (5m), direct or via Supabase."""
    bn = symbol.replace("-", "")
    if _s1r["mode"] is None and time.time() - _s1r["ts"] > 900:
        s1_pick_route()
    if _s1r["mode"] == "direct":
        return _binance_ratio_direct(symbol)
    if _s1r["mode"] != "fn":
        return None
    c = _s1fn_cache.get(bn)
    if c and time.time() - c[0] < 300:
        return c[1]
    out, e = _s1_fn_get([bn], _s1r["region"])
    if out is None:
        print(f"[S1 RATIO] {symbol} via {_s1r['region']} failed: {e} - re-picking route")
        _s1r.update(mode=None, ts=0.0)
        return None
    v = out.get(bn)
    _s1fn_cache[bn] = (time.time(), v)
    return v

def s1_route_loop():
    time.sleep(20)
    while True:
        try:
            s1_pick_route()
        except Exception as e:
            print(f"[S1 ROUTE] {e}")
        time.sleep(S1_ROUTE_RECHECK_S)

# ---------- 3. reports ----------
def _btc_4h():
    try:
        c = get_candles("BTC-USDT", limit=20, interval="15m")
        if not c or len(c) < 18:
            return None
        cs = [cl(x) for x in c]
        return cs[-1] / cs[-17] - 1.0
    except Exception:
        return None

def _fmt_pct(x):
    return "n/a" if x is None else f"{x * 100:+.1f}%"

def _slot_condition(slot):
    """What the slot needs to fire, with the live reading."""
    try:
        if slot == "LONG T1":
            g = revl_gate_state()
            br = _revl_gate.get("breadth")
            return f"needs long gate OPEN - now {g} (coins above EMA50 {br * 100:.0f}%)" if br is not None else f"needs long gate OPEN - now {g}"
        if slot == "LONG T2":
            return f"needs BTC 24h <= {T2L_BTC24_MAX * 100:.0f}% - now {_fmt_pct(rev_btc_24h())}"
        if slot == "LONG T3":
            return f"needs a coin -20% in 24h + BTC 4h <= -0.6% - BTC 4h now {_fmt_pct(_btc_4h())}"
        if slot == "LONG T4":
            b = market_breadth_24h()
            return f"needs >= {T4O_BREADTH_MIN * 100:.0f}% coins green - now {('%.0f%%' % (b * 100)) if b is not None else 'n/a'}"
        if slot == "SHORT T1":
            b = market_breadth_24h()
            return (f"needs BTC 24h >= 0 and <= {T1S_BREADTH_MAX * 100:.0f}% coins green - now BTC {_fmt_pct(rev_btc_24h())}, "
                    f"green {('%.0f%%' % (b * 100)) if b is not None else 'n/a'}")
        if slot == "SHORT T2":
            return "bear gate " + ("OPEN" if (not FS_REGIME_GATE or fs_regime_allows()) else "CLOSED (bull) - idle by design")
        if slot == "SHORT T3":
            return "Binance ratio " + s1_route_text()
    except Exception as e:
        return f"condition unreadable ({e})"
    return ""

def why_report_text(reset=False):
    hrs = (time.time() - _eng_stats_since["ts"]) / 3600.0
    L = [f"\U0001F50E WHY NO TRADES - last {hrs:.1f}h"]
    off = []
    for slot, desc, e, on in _slot_engines():
        s = _eng_stats.get(e.get("tag", "?"), {})
        skips = {k[5:]: v for k, v in s.items() if k.startswith("skip_") and v}
        sk = ", ".join(f"{k} {v}" for k, v in skips.items()) or "none"
        state = "ON" if on else "OFF"
        if not on:
            off.append(slot)
        if e.get("max_concurrent", 0) <= 0:
            state = "DISABLED (cap 0)"
        L.append(f"\n{slot} {desc} [{state}] open {len(e['open'])}/{e.get('max_concurrent', 0)} pending {len(e['pending'])}\n"
                 f"  checked {s.get('scanned', 0)} | signals {s.get('signals', 0)} | filled {s.get('fills', 0)} | "
                 f"unfilled {s.get('unfilled', 0)} | skipped: {sk}"
                 + (f" | signal errors {s.get('sig_errors', 0)}" if s.get('sig_errors') else "")
                 + f"\n  {_slot_condition(slot)}")
    if off:
        L.append("\n⚠️ OFF since restart: " + ", ".join(off) + " - send /start")
    if api_backoff_active():
        L.append(f"\n⚠️ API BACKOFF ACTIVE - {int(_api_backoff_until - time.time())}s left (all scans paused)")
    if reset:
        _eng_stats.clear()
        _eng_stats_since["ts"] = time.time()
    return "\n".join(L)

WHY_REPORT_S = int(os.environ.get("WHY_REPORT_SECONDS", 6 * 3600))

def why_report_loop():
    time.sleep(1800)
    while True:
        try:
            send_tg(why_report_text(reset=True))
        except Exception as e:
            print(f"[WHY REPORT] {e}")
        time.sleep(WHY_REPORT_S)

def slotmap_status_text():
    L = ["===== NITI BOT STATUS (slot map) ====="]
    for slot, desc, e, on in _slot_engines():
        state = ("ON" if on else "OFF - send /start") if e.get("max_concurrent", 0) > 0 else "DISABLED"
        L.append(f"{slot} {desc}: {state} | open {len(e['open'])}/{e.get('max_concurrent', 0)} | "
                 f"pending {len(e['pending'])} | risk ${e.get('risk_usdt', 0)}")
    try:
        g = revl_gate_state()
        br = _revl_gate.get("breadth")
        age = (time.time() - _breadth_meta["ts"]) / 60 if _breadth_meta["ts"] else None
        L.append(f"Long gate: {g} | above EMA50 {('%.0f%%' % (br * 100)) if br is not None else 'n/a'} of "
                 f"{len(_revl_above_ema50)} coins" + (f", refreshed {age:.0f}m ago" if age is not None else ""))
    except Exception as ex:
        L.append(f"Long gate: unreadable ({ex})")
    b = market_breadth_24h()
    L.append(f"Market 24h green: {('%.0f%%' % (b * 100)) if b is not None else 'n/a'} | BTC 24h {_fmt_pct(rev_btc_24h())}")
    L.append("T2 SHORT bear gate: " + ("OPEN" if (not FS_REGIME_GATE or fs_regime_allows()) else "CLOSED"))
    L.append("Binance ratio (T3 SHORT): " + s1_route_text())
    try:
        fr, eq = get_available_margin(), get_balance()
        L.append(f"Margin: free ${fr if fr is not None else 'n/a'} | equity ${eq if eq is not None else 'n/a'} | "
                 f"bot in use ${rev_margin_in_use():.2f} of budget ${((eq or 0) * REV_MARGIN_BUDGET_PCT):.2f}")
    except Exception as ex:
        L.append(f"Margin: unreadable ({ex})")
    live_ids = {id(e) for _, _, e, _ in _slot_engines()}
    old = [f"{e['name']} {len(e['open'])}" for e in _all_engine_dicts()
           if id(e) not in live_ids and len(e.get("open", {}))]
    if old:
        L.append("Old engines still managing positions: " + ", ".join(old))
    if api_backoff_active():
        L.append(f"API BACKOFF ACTIVE - {int(_api_backoff_until - time.time())}s remaining")
    return "\n".join(L)

def slotmap_startup_report():
    time.sleep(180)
    try:
        for _ in range(3):
            if revl_gate_state() != "UNKNOWN":
                break
            time.sleep(60)
        oi = supabase_oi_change_4h("BTC-USDT")
        send_tg("\U0001F9ED SLOT MAP STATUS\n" + slotmap_status_text().split("\n", 1)[1] +
                f"\nSupabase OI feed (T4 LONG): {'OK' if oi is not None else 'NO DATA - T4 LONG will not trade'}"
                "\n/why = what each engine checked, signalled, filled or skipped")
    except Exception as e:
        print(f"[SLOTMAP REPORT] {e}")



# ============================================================================
# ============================================================================
# 2026-10-11  N-SERIES BUILD
#   N1  = 12h volume-zone retest on 40 majors              (LIVE, real orders)
#   N2  = 1d big-candle retest on top-150 liquid non-majors (LIVE, real orders)
#   T-series (every REV_* engine) = SIGNAL-ONLY: signal -> @fazzsignal_bot DM,
#        paper trade tracked by the bot -> Niti Paper channel (TG_PAPER_CHAT_ID)
#   Follow Up = S/R / structure / trendline break alerts -> TG_MANUAL_CHAT_ID
#   Journal (TG_JOURNAL_CHAT_ID) = N1 + N2 only.
#   State (N books, paper books, owner map) persisted in Supabase table bot_state,
#   falling back to /tmp if the table does not exist yet.
# ============================================================================
import statistics as _stats

TG_PAPER_ID = os.environ.get("TG_PAPER_CHAT_ID")
TG_MANUAL_ID = os.environ.get("TG_MANUAL_CHAT_ID")

# ---------------------------------------------------------------- Telegram
_tg_lock = _threading.Lock()
_tg_last = {"ts": 0.0}


def _tg_post(token, cid, text):
    """One Telegram send with pacing, 429 back-off and up to 4 attempts. True on success."""
    if not token or not cid:
        print(f"[TG] no token/chat - message dropped: {str(text)[:120]}")
        return False
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    for attempt in range(4):
        try:
            with _tg_lock:
                gap = 0.4 - (time.time() - _tg_last["ts"])
                if gap > 0:
                    time.sleep(gap)
                r = requests.post(url, json={"chat_id": cid, "text": text,
                                             "disable_web_page_preview": True}, timeout=15)
                _tg_last["ts"] = time.time()
            if r.status_code == 200:
                try:
                    if r.json().get("ok"):
                        return True
                except Exception:
                    return True
            if r.status_code == 429:
                try:
                    ra = int(r.json().get("parameters", {}).get("retry_after", 5))
                except Exception:
                    ra = 5
                print(f"[TG 429] retry in {ra}s (chat {cid})")
                time.sleep(min(ra, 60) + 1)
                continue
            print(f"[TG FAIL] HTTP {r.status_code} chat {cid}: {r.text[:200]}")
            if r.status_code in (400, 403, 404):
                return False          # bad chat id / bot not admin - retrying will not help
        except Exception as e:
            print(f"[TG ERROR] attempt {attempt + 1}: {e}")
        time.sleep(2 + attempt * 2)
    return False


def _tg_chunks(text, limit=3900):
    text = str(text)
    if len(text) <= limit:
        return [text]
    out, cur = [], ""
    for line in text.split("\n"):
        while len(line) > limit:
            if cur:
                out.append(cur); cur = ""
            out.append(line[:limit]); line = line[limit:]
        if len(cur) + len(line) + 1 > limit:
            out.append(cur); cur = line
        else:
            cur = (cur + "\n" + line) if cur else line
    if cur:
        out.append(cur)
    return out


# 2026-12-25 (Faisal): kept engines are renumbered; NS = short only, NL = long only, N = both sides.
# Only what Telegram shows changes. Code keys, order tags, saved books, logs and the journal keep the old names,
# so the history of every engine stays in one piece: NS1 = N3, N2 = N5, NS3 = N6B (paper).
N_NEW_NAME = {"N3": "NS1", "N5": "N2", "N6B": "NS3", "N1": "old N1", "N2": "old N2",
              "/n3": "/ns1", "/n5": "/n2"}
_N_NAME_RE = __import__("re").compile(r"(?<![A-Za-z0-9_])(?:N6B|N1|N2|N3|N5)(?![A-Za-z0-9])|/n[35](?=_|\b)")


def n_names(msg):
    return _N_NAME_RE.sub(lambda m: N_NEW_NAME.get(m.group(0), m.group(0)), str(msg))


def send_tg(msg, chat_id=None):
    ok = True
    msg = n_names(msg)
    for ch in _tg_chunks(msg):
        ok = _tg_post(TG_TOKEN, chat_id or TG_CHAT_ID, ch) and ok
    return ok


def send_journal(msg):
    if TG_JOURNAL_ID:
        send_tg(msg, chat_id=TG_JOURNAL_ID)


def send_paper(msg):
    if TG_PAPER_ID:
        send_tg(msg, chat_id=TG_PAPER_ID)
    else:
        print("[PAPER] TG_PAPER_CHAT_ID not set: " + str(msg)[:200])


def send_followup(msg):
    if TG_MANUAL_ID:
        send_tg(msg, chat_id=TG_MANUAL_ID)
    else:
        print("[FOLLOW UP] TG_MANUAL_CHAT_ID not set: " + str(msg)[:200])


def send_l_signal(msg):
    """Signal-only DM (@fazzsignal_bot): L1/L2/SMC and now every T-series engine."""
    for ch in _tg_chunks(msg):
        _tg_post(L_TG_TOKEN, L_TG_CHAT_ID, ch)


# ---------------------------------------------------------------- order logging
# Every exchange order call is printed to the Render log with its result.
_o_place_market = place_market_order
_o_place_sl = place_sl_order
_o_place_tp = place_tp_order
_o_place_tp_limit = place_tp_limit_order
_o_cancel = cancel_order


def place_market_order(symbol, side, qty, pos_side):
    r = _o_place_market(symbol, side, qty, pos_side)
    print(f"[ORDER] MARKET {symbol} {side} {pos_side} qty={qty} -> {r}")
    return r


def place_sl_order(symbol, close_side, pos_side, sl_price, qty):
    r = _o_place_sl(symbol, close_side, pos_side, sl_price, qty)
    print(f"[ORDER] SL {symbol} {close_side} {pos_side} stop={sl_price} qty={qty} -> {r}")
    return r


def place_tp_order(symbol, close_side, pos_side, tp_price, qty):
    r = _o_place_tp(symbol, close_side, pos_side, tp_price, qty)
    print(f"[ORDER] TP-MKT {symbol} {close_side} {pos_side} stop={tp_price} qty={qty} -> {r}")
    return r


def place_tp_limit_order(symbol, close_side, pos_side, tp_price, qty):
    r = _o_place_tp_limit(symbol, close_side, pos_side, tp_price, qty)
    print(f"[ORDER] TP-LIMIT {symbol} {close_side} {pos_side} px={tp_price} qty={qty} -> {r}")
    return r


def cancel_order(symbol, order_id):
    r = _o_cancel(symbol, order_id)
    print(f"[ORDER] CANCEL {symbol} {order_id} -> {str(r)[:160]}")
    return r


# ---------------------------------------------------------------- persistent state
STATE_TABLE = os.environ.get("STATE_TABLE", "bot_state")
_state_info = {"ok": None, "warned": False, "err": ""}


def _state_file(key):
    return f"/tmp/niti_state_{key}.json"


def _sb_headers():
    return {"apikey": SUPABASE_SERVICE_KEY, "Authorization": "Bearer " + SUPABASE_SERVICE_KEY,
            "Content-Type": "application/json"}


_STATE_GUARD = ("np_books", "nv_books", "switches")   # 2026-12-24: never overwrite these on Supabase before they were read once
_state_unread = set()
_state_dirty = set()        # saves Supabase did not take; state_retry_loop sends the latest copy again


def state_get(key, default=None, tries=8):
    """2026-12-24: retries a network failure (a timeout at start-up used to hand back an EMPTY book, which was then saved
    over the real one)."""
    if SUPABASE_URL and SUPABASE_SERVICE_KEY and _state_info["ok"] is not False:
        for n_ in range(tries):
            try:
                r = requests.get(f"{SUPABASE_URL}/rest/v1/{STATE_TABLE}",
                                 params={"key": f"eq.{key}", "select": "value"},
                                 headers=_sb_headers(), timeout=15)
                if r.status_code == 200:
                    _state_info["ok"] = True
                    _state_unread.discard(key)
                    rows = r.json()
                    if rows:
                        return rows[0].get("value", default)
                    return default
                if r.status_code >= 500 or r.status_code == 429:
                    raise RuntimeError(f"HTTP {r.status_code} {r.text[:80]}")
                _state_info["ok"] = False
                _state_info["err"] = f"HTTP {r.status_code} {r.text[:120]}"
                print(f"[STATE] Supabase table {STATE_TABLE} not usable: {_state_info['err']}")
                break
            except Exception as e:
                _state_info["err"] = str(e)[:120]
                print(f"[STATE GET {key}] try {n_ + 1}/{tries}: {e}")
                if n_ + 1 < tries:
                    time.sleep(3)
        else:
            if key in _STATE_GUARD:
                _state_unread.add(key)
                print(f"[STATE GET {key}] NOT READ - Supabase writes for it are held back until it is read")
    try:
        with open(_state_file(key)) as fh:
            return json.load(fh)
    except Exception:
        return default


def state_put(key, value):
    try:
        with open(_state_file(key), "w") as fh:
            json.dump(value, fh)
    except Exception as e:
        print(f"[STATE FILE {key}] {e}")
    if key in _state_unread:
        return False
    if SUPABASE_URL and SUPABASE_SERVICE_KEY and _state_info["ok"] is not False:
        try:
            h = _sb_headers()
            h["Prefer"] = "resolution=merge-duplicates,return=minimal"
            r = requests.post(f"{SUPABASE_URL}/rest/v1/{STATE_TABLE}", params={"on_conflict": "key"},
                              headers=h, json=[{"key": key, "value": value,
                                                "updated_at": datetime.now(timezone.utc).isoformat()}],
                              timeout=15)
            if r.status_code in (200, 201, 204):
                _state_info["ok"] = True
                _state_dirty.discard(key)
                return True
            if r.status_code >= 500 or r.status_code in (408, 429):
                # 2027-01-01: one HTTP 500 used to switch saving off until the next restart; now it is retried
                _state_dirty.add(key)
                print(f"[STATE PUT {key}] HTTP {r.status_code} - will retry")
                return False
            _state_info["ok"] = False
            _state_info["err"] = f"HTTP {r.status_code} {r.text[:120]}"
            print(f"[STATE PUT {key}] {_state_info['err']}")
        except Exception as e:
            _state_dirty.add(key)
            print(f"[STATE PUT {key}] {e}")
    return False


def state_retry_loop():
    """2026-12-24: JOE (N7) was opened while Supabase was down and its book entry was lost at the next restart."""
    while True:
        time.sleep(45)
        for key in list(_state_dirty):
            if BOT_STOPPING["on"]:
                return
            try:
                with open(_state_file(key)) as fh:
                    v_ = json.load(fh)
                if state_put(key, v_):
                    print(f"[STATE] {key} saved on retry")
            except Exception as e:
                print(f"[STATE RETRY {key}] {e}")


def state_status_text():
    if _state_info["ok"] is True:
        return f"Supabase {STATE_TABLE} OK"
    if _state_info["ok"] is False:
        return f"Supabase {STATE_TABLE} NOT usable ({_state_info['err']}) - using /tmp, lost on redeploy"
    return "not checked yet"


# owner map now survives a redeploy (was /tmp only)
_owner_put_ts = {"ts": 0.0}


def _owner_map_note(eng):
    try:
        tag = eng.get("tag", "?")
        label = eng.get("name", "?")
        for t in list(eng.get("open", {}).values()):
            sym = t.get("symbol")
            if sym:
                _owner_map[sym] = {"tag": tag, "label": label}
        if time.time() - _owner_put_ts["ts"] < 300:
            return
        _owner_put_ts["ts"] = time.time()
        state_put("owner_map", _owner_map)
    except Exception as e:
        print(f"[OWNER MAP WRITE] {e}")


def _owner_map_load():
    m = state_get("owner_map", None)
    if isinstance(m, dict):
        return m
    return {}


# ---------------------------------------------------------------- quieter Telegram
def _skip_note(eng, symbol, reason, detail):
    """2026-10-11: skips are counted (see /why) and logged, no longer sent to Telegram."""
    _st(eng, "skip_" + reason)
    print(f"[SKIP] {eng.get('name', '?')} {symbol} {reason}: {detail}")


def why_report_loop():
    """2026-10-11: the 6-hourly report is gone (Telegram noise). /why still answers on demand."""
    while True:
        time.sleep(86400)


# ---------------------------------------------------------------- helpers
MAJ40 = ["BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "ADA", "LTC", "BCH", "LINK", "DOT", "AVAX", "TRX",
         "ETC", "XLM", "ATOM", "UNI", "NEAR", "FIL", "APT", "ARB", "OP", "SUI", "AAVE", "INJ", "TON",
         "HBAR", "ICP", "SHIB", "PEPE", "WLD", "TIA", "SEI", "RNDR", "RENDER", "ALGO", "VET", "MKR",
         "LDO", "CRV"]
_MAJ_SET = set(MAJ40)


def _coin_base(sym):
    b = str(sym).upper().split("-")[0].replace("USDT", "")
    return b.replace("1000", "")          # identical to the backtest's ism()


def is_major(sym):
    return _coin_base(sym) in _MAJ_SET


_price_prec = {}
_price_prec_ts = {"ts": 0.0}


def _load_price_prec():
    if time.time() - _price_prec_ts["ts"] < 6 * 3600 and _price_prec:
        return
    try:
        r = requests.get(BASE_URL + "/openApi/swap/v2/quote/contracts", timeout=10).json()
        for c in r.get("data", []) or []:
            try:
                _price_prec[c["symbol"]] = int(c.get("pricePrecision", 6))
                symbol_min_qty[c["symbol"]] = float(c.get("tradeMinQuantity", 0) or 0)
            except Exception:
                pass
        _price_prec_ts["ts"] = time.time()
    except Exception as e:
        print(f"[PRICE PREC] {e}")


def px_round(sym, x):
    _load_price_prec()
    p = _price_prec.get(sym)
    if p is None:
        p = 6 if x >= 0.01 else 10
    return round(float(x), p)


def get_order_info(order_id, symbol):
    """{status, avg, executed} for one order, or None on failure."""
    try:
        params = build_signed_params({"symbol": symbol, "orderId": order_id})
        r = requests.get(BASE_URL + "/openApi/swap/v2/trade/order", params=params,
                         headers={"X-BX-APIKEY": API_KEY}, timeout=10).json()
        od = r.get("data", {}).get("order", {}) or {}
        if not od:
            return None
        return {"status": str(od.get("status", "")).upper(),
                "avg": float(od.get("avgPrice", 0) or 0),
                "executed": float(od.get("executedQty", 0) or 0)}
    except Exception as e:
        print(f"[ORDER INFO {symbol} {order_id}] {e}")
        return None


def place_limit_entry(symbol, side, pos_side, price, qty):
    url = BASE_URL + "/openApi/swap/v2/trade/order"
    params = build_signed_params({
        "symbol": symbol, "side": side, "positionSide": pos_side,
        "type": "LIMIT", "price": px_round(symbol, price), "quantity": qty, "timeInForce": "GTC",
    })
    r = requests.post(url, params=params, headers={"X-BX-APIKEY": API_KEY}, timeout=10).json()
    oid = r.get("data", {}).get("order", {}).get("orderId", "N/A")
    print(f"[ORDER] LIMIT-ENTRY {symbol} {side} {pos_side} px={px_round(symbol, price)} qty={qty} -> {oid if oid != 'N/A' else r}")
    return oid, r


def get_income_pnl(symbol, start_ms):
    """2026-12-09: BingX posts the REALIZED_PNL income row a few seconds after a close. Called right after a
    market close, the old version summed only fees/funding (BTW N2 +$0.55 journalled as +$0.03, HBAR -$2.9 as
    -$0.03). Now: retry up to 3x (4 s apart) until a realized-PnL row exists; without one return None so the
    caller uses its price-based estimate."""
    for _try in range(3):
        v, has_real = _get_income_pnl_once(symbol, start_ms)
        if v is not None and has_real:
            return v
        time.sleep(4)
    return None


def _get_income_pnl_once(symbol, start_ms):
    """(total, has_realized_row) or (None, False) on failure."""
    try:
        params = build_signed_params({"symbol": symbol, "startTime": int(start_ms),
                                      "endTime": int(time.time() * 1000) + 60000, "limit": 1000})
        r = requests.get(BASE_URL + "/openApi/swap/v2/user/income", params=params,
                         headers={"X-BX-APIKEY": API_KEY}, timeout=10).json()
        rows = r.get("data")
        if not isinstance(rows, list):
            return None
        tot, seen, real = 0.0, False, False
        for x in rows:
            if str(x.get("symbol")) != symbol:
                continue
            _it = str(x.get("incomeType", "")).upper()
            if "REALIZED" in _it or "LIQUID" in _it or "CLOSE" in _it or "INSURANCE" in _it:
                real = True
            # 2026-12-07: liquidation losses come under their own income type (HBAR N6 liquidation was
            # journalled as -$0.03). Count everything on the symbol except transfers / bonuses.
            if not any(w in _it for w in ("TRANSFER", "BONUS", "COUPON", "TRIAL", "WELFARE", "AIRDROP")):
                tot += float(x.get("income", 0) or 0)
                seen = True
        return (tot if seen else None), real
    except Exception as e:
        print(f"[INCOME {symbol}] {e}")
        return None, False


def _closed_only(cs, bar_ms):
    now = time.time() * 1000
    return [c for c in cs if _bar_ms(c) and _bar_ms(c) + bar_ms <= now]


def _agg_12h(c4):
    """12h bars from closed 4h bars, aligned to 00:00/12:00 UTC, complete groups only
    (exactly how the backtest built them)."""
    groups = {}
    for c in c4:
        t = _bar_ms(c)
        groups.setdefault(t // 43200000, []).append(c)
    out = []
    for g in sorted(groups):
        b = sorted(groups[g], key=_bar_ms)
        if len(b) != 3:
            continue
        out.append({"time": g * 43200000, "open": o(b[0]), "high": max(h(x) for x in b),
                    "low": min(l(x) for x in b), "close": cl(b[-1]),
                    "qv": sum(cl(x) * v(x) for x in b)})
    return out


def _bars_arrays(bars):
    O = [float(b["open"]) for b in bars]
    H = [float(b["high"]) for b in bars]
    L = [float(b["low"]) for b in bars]
    C = [float(b["close"]) for b in bars]
    Q = [float(b["qv"]) if "qv" in b else float(b["close"]) * float(b["volume"]) for b in bars]
    T = [int(b["time"]) for b in bars]
    return T, O, H, L, C, Q


def _positions_map():
    """{(symbol, LONG|SHORT): amt} or None if the call failed."""
    try:
        params = build_signed_params({})
        r = requests.get(BASE_URL + "/openApi/swap/v2/user/positions", params=params,
                         headers={"X-BX-APIKEY": API_KEY}, timeout=10).json()
        if not isinstance(r.get("data"), list):
            return None
        out = {}
        for p in r["data"]:
            amt = abs(float(p.get("positionAmt", 0) or 0))
            if amt > 0:
                out[(p.get("symbol", ""), (p.get("positionSide", "") or "").upper())] = amt
        return out
    except Exception as e:
        print(f"[POSITIONS MAP] {e}")
        return None


# pre-existing bug: L paper tracking called an undefined get_last_price (NameError, swallowed)
get_last_price = get_current_price


# ---- pure signal maths (verified against the backtest generator) ----
# ---- pure N1/N2 signal maths (shared by the bot tail and the offline equivalence test) ----
def _n_atr(h, l, c):
    n = len(c)
    tr = [h[0] - l[0]] + [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])) for i in range(1, n)]
    atr = [None] * n
    if n < 15:
        return atr
    a = sum(tr[:14]) / 14.0
    for i in range(14, n):
        a = (a * 13 + tr[i]) / 14.0
        atr[i] = a
    return atr


def _n_pb(c, i, n_bb=20):
    """Bollinger %B of close i over the last n_bb closes (sample std, like pandas)."""
    if i + 1 < n_bb:
        return None
    w = c[i - n_bb + 1:i + 1]
    m = sum(w) / n_bb
    var = sum((x - m) ** 2 for x in w) / (n_bb - 1)
    sd = var ** 0.5
    if sd <= 0:
        return None
    return (c[i] - (m - 2 * sd)) / (4 * sd)


def n_signal_at(o, h, l, c, qv, i, vm, zf, liqbars, bb, atr=None):
    """Signal on CLOSED bar i, identical to the backtest generator (gen6/gen7 + BB filter).
    Returns dict(side, entry, sl, R, atr) or None."""
    n = len(c)
    if n < 40 or i < 22:
        return None
    if atr is None:
        atr = _n_atr(h, l, c)
    a = atr[i]
    if a is None or a <= 0:
        return None
    va = sum(qv[i - 20:i]) / 20.0
    liq = sum(qv[max(0, i - liqbars + 1):i + 1])
    rng = h[i] - l[i]
    body = abs(c[i] - o[i])
    if not (liq >= 2e6 and rng > 0 and body >= 0.5 * rng and rng >= a and va > 0 and qv[i] >= vm * va
            and c[i] != o[i]):
        return None
    d = 1 if c[i] > o[i] else -1
    E = c[i] - zf * (c[i] - o[i])
    SL = o[i] - d * 0.25 * a
    R = abs(E - SL)
    if R <= 0 or R / E > 0.4 or R / E < 0.005:
        return None
    if bb:
        pb = _n_pb(c, i)
        if pb is None:
            return None
        pbd = pb if d == 1 else 1 - pb
        if not (pbd <= 1):
            return None
    return {"side": "BUY" if d == 1 else "SELL", "entry": E, "sl": SL, "R": R, "atr": a}


# ============================================================================
# N1 / N2 ENGINES (live, real orders)
# Backtest-identical signal maths (verified bar-for-bar against the research generator:
# 0 mismatches over 1,754 N1 and 12,065 N2 historical signals).
# Exit = 50% at +1R (resting limit) then stop to entry; the other 50% trails k x ATR from
# the best price, updated at each candle close; time stop after H candles.
# ============================================================================
N_LOCK = _threading.RLock()
N_SCAN_GRACE_S = int(os.environ.get("N_SCAN_GRACE_SECONDS", 3600))   # never place a signal older than this
N_PENDING_EXTRA = int(os.environ.get("N_PENDING_EXTRA", 4))          # resting limits allowed beyond the open cap
N_REQ_PAUSE = float(os.environ.get("N_REQ_PAUSE", 0.12))


def _n_desc(tag, name, tf, bar_ms, vm, zf, trail, pp, W, H, liqbars, bb, risk, cap, lev):
    return {
        "tag": tag, "name": name, "tf": tf, "bar_ms": bar_ms, "vm": vm, "zf": zf, "trail": trail,
        "pp": pp, "W": W, "H": H, "liqbars": liqbars, "bb": bb,
        "risk_usdt": float(os.environ.get(f"{tag.upper()}_RISK_USD", risk)),
        "max_concurrent": int(os.environ.get(f"{tag.upper()}_MAX_OPEN", cap)),
        "leverage": int(os.environ.get(f"{tag.upper()}_LEVERAGE", lev)),
        "pending": {}, "open": {}, "done": {}, "last_scan_bar": None, "last_scan_note": "",
    }


N1_ENG = _n_desc("n1", "N1", "12h", 43200000, 1.5, 0.33, 2.0, 1.0, 10, 60, 2, True, 6.0, 6, 10)
N_ENGINES = [N1_ENG]          # N2 is the separate daily extreme-mover engine below (tail X2)
# 2026-12-25 (Faisal: "n1 n2 n7 bad, egula remove kore slot khali koro"): no new N1 / N2 / N7 trade, live or paper.
# Trades already open keep their exchange stop and exit rules until they close. N3, N5 and N6B are untouched.
N_REMOVED = {"N1", "N2", "N7"}
print(f"[N] removed engines, slots empty: {sorted(N_REMOVED)}")
N_CTRL = {"n1": AUTO_RESUME_ON_START, "n2": AUTO_RESUME_ON_START}
N_CLOSED = []          # closed N trades (persisted), for the daily/weekly reports
N2_UNIVERSE_N = int(os.environ.get("N2_UNIVERSE_TOP", 150))


def n_save():
    try:
        with N_LOCK:
            books = {e["tag"]: {"pending": e["pending"], "open": e["open"], "done": e["done"]}
                     for e in N_ENGINES}
        state_put("n_books", books)
    except Exception as ex:
        print(f"[N SAVE] {ex}")


def n_load():
    books = state_get("n_books", {}) or {}
    with N_LOCK:
        for e in N_ENGINES:
            b = books.get(e["tag"]) or {}
            e["pending"] = dict(b.get("pending") or {})
            e["open"] = dict(b.get("open") or {})
            e["done"] = dict(b.get("done") or {})
        N_CLOSED[:] = list(state_get("n_closed", []) or [])
    print(f"[N] state loaded: N1 open {len(N1_ENG['open'])} pending {len(N1_ENG['pending'])} | "
          f"closed {len(N_CLOSED)}")


def n_all_symbols():
    with N_LOCK:
        s = set()
        for e in N_ENGINES:
            s.update(e["open"].keys())
            s.update(e["pending"].keys())
        return s


_orig_all_open_symbols = all_open_symbols


def all_open_symbols():
    """Every symbol held by any engine, now including N1/N2 books (so the startup adopt,
    T-series paper and other engines never touch an N coin)."""
    s = set(_orig_all_open_symbols())
    try:
        s |= n_all_symbols()
    except Exception:
        pass
    return s


# ---------------------------------------------------------------- daily candle cache
_dc = {"day": None, "data": {}, "qv24": {}, "busy": False}
_dc_lock = _threading.Lock()
DC_MIN_QV24 = float(os.environ.get("DAILY_CACHE_MIN_QV24", 300_000))


def _ticker_map():
    try:
        r = requests.get(BASE_URL + "/openApi/swap/v2/quote/ticker", timeout=10).json()
        out = {}
        for t in r.get("data", []) or []:
            try:
                out[t.get("symbol", "")] = t
            except Exception:
                pass
        return out
    except Exception as e:
        print(f"[TICKER] {e}")
        return {}


def _clean_symbol(s):
    return ("USDT" in s and not is_tokenized(s) and not is_tokenized_stock(s)
            and not str(s).startswith("NC"))


def daily_cache_refresh(force=False):
    """Closed 1d candles (+ quote volume) for every listed coin with >= $300k 24h volume.
    Shared by N2 (universe + signals) and Follow Up (1d alerts). Once per UTC day."""
    day = int(time.time() // 86400)
    if _dc["day"] == day and not force:
        return True
    if not _dc_lock.acquire(blocking=False):
        while _dc["busy"]:
            time.sleep(5)
        return _dc["day"] == day
    try:
        _dc["busy"] = True
        tick = _ticker_map()
        syms = [s for s in (get_futures_symbols() or []) if _clean_symbol(s)]
        qv24 = {}
        for s in syms:
            try:
                qv24[s] = float(tick.get(s, {}).get("quoteVolume", 0) or 0)
            except Exception:
                qv24[s] = 0.0
        want = [s for s in syms if qv24.get(s, 0) >= DC_MIN_QV24 or is_major(s)]
        data, errs = {}, 0
        for s in want:
            while api_backoff_active():
                time.sleep(30)
            try:
                cs = _closed_only(get_candles(s, limit=130, interval="1d") or [], 86400000)
                if cs:
                    data[s] = [{"time": _bar_ms(c), "open": o(c), "high": h(c), "low": l(c),
                                "close": cl(c), "qv": cl(c) * v(c)} for c in cs]
            except Exception:
                errs += 1
            time.sleep(N_REQ_PAUSE)
        _dc["data"], _dc["qv24"], _dc["day"] = data, qv24, day
        print(f"[DAILY CACHE] {len(data)} coins cached ({errs} errors)")
        return True
    finally:
        _dc["busy"] = False
        _dc_lock.release()


def n2_universe(target_ts):
    """Top-N coins by median daily quote volume over the 90 days BEFORE the signal day
    (min 30 days), majors removed - same as the backtest's rolling(90).median().shift(1)."""
    meds = []
    lo = target_ts - 90 * 86400000
    for s, bars in _dc["data"].items():
        vals = [b["qv"] for b in bars if lo <= b["time"] < target_ts]
        if len(vals) >= 30:
            meds.append((s, _stats.median(vals)))
    meds.sort(key=lambda x: x[1], reverse=True)
    top = [s for s, _ in meds[:N2_UNIVERSE_N]]
    return [s for s in top if not is_major(s)]


def n_bars(eng, sym):
    if eng["tf"] == "12h":
        c4 = _closed_only(get_candles(sym, limit=720, interval="4h") or [], 14400000)
        return _agg_12h(c4)
    bars = _dc["data"].get(sym)
    if bars:
        return bars
    cs = _closed_only(get_candles(sym, limit=130, interval="1d") or [], 86400000)
    return [{"time": _bar_ms(c), "open": o(c), "high": h(c), "low": l(c), "close": cl(c),
             "qv": cl(c) * v(c)} for c in cs]


# ---------------------------------------------------------------- N1 long gate
# 2026-10-11 (4h-resolution re-test): N1 takes LONGS only while BTC's last closed daily
# close is above its daily EMA50. Bear +$3.4 -> +$5.0/wk, bear halves -35/+150 -> -4/+172.
N1_LONG_GATE = os.environ.get("N1_LONG_GATE", "1") == "1"
_btc_gate = {"day": None, "open": True}


def _ewm_adjusted(vals, span):
    """pandas ewm(span).mean() with adjust=True (the backtest's definition)."""
    a = 2.0 / (span + 1.0)
    num = den = 0.0
    out = []
    for x in vals:
        num = x + (1 - a) * num
        den = 1.0 + (1 - a) * den
        out.append(num / den)
    return out


def n1_long_gate_open(bar_ts):
    day_open = int(bar_ts) // 86400000 * 86400000          # the day the 12h signal bar is in
    if _btc_gate["day"] == day_open:
        return _btc_gate["open"]
    try:
        cs = [c for c in (get_candles("BTC-USDT", limit=400, interval="1d") or [])
              if _bar_ms(c) + 86400000 <= day_open]             # days fully closed before it
        if len(cs) < 60:
            return True
        closes = [cl(c) for c in cs]
        e = _ewm_adjusted(closes, 50)
        ok = closes[-1] > e[-1]
        _btc_gate.update(day=day_open, open=ok)
        print(f"[N1 GATE] BTC daily close {closes[-1]:.0f} vs EMA50 {e[-1]:.0f} -> longs {'ON' if ok else 'OFF'}")
        return ok
    except Exception as ex:
        print(f"[N1 GATE] {ex}")
        return True


# ---------------------------------------------------------------- scanning
def n_scan(eng, bar_ts):
    """Signals on the candle that opened at bar_ts and has just closed."""
    tag, name = eng["tag"], eng["name"]
    if eng["tf"] == "12h":
        # BTC is left out of N1: it is N2's hedge instrument (one BTC LONG position on BingX)
        universe = [s for s in (get_futures_symbols() or []) if is_major(s) and _clean_symbol(s)
                    and _coin_base(s) != "BTC"]
    else:
        universe = n2_universe(bar_ts)
    pos = _positions_map()
    if pos is None:
        print(f"[{name}] positions unavailable - scan postponed")
        return False
    held = {s for (s, _ps) in pos.keys()} | set(_orig_all_open_symbols())
    fired = checked = 0
    for sym in universe:
        if api_backoff_active():
            print(f"[{name}] API backoff - scan postponed")
            return False
        with N_LOCK:
            if sym in eng["open"] or sym in eng["pending"]:
                continue
            other = any(sym in e["open"] or sym in e["pending"] for e in N_ENGINES if e is not eng)
        if other or sym in held:
            continue
        try:
            bars = n_bars(eng, sym)
        except Exception as ex:
            print(f"[{name} BARS {sym}] {ex}")
            continue
        if eng["tf"] == "12h":
            time.sleep(N_REQ_PAUSE)
        if not bars or int(bars[-1]["time"]) != int(bar_ts):
            continue
        checked += 1
        T, O, H, L, C, Q = _bars_arrays(bars)
        sig = n_signal_at(O, H, L, C, Q, len(C) - 1, eng["vm"], eng["zf"], eng["liqbars"], eng["bb"])
        if not sig:
            continue
        key = f"{sym}|{bar_ts}"
        if key in eng["done"]:
            continue
        if sig["side"] == "BUY" and eng["tag"] == "n1" and N1_LONG_GATE and not n1_long_gate_open(bar_ts):
            print(f"[{name}] {sym} LONG skipped - BTC below daily EMA50 (long gate)")
            _st(eng, "skip_btcgate")
            eng["done"][key] = time.time()
            continue
        with N_LOCK:
            n_open, n_pend = len(eng["open"]), len(eng["pending"])
        if n_open >= eng["max_concurrent"] or n_open + n_pend >= eng["max_concurrent"] + N_PENDING_EXTRA:
            print(f"[{name}] {sym} signal skipped - cap (open {n_open}, pending {n_pend})")
            _st(eng, "skip_cap")
            eng["done"][key] = time.time()
            continue
        res = n_place(eng, sym, sig, bar_ts)
        eng["done"][key] = time.time()
        if res:
            fired += 1
    # prune old signal keys
    cut = time.time() - 40 * 86400
    eng["done"] = {k: t for k, t in eng["done"].items() if t >= cut}
    eng["last_scan_note"] = (f"{datetime.now(timezone.utc).strftime('%m-%d %H:%M')} UTC: "
                             f"{checked} coins checked, {fired} order(s) placed")
    print(f"[{name} SCAN] bar {bar_ts} universe {len(universe)} checked {checked} placed {fired}")
    n_save()
    return True


def n_place(eng, sym, sig, bar_ts):
    name = eng["name"]
    try:
        side = sig["side"]
        E, SL, R = sig["entry"], sig["sl"], sig["R"]
        d = 1 if side == "BUY" else -1
        pos_side = "LONG" if d == 1 else "SHORT"
        close_side = "SELL" if d == 1 else "BUY"
        px = get_current_price(sym)
        if px and ((d == 1 and px <= SL) or (d == -1 and px >= SL)):
            print(f"[{name}] {sym} price {px} already beyond SL {SL} - skip")
            _st(eng, "skip_gap")
            return None
        prec = symbol_precision.get(sym, 4)
        qty = round(eng["risk_usdt"] / R, prec)
        if qty <= 0:
            print(f"[{name}] {sym} qty rounds to 0 - skip")
            _st(eng, "skip_qty0")
            return None
        lev = safe_leverage(sym, eng["leverage"], R / E)
        set_leverage_api(sym, lev)
        margin = qty * E / lev
        avail = get_available_margin()
        if avail is not None and avail < margin * 1.05:
            print(f"[{name}] {sym} margin skip - need ${margin:.2f}, free ${avail:.2f}")
            _st(eng, "skip_margin")
            return None
        if not depth_ok(sym, E, SL, qty, side):
            print(f"[{name}] {sym} depth skip")
            _st(eng, "skip_depth")
            return None
        oid, raw = place_limit_entry(sym, side, pos_side, E, qty)
        if oid == "N/A":
            _st(eng, "skip_rejected")
            send_tg(f"⚠️ {name} {sym} order rejected by BingX: {str(raw)[:200]}")
            return None
        rec = {"order_id": oid, "symbol": sym, "side": side, "pos_side": pos_side,
               "close_side": close_side, "entry": E, "sl": SL, "R": R, "qty": qty, "lev": lev,
               "margin_used": round(margin, 2), "placed_ts": time.time(), "bar_ts": int(bar_ts),
               "expire_ts": (int(bar_ts) + (eng["W"] + 1) * eng["bar_ms"]) / 1000.0,
               "atr": sig["atr"]}
        with N_LOCK:
            eng["pending"][sym] = rec
        _st(eng, "placed")
        print(f"[{name}] {sym} {pos_side} LIMIT {E} SL {SL} qty {qty} lev {lev}x margin ${margin:.2f} "
              f"(valid until {datetime.fromtimestamp(rec['expire_ts'], timezone.utc).strftime('%m-%d %H:%M')} UTC)")
        n_save()
        return oid
    except Exception as ex:
        print(f"[{name} PLACE {sym}] {ex}")
        return None


def n_scan_loop():
    """Fires each engine's scan just after its candle closes (N1 every 12h, N2 daily)."""
    time.sleep(45)
    while True:
        try:
            now_ms = int(time.time() * 1000)
            for eng in N_ENGINES:
                bm = eng["bar_ms"]
                boundary = now_ms // bm * bm           # close of the last candle
                bar_ts = boundary - bm                 # its open time
                delay = 90 if eng["tf"] == "12h" else 240
                age_s = (now_ms - boundary) / 1000.0
                if eng["last_scan_bar"] == bar_ts or age_s < delay:
                    continue
                if age_s > N_SCAN_GRACE_S:
                    eng["last_scan_bar"] = bar_ts      # too old (restart) - wait for the next candle
                    continue
                if not N_CTRL.get(eng["tag"]) or str(eng["tag"]).upper() in N_REMOVED:
                    eng["last_scan_bar"] = bar_ts
                    continue
                if eng["tf"] == "1d":
                    daily_cache_refresh()
                if n_scan(eng, bar_ts):
                    eng["last_scan_bar"] = bar_ts
        except Exception as ex:
            print(f"[N SCAN LOOP] {ex}")
        time.sleep(30)


# ---------------------------------------------------------------- order / trade management
def _n_cancel_quiet(sym, oid):
    if oid and oid != "N/A":
        try:
            cancel_order(sym, oid)
        except Exception:
            pass


def n_on_fill(eng, sym, p, fill_px, qty_exec):
    name = eng["name"]
    prec = symbol_precision.get(sym, 4)
    qty = round(float(qty_exec), prec)
    if qty <= 0:
        with N_LOCK:
            eng["pending"].pop(sym, None)
        return
    fill = float(fill_px or p["entry"])
    d = 1 if p["side"] == "BUY" else -1
    E, R, SL = p["entry"], p["R"], p["sl"]
    sl_id = place_sl_guarded(sym, p["close_side"], p["pos_side"], px_round(sym, SL), qty)
    if sl_id is None:
        try:
            place_market_order(sym, p["close_side"], qty, p["pos_side"])
        except Exception as ex:
            print(f"[{name} EMERGENCY CLOSE {sym}] {ex}")
        send_tg(f"⚠️ {name} {sym} {p['pos_side']}: SL could not be placed - position closed at market (no naked risk).")
        with N_LOCK:
            eng["pending"].pop(sym, None)
        n_save()
        return
    half = round(qty / 2.0, prec)
    rem = round(qty - half, prec)
    tp1 = E + d * eng["pp"] * R
    tp1_id = None
    if half > 0 and rem > 0:
        tp1_id = place_tp_limit_order(sym, p["close_side"], p["pos_side"], px_round(sym, tp1), half)
        if not tp1_id or tp1_id == "N/A":
            time.sleep(1)
            tp1_id = place_tp_limit_order(sym, p["close_side"], p["pos_side"], px_round(sym, tp1), half)
        if not tp1_id or tp1_id == "N/A":
            tp1_id = place_tp_order(sym, p["close_side"], p["pos_side"], px_round(sym, tp1), half)
        if not tp1_id or tp1_id == "N/A":
            tp1_id = None           # managed softly from price below
    else:
        half, rem = 0.0, qty
    bm = eng["bar_ms"]
    now_ms = int(time.time() * 1000)
    fill_bar = now_ms // bm * bm
    t = {"symbol": sym, "side": p["side"], "pos_side": p["pos_side"], "close_side": p["close_side"],
         "entry": E, "entry_fill": fill, "sl": SL, "R": R, "qty": qty, "half_qty": half, "rem_qty": rem,
         "tp1": tp1, "tp1_id": tp1_id, "tp1_done": False, "tp1_px": None, "sl_id": sl_id,
         "stp": SL, "best": E, "open_ts": time.time(), "fill_bar": fill_bar, "last_bar_done": fill_bar - bm,
         "max_hold_ms": fill_bar + (eng["H"] + 1) * bm, "lev": p.get("lev"),
         "margin_used": round(qty * fill / max(p.get("lev") or 1, 1), 2), "gone": 0, "exit_reason": "",
         "risk_usdt": eng["risk_usdt"]}
    with N_LOCK:
        eng["open"][sym] = t
        eng["pending"].pop(sym, None)
    _st(eng, "fills")
    print(f"[{name}] FILLED {sym} {p['pos_side']} @ {fill} qty {qty} | SL {SL} | TP1 {tp1} ({half})")
    send_tg(f"✅ {name} {sym} {p['pos_side']} FILLED\n"
            f"Entry {px_round(sym, fill)} | SL {px_round(sym, SL)} | TP1 50% {px_round(sym, tp1)}\n"
            f"Risk ${eng['risk_usdt']:.0f} | {p.get('lev')}x | margin ${t['margin_used']:.2f}")
    n_save()


def n_manage_pending(eng, pos):
    name = eng["name"]
    for sym, p in list(eng["pending"].items()):
        info = get_order_info(p["order_id"], sym)
        if info is None:
            continue
        st = info["status"]
        if st == "FILLED":
            n_on_fill(eng, sym, p, info["avg"] or p["entry"], info["executed"] or p["qty"])
            continue
        if st in ("CANCELLED", "CANCELED", "EXPIRED", "REJECTED", "FAILED"):
            if info["executed"] > 0:
                n_on_fill(eng, sym, p, info["avg"] or p["entry"], info["executed"])
            else:
                print(f"[{name}] {sym} limit is {st} on BingX - dropped")
                with N_LOCK:
                    eng["pending"].pop(sym, None)
                n_save()
            continue
        cap_full = len(eng["open"]) >= eng["max_concurrent"]
        if time.time() >= p["expire_ts"] or cap_full:
            _n_cancel_quiet(sym, p["order_id"])
            time.sleep(1)
            info2 = get_order_info(p["order_id"], sym) or info
            if info2["executed"] > 0:
                n_on_fill(eng, sym, p, info2["avg"] or p["entry"], info2["executed"])
            else:
                why = "cap full" if cap_full else "not filled in time"
                print(f"[{name}] {sym} limit cancelled - {why}")
                _st(eng, "unfilled")
                with N_LOCK:
                    eng["pending"].pop(sym, None)
                n_save()


def _n_close_market(eng, sym, t, pos, reason):
    amt = pos.get((sym, t["pos_side"]), 0) if pos else 0
    if amt <= 0:
        amt = t["rem_qty"] if t["tp1_done"] else t["qty"]
    t["exit_reason"] = reason
    place_market_order(sym, t["close_side"], amt, t["pos_side"])
    print(f"[{eng['name']}] {sym} market close ({reason}) qty {amt}")


def n_move_stop(eng, sym, t, new_stp, pos):
    d = 1 if t["side"] == "BUY" else -1
    px = get_current_price(sym)
    if px and ((d == 1 and px <= new_stp) or (d == -1 and px >= new_stp)):
        _n_close_market(eng, sym, t, pos, "trail")
        t["stp"] = new_stp
        n_save()
        return
    amt = pos.get((sym, t["pos_side"]), 0) if pos else 0
    if amt <= 0:
        amt = t["rem_qty"] if t["tp1_done"] else t["qty"]
    new_id = place_sl_guarded(sym, t["close_side"], t["pos_side"], px_round(sym, new_stp), amt)
    if new_id is None:
        print(f"[{eng['name']}] {sym} could not move stop to {new_stp} - old stop kept")
        if not t.get("move_warned"):
            t["move_warned"] = True
            send_tg(f"⚠️ {eng['name']} {sym}: stop could not be moved to {px_round(sym, new_stp)} - old stop still active.")
        return
    _n_cancel_quiet(sym, t.get("sl_id"))
    t["sl_id"] = new_id
    t["stp"] = new_stp
    print(f"[{eng['name']}] {sym} stop moved to {new_stp} (qty {amt})")
    n_save()


def n_manage_open(eng, pos):
    name = eng["name"]
    now_ms = int(time.time() * 1000)
    bm = eng["bar_ms"]
    for sym, t in list(eng["open"].items()):
        d = 1 if t["side"] == "BUY" else -1
        present = pos.get((sym, t["pos_side"]), 0) > 0
        if not present:
            t["gone"] = t.get("gone", 0) + 1
            if t["gone"] >= 2:
                n_finalize(eng, sym, t)
            continue
        t["gone"] = 0
        E, R = t["entry"], t["R"]
        # ---- 50% at +1R
        if not t["tp1_done"] and t["half_qty"] > 0:
            hit = False
            if t.get("tp1_id"):
                info = get_order_info(t["tp1_id"], sym)
                if info and (info["status"] == "FILLED" or info["executed"] >= t["half_qty"] * 0.999):
                    hit = True
                    t["tp1_px"] = info["avg"] or t["tp1"]
            else:
                px = get_current_price(sym)
                if px and ((d == 1 and px >= t["tp1"]) or (d == -1 and px <= t["tp1"])):
                    place_market_order(sym, t["close_side"], t["half_qty"], t["pos_side"])
                    hit = True
                    t["tp1_px"] = px
            if hit:
                t["tp1_done"] = True
                print(f"[{name}] {sym} 50% closed at +1R ({t['tp1_px']}) - stop to entry")
                be = max(t["stp"], E) if d == 1 else min(t["stp"], E)
                n_move_stop(eng, sym, t, be, pos)
                continue
        # ---- trailing stop on each closed candle
        cur_bar = now_ms // bm * bm
        if cur_bar - bm > t["last_bar_done"] and time.time() - t.get("trail_try", 0) >= 300:
            t["trail_try"] = time.time()
            try:
                bars = n_bars(eng, sym) if eng["tf"] == "12h" else _closed_only(
                    [{"time": _bar_ms(c), "open": o(c), "high": h(c), "low": l(c), "close": cl(c),
                      "qv": cl(c) * v(c)} for c in (get_candles(sym, limit=130, interval="1d") or [])], bm)
                if bars:
                    T, O, H, L, C, Q = _bars_arrays(bars)
                    atr = _n_atr(H, L, C)
                    stp, best = t["stp"], t["best"]
                    for j in range(len(T)):
                        if T[j] < t["fill_bar"] or T[j] <= t["last_bar_done"] or T[j] + bm > now_ms:
                            continue
                        best = max(best, H[j]) if d == 1 else min(best, L[j])
                        if atr[j] and ((d == 1 and best >= E + R) or (d == -1 and best <= E - R)):
                            cand = best - d * eng["trail"] * atr[j]
                            stp = max(stp, cand) if d == 1 else min(stp, cand)
                        t["last_bar_done"] = T[j]
                    if t["tp1_done"]:
                        stp = max(stp, E) if d == 1 else min(stp, E)
                    t["best"] = best
                    if (d == 1 and stp > t["stp"] + 0.05 * R) or (d == -1 and stp < t["stp"] - 0.05 * R):
                        n_move_stop(eng, sym, t, stp, pos)
                    else:
                        n_save()
            except Exception as ex:
                print(f"[{name} TRAIL {sym}] {ex}")
        # ---- time stop
        if now_ms >= t["max_hold_ms"] and not t.get("time_closed"):
            t["time_closed"] = True
            _n_close_market(eng, sym, t, pos, "time")
            n_save()


def n_finalize(eng, sym, t):
    name = eng["name"]
    d = 1 if t["side"] == "BUY" else -1
    _n_cancel_quiet(sym, t.get("sl_id"))
    if not t.get("tp1_done"):
        _n_cancel_quiet(sym, t.get("tp1_id"))
    exit_px = 0.0
    try:
        if t.get("sl_id"):
            exit_px = get_fill_price(t["sl_id"], sym, 0.0)
    except Exception:
        pass
    if not exit_px:
        exit_px = get_current_price(sym) or t["entry_fill"]
    pnl = get_income_pnl(sym, t["open_ts"] * 1000 - 120000)
    est = False
    if pnl is None:
        est = True
        ef = t["entry_fill"]
        if t.get("tp1_done"):
            pnl = d * ((t.get("tp1_px") or t["tp1"]) - ef) * t["half_qty"] + d * (exit_px - ef) * t["rem_qty"]
        else:
            pnl = d * (exit_px - ef) * t["qty"]
        pnl -= 0.0006 * ef * t["qty"]
    risk = t.get("risk_usdt") or eng["risk_usdt"]
    r_mult = pnl / risk if risk else 0.0
    emoji = "✅" if r_mult > 0.05 else ("❌" if r_mult < -0.05 else "➖")
    days = (time.time() - t["open_ts"]) / 86400.0
    if t.get("exit_reason") == "time":
        how = f"সময়সীমা ({eng['H']} candle) শেষে বন্ধ"
    elif t.get("tp1_done"):
        trail_moved = (d == 1 and t["stp"] > t["entry"] * 1.0005) or (d == -1 and t["stp"] < t["entry"] * 0.9995)
        how = "৫০% বন্ধ +1R-এ, বাকি ৫০% " + ("trailing-এ বন্ধ" if trail_moved else "entry-তে বন্ধ (breakeven)")
    else:
        moved = (d == 1 and t["stp"] > t["sl"]) or (d == -1 and t["stp"] < t["sl"])
        how = "trailing stop-এ বন্ধ" if moved else "SL-এ বন্ধ"
    sign = "+" if pnl >= 0 else "-"
    pnl_s = f"{sign}${abs(pnl):.2f}"
    r_s = f"{r_mult:+.1f}R"
    send_journal(f"{emoji} {name} · {sym} · {t['pos_side']}\n"
                 f"Entry {px_round(sym, t['entry_fill'])} → Exit {px_round(sym, exit_px)}\n"
                 f"{how}\n"
                 f"PnL {pnl_s} ({r_s}) · {days:.1f} দিন" + (" (আনুমানিক)" if est else "") + "\n"
                 "Niti Journal")
    send_tg(f"{emoji} {name} {sym} {t['pos_side']} closed {pnl_s} ({r_s})")
    with N_LOCK:
        N_CLOSED.append({"tag": eng["tag"], "symbol": sym, "side": t["pos_side"], "pnl": round(pnl, 2),
                         "r": round(r_mult, 2), "open_ts": t["open_ts"], "close_ts": time.time()})
        eng["open"].pop(sym, None)
        closed = N_CLOSED[-2000:]
    state_put("n_closed", closed)
    _st(eng, "closed")
    print(f"[{name}] CLOSED {sym} {t['pos_side']} pnl {pnl:.2f} ({r_mult:+.2f}R) {how}")
    n_save()


def n_manage_loop():
    time.sleep(30)
    while True:
        try:
            have = any(e["pending"] or e["open"] for e in N_ENGINES)
            if have:
                pos = _positions_map()
                if pos is not None:
                    for eng in N_ENGINES:
                        n_manage_pending(eng, pos)
                        n_manage_open(eng, pos)
        except Exception as ex:
            print(f"[N MANAGE] {ex}")
        time.sleep(60)


def n_startup_verify():
    """After a restart: every open N trade must still have a stop on BingX."""
    for eng in N_ENGINES:
        for sym, t in list(eng["open"].items()):
            try:
                sl_id, sl_px, _tid, _tpx = get_open_orders_for(sym)
                if sl_id is None:
                    pos = _positions_map() or {}
                    if pos.get((sym, t["pos_side"]), 0) > 0:
                        print(f"[{eng['name']}] {sym} had no stop after restart - re-placing at {t['stp']}")
                        n_move_stop(eng, sym, t, t["stp"], pos)
                else:
                    t["sl_id"] = sl_id
            except Exception as ex:
                print(f"[N VERIFY {sym}] {ex}")


def cleanup_orphan_entry_orders():
    """T-series is signal-only now, so any resting ENTRY limit left on BingX by the old
    live engines would fill into an untracked position. Cancel those (never N1/N2 orders,
    never close-side orders such as TPs)."""
    try:
        params = build_signed_params({})
        r = requests.get(BASE_URL + "/openApi/swap/v2/trade/openOrders", params=params,
                         headers={"X-BX-APIKEY": API_KEY}, timeout=15).json()
        orders = r.get("data", {}).get("orders", []) or []
    except Exception as e:
        print(f"[ORPHAN CLEANUP] {e}")
        return
    keep = {str(p["order_id"]) for e in N_ENGINES for p in e["pending"].values()}
    try:   # 2026-12-07: N5 (NX) resting POC limits were cancelled on every restart
        keep |= {str(p.get("oid")) for p in NX["n5"]["pending"].values() if p.get("oid")}
    except Exception:
        pass
    gone = []
    for od in orders:
        try:
            if str(od.get("type", "")).upper() != "LIMIT":
                continue
            sd, ps = str(od.get("side", "")).upper(), str(od.get("positionSide", "")).upper()
            if not ((sd == "BUY" and ps == "LONG") or (sd == "SELL" and ps == "SHORT")):
                continue
            if str(od.get("orderId")) in keep:
                continue
            cancel_order(od.get("symbol"), od.get("orderId"))
            gone.append(f"{od.get('symbol')} {ps} @ {od.get('price')}")
        except Exception as e:
            print(f"[ORPHAN CLEANUP] {e}")
    if gone:
        send_tg("🧹 Old T-series entry orders cancelled (T is signal-only now):\n" + "\n".join(gone[:30]))


# ============================================================================
# N2 = EXTREME-MOVER SHORT, BTC-HEDGED (live, real orders)          2026-10-11
# Daily, just after the 00:00 UTC close. Universe = coins with 7-day average daily
# quote volume >= $2M, ranked by 14-day return (BTC excluded from the ranking; N1's 40
# majors removed after ranking, so N2 never trades an N1 coin).
#   short the top 10% (only on a red day) and the bottom 3% by 14d return,
#   ATR(14)/price between 8% and 30%, max 5 new per day, max 10 open, one per coin.
# Entry = market at the daily open; exit = market 10 days later (or the wide stop).
# Every short is paired with an equal-notional BTC LONG (closed together with it).
# Realistic backtest ($40 notional): bear 6.6/wk 68% +$5.9 | recent 4.9/wk 56% +$5.8 |
# bull 6.8/wk 66% +$7.1; both halves positive in all three; beats random-coin control.
# ============================================================================
N2X = {
    "tag": "n2", "name": "N2",
    "notional": float(os.environ.get("N2_NOTIONAL_USD", 50)),
    "max_concurrent": int(os.environ.get("N2_MAX_OPEN", 10)),
    "maxday": int(os.environ.get("N2_MAX_PER_DAY", 5)),
    "hold_days": int(os.environ.get("N2_HOLD_DAYS", 10)),
    "stop_pct": float(os.environ.get("N2_STOP_PCT", 0.45)),
    "leverage": int(os.environ.get("N2_LEVERAGE", 2)),
    "hedge": os.environ.get("N2_HEDGE", "1") == "1",
    "top_pct": 0.10, "bot_pct": 0.03, "atr_lo": 0.08, "atr_hi": 0.30, "min_qv7": 2e6,
    "open": {}, "cool": {}, "done_days": [], "last_note": "",
}
N2X_LOCK = _threading.RLock()
N2X_LATE_S = int(os.environ.get("N2_LATE_SECONDS", 2 * 3600))   # skip entries if the bot is later than this
BTC_SYM = "BTC-USDT"


def n2x_save():
    with N2X_LOCK:
        st = {"open": N2X["open"], "cool": N2X["cool"], "done_days": N2X["done_days"][-60:]}
    state_put("n2x_books", st)


def n2x_load():
    b = state_get("n2x_books", {}) or {}
    with N2X_LOCK:
        N2X["open"] = dict(b.get("open") or {})
        N2X["cool"] = dict(b.get("cool") or {})
        N2X["done_days"] = list(b.get("done_days") or [])
    print(f"[N2] state loaded: open {len(N2X['open'])}")


def n2x_hedge_qty_total():
    return sum(float(t.get("hedge_qty") or 0) for t in N2X["open"].values())


_prev_all_open_symbols = all_open_symbols


def all_open_symbols():
    s = set(_prev_all_open_symbols())
    try:
        s |= set(N2X["open"].keys())
        if n2x_hedge_qty_total() > 0:
            s.add(BTC_SYM)
    except Exception:
        pass
    return s


def _atr_wilder_first(h_, l_, c_, n=14):
    """ATR exactly as the research code: seeded with the first TR, then Wilder."""
    a = None
    out = []
    for i in range(len(c_)):
        tr = h_[i] - l_[i] if i == 0 else max(h_[i] - l_[i], abs(h_[i] - c_[i - 1]), abs(l_[i] - c_[i - 1]))
        a = tr if a is None else (a * (n - 1) + tr) / n
        out.append(a)
    return out


def _pct_rank(d):
    """pandas rank(pct=True) with the default 'average' tie method, no pandas needed."""
    items = sorted(d.items(), key=lambda kv: kv[1])
    n = len(items)
    out = {}
    i = 0
    while i < n:
        j = i
        while j + 1 < n and items[j + 1][1] == items[i][1]:
            j += 1
        avg = (i + 1 + j + 1) / 2.0
        for k in range(i, j + 1):
            out[items[k][0]] = avg / n
        i = j + 1
    return out


def n2x_candidates(day_ts):
    """Shorts for the daily candle that opened at day_ts (just closed)."""
    rows = []
    for sym, bars in _dc["data"].items():
        if _coin_base(sym) == "BTC":
            continue
        k = None
        for j in range(len(bars) - 1, -1, -1):
            if int(bars[j]["time"]) == int(day_ts):
                k = j
                break
        if k is None or k < 14:
            continue
        T, O, H, L, C, Q = _bars_arrays(bars[:k + 1])
        q7 = Q[max(0, k - 6):k + 1]
        if len(q7) < 5:
            continue
        qv7 = sum(q7) / len(q7)
        if qv7 < N2X["min_qv7"] or C[k - 14] <= 0 or C[k - 1] <= 0:
            continue
        r14 = C[k] / C[k - 14] - 1
        r1 = C[k] / C[k - 1] - 1
        atrp = _atr_wilder_first(H, L, C)[k] / C[k]
        rows.append((sym, r14, r1, atrp))
    if len(rows) < 20:
        return [], len(rows)
    ser = _pct_rank({s: r for s, r, _a, _b in rows})
    top, bot = [], []
    for sym, r14, r1, atrp in rows:
        if is_major(sym) or not (N2X["atr_lo"] <= atrp <= N2X["atr_hi"]):
            continue
        p = ser[sym]
        if p >= 1 - N2X["top_pct"] and r1 < 0:
            top.append(sym)
        elif p <= N2X["bot_pct"]:
            bot.append(sym)
    return sorted(top) + sorted(bot), len(rows)


def _n2x_market(symbol, side, qty, pos_side):
    oid = place_market_order(symbol, side, qty, pos_side)
    if not oid or oid == "N/A":
        return None, 0.0
    time.sleep(1)
    return oid, get_fill_price(oid, symbol, 0.0)


def n2x_open(sym, day_ts):
    name = N2X["name"]
    px = get_current_price(sym)
    if not px:
        return False
    prec = symbol_precision.get(sym, 4)
    qty = round(N2X["notional"] / px, prec)
    if qty <= 0:
        print(f"[N2] {sym} qty rounds to 0 - skip")
        return False
    lev = max(1, min(N2X["leverage"], int(symbol_max_lev.get(sym, N2X["leverage"]) or N2X["leverage"])))
    set_leverage_api(sym, lev)
    need = N2X["notional"] / lev + (N2X["notional"] / 10.0 if N2X["hedge"] else 0)
    avail = get_available_margin()
    if avail is not None and avail < need * 1.1:
        print(f"[N2] {sym} margin skip - need ${need:.2f}, free ${avail:.2f}")
        _st(N2X, "skip_margin")
        return False
    oid, fill = _n2x_market(sym, "SELL", qty, "SHORT")
    if not oid:
        send_tg(f"⚠️ N2 {sym} short could not be opened (BingX rejected the market order).")
        return False
    fill = fill or px
    sl = fill * (1 + N2X["stop_pct"])
    sl_id = place_sl_guarded(sym, "BUY", "SHORT", px_round(sym, sl), qty)
    if sl_id is None:
        place_market_order(sym, "BUY", qty, "SHORT")
        send_tg(f"⚠️ N2 {sym}: stop could not be placed - short closed at market (no naked risk).")
        send_journal(f"➖ N2 · {sym} · SHORT\nstop বসানো যায়নি, তাই সাথে সাথে market-এ বন্ধ (naked risk নেই)\nNiti Journal")
        return False
    hq, hfill, hid = 0.0, 0.0, None
    if N2X["hedge"]:
        bpx = get_current_price(BTC_SYM)
        hq = round(N2X["notional"] / bpx, symbol_precision.get(BTC_SYM, 4)) if bpx else 0.0
        if hq > 0:
            set_leverage_api(BTC_SYM, 10)
            hid, hfill = _n2x_market(BTC_SYM, "BUY", hq, "LONG")
            if not hid:
                hq = 0.0
                send_tg(f"⚠️ N2 {sym}: BTC hedge could not be opened - short runs unhedged.")
            hfill = hfill or bpx
    now = time.time()
    t = {"symbol": sym, "qty": qty, "entry": fill, "sl": sl, "sl_id": sl_id, "lev": lev,
         "open_ts": now, "day_ts": int(day_ts),
         "exit_due": (int(day_ts) + (N2X["hold_days"] + 1) * 86400000) / 1000.0,
         "hedge_qty": hq, "hedge_entry": hfill, "gone": 0, "margin_used": round(N2X["notional"] / lev, 2)}
    with N2X_LOCK:
        N2X["open"][sym] = t
    _st(N2X, "fills")
    print(f"[N2] OPEN {sym} SHORT {qty} @ {fill} stop {sl} | hedge BTC {hq} @ {hfill}")
    send_tg(f"✅ N2 {sym} SHORT opened\n"
            f"Entry {px_round(sym, fill)} | stop {px_round(sym, sl)} (+{N2X['stop_pct'] * 100:.0f}%) | "
            f"{N2X['hold_days']} দিন hold\n"
            f"Notional ${N2X['notional']:.0f}" + (f" + BTC hedge {hq}" if hq else " (no hedge)"))
    n2x_save()
    return True


def n2x_close(sym, t, reason, pos=None):
    """Close the short (if still open) and its BTC hedge, then journal."""
    name = N2X["name"]
    try:
        if pos is None:
            pos = _positions_map() or {}
        if pos.get((sym, "SHORT"), 0) > 0:
            place_market_order(sym, "BUY", min(t["qty"], pos[(sym, "SHORT")]), "SHORT")
            time.sleep(1)
        if t.get("sl_id"):
            try:
                cancel_order(sym, t["sl_id"])
            except Exception:
                pass
        hpnl, bexit = 0.0, 0.0
        if t.get("hedge_qty"):
            hid, bexit = _n2x_market(BTC_SYM, "SELL", t["hedge_qty"], "LONG")
            bexit = bexit or get_current_price(BTC_SYM) or t["hedge_entry"]
            hpnl = (bexit - t["hedge_entry"]) * t["hedge_qty"] - 0.001 * bexit * t["hedge_qty"]
        exit_px = 0.0
        if reason == "stop" and t.get("sl_id"):
            exit_px = get_fill_price(t["sl_id"], sym, 0.0)
        exit_px = exit_px or get_current_price(sym) or t["entry"]
        spnl = get_income_pnl(sym, t["open_ts"] * 1000 - 120000)
        est = spnl is None
        if est:
            spnl = (t["entry"] - exit_px) * t["qty"] - 0.001 * t["entry"] * t["qty"]
        tot = spnl + hpnl
        pct = tot / N2X["notional"] * 100
        emoji = "✅" if tot > 0.02 * N2X["notional"] / 10 else ("❌" if tot < -0.02 * N2X["notional"] / 10 else "➖")
        days = (time.time() - t["open_ts"]) / 86400.0
        how = {"time": f"{N2X['hold_days']} দিন পর নির্ধারিত সময়ে বন্ধ", "stop": "stop-এ বন্ধ",
               "gone": "BingX-এ position বন্ধ পাওয়া গেছে (stop/হাতে)"}.get(reason, reason)
        send_journal(f"{emoji} N2 · {sym} · SHORT\n"
                     f"Entry {px_round(sym, t['entry'])} → Exit {px_round(sym, exit_px)}\n"
                     f"{how}\n"
                     f"Short {'+' if spnl >= 0 else '-'}${abs(spnl):.2f}"
                     + (f" · BTC hedge {'+' if hpnl >= 0 else '-'}${abs(hpnl):.2f}" if t.get("hedge_qty") else "") + "\n"
                     f"মোট PnL {'+' if tot >= 0 else '-'}${abs(tot):.2f} ({pct:+.1f}% notional) · {days:.1f} দিন"
                     + (" (আনুমানিক)" if est else "") + "\nNiti Journal")
        send_tg(f"{emoji} N2 {sym} SHORT closed {'+' if tot >= 0 else '-'}${abs(tot):.2f} ({how})")
        with N2X_LOCK:
            N2X["open"].pop(sym, None)
            N2X["cool"][sym] = time.time() + 86400          # backtest: busy until the day after the exit
            N_CLOSED.append({"tag": "n2", "symbol": sym, "side": "SHORT", "pnl": round(tot, 2),
                             "r": round(tot / max(N2X["notional"], 1e-9), 4),
                             "open_ts": t["open_ts"], "close_ts": time.time()})
            closed = N_CLOSED[-2000:]
        state_put("n_closed", closed)
        _st(N2X, "closed")
        print(f"[N2] CLOSED {sym} {reason} short {spnl:.2f} hedge {hpnl:.2f} total {tot:.2f}")
        n2x_save()
    except Exception as ex:
        print(f"[N2 CLOSE {sym}] {ex}")


def n2x_daily(day_ts):
    """Runs once per UTC day right after the close. Exits first, then new shorts."""
    now = time.time()
    pos = _positions_map()
    if pos is None:
        return False
    # cap is counted BEFORE today's exits, as in the backtest (a trade exiting at this
    # open still occupies its slot today)
    n_open_before = len(N2X["open"])
    for sym, t in list(N2X["open"].items()):
        if now >= t["exit_due"] - 120:
            n2x_close(sym, t, "time", pos)
    if not N_CTRL.get("n2") or N2X["max_concurrent"] <= 0:
        return True
    late = now - (int(day_ts) + 86400000) / 1000.0
    if late > N2X_LATE_S:
        print(f"[N2] daily run is {late / 3600:.1f}h late - no new entries today (prices moved since the open)")
        return True
    daily_cache_refresh()
    cands, nliq = n2x_candidates(day_ts)
    busy = set(_orig_all_open_symbols()) | n_all_symbols() | {s for (s, _p) in pos.keys()}
    slots = N2X["max_concurrent"] - n_open_before
    placed = 0
    for sym in cands:
        if slots <= 0 or placed >= N2X["maxday"]:
            break
        if sym in N2X["open"] or sym in busy or N2X["cool"].get(sym, 0) > now:
            continue
        if n2x_open(sym, day_ts):
            placed += 1
            slots -= 1
    N2X["last_note"] = (f"{datetime.now(timezone.utc).strftime('%m-%d %H:%M')} UTC: {nliq} liquid coins ranked, "
                        f"{len(cands)} candidates, {placed} short(s) opened")
    print("[N2] " + N2X["last_note"] + (f" | candidates: {', '.join(cands[:12])}" if cands else ""))
    N2X["cool"] = {s: v for s, v in N2X["cool"].items() if v > now}
    n2x_save()
    return True


def n2x_loop():
    time.sleep(50)
    while True:
        try:
            now_ms = int(time.time() * 1000)
            boundary = now_ms // 86400000 * 86400000
            day_ts = boundary - 86400000
            if day_ts not in N2X["done_days"] and now_ms - boundary >= 300000:
                if n2x_daily(day_ts):
                    N2X["done_days"].append(day_ts)
                    N2X["done_days"] = N2X["done_days"][-60:]
                    n2x_save()
            # overdue exits (e.g. after a restart) and stop / external closes
            if N2X["open"]:
                pos = _positions_map()
                if pos is not None:
                    for sym, t in list(N2X["open"].items()):
                        if time.time() >= t["exit_due"] + 600:
                            n2x_close(sym, t, "time", pos)
                            continue
                        if pos.get((sym, "SHORT"), 0) <= 0:
                            t["gone"] = t.get("gone", 0) + 1
                            if t["gone"] >= 2:
                                n2x_close(sym, t, "stop" if t.get("sl_id") else "gone", pos)
                        else:
                            t["gone"] = 0
        except Exception as ex:
            print(f"[N2 LOOP] {ex}")
        time.sleep(60)


def n2x_startup_verify():
    for sym, t in list(N2X["open"].items()):
        try:
            sl_id, sl_px, _a, _b = get_open_orders_for(sym)
            pos = _positions_map() or {}
            if pos.get((sym, "SHORT"), 0) > 0 and sl_id is None:
                nid = place_sl_guarded(sym, "BUY", "SHORT", px_round(sym, t["sl"]), t["qty"])
                t["sl_id"] = nid
                print(f"[N2] {sym} stop re-placed after restart -> {nid}")
            elif sl_id:
                t["sl_id"] = sl_id
        except Exception as ex:
            print(f"[N2 VERIFY {sym}] {ex}")
    n2x_save()


def n2x_status_lines():
    opens = ", ".join(f"{s} (exit {datetime.fromtimestamp(t['exit_due'], timezone.utc).strftime('%m-%d')})"
                      for s, t in N2X["open"].items()) or "none"
    on = "ON" if N_CTRL.get("n2") else "OFF - send /start"
    return (f"N2 (daily extreme-mover SHORT{' + BTC hedge' if N2X['hedge'] else ''}): {on} | "
            f"notional ${N2X['notional']:.0f} | open {len(N2X['open'])}/{N2X['max_concurrent']}\n"
            f"  open: {opens}\n  last run: {N2X.get('last_note') or 'not yet'}")


# ============================================================================
# N2 = ZONE SWEEP (Pine 1 logic, live orders, 15m)                  2026-10-21
# Replaces the old extreme-mover N2 (that one now only closes out what it already has).
# Every 15m close: coins with 24h quote volume >= $1M that moved a lot in 24h.
#   SHORT: 24h >= +11%, ATR% >= 1%, red candle, body >= avg body (20), high >= 12h high
#          + 0.7 ATR and close back below the 12h high (48 bars).
#   LONG:  24h <= -6%, ATR% >= 1%, green candle, body >= 1.5x avg body, volume >= 1.5x avg,
#          low <= 12h low - 0.5 ATR and close back above the 12h low.
# Entry market at the next bar, SL 2 ATR, TP 2R (both on the exchange), time exit after
# 32 bars (8h). Risk $6 per trade, leverage from the stop distance, max 5 open, one per coin.
# A+ = the swept 12h level sits inside a confluence zone with score >= 2 (same zones as
# the Pine 1 indicator / backtest). Every signal is messaged, also when the bot cannot open.
# Backtest ($6 risk, cap 5): bear 5.1/wk +$6.3 | recent 19.4/wk +$26.9 | bull 12.6/wk +$6.4.
# ============================================================================
N2X["max_concurrent"] = 0      # old N2: no new entries, existing positions keep their exits

N2Z = {
    "tag": "n2z", "name": "N2",
    "risk": float(os.environ.get("N2Z_RISK_USD", 6)),
    "max_concurrent": int(os.environ.get("N2Z_MAX_OPEN", 16)),   # 2026-10-27 bench config: 16
    "max_lev": int(os.environ.get("N2Z_MAX_LEV", 20)),
    "min_qv24": float(os.environ.get("N2Z_MIN_QV24", 3e5)),     # ticker pre-filter only (speed); the real liquidity rule is min_qv7
    "short_move": 0.11, "long_move": 0.11, "lb": 48, "s_depth": 0.7, "l_depth": 0.7,   # 2026-10-26: long = tested cell (-11% / 0.7 ATR / body 1x / vol 1.5x), was -6% / 0.5 / 1.5x
    "l_body": 1.0, "l_vol": 1.5, "min_atr_pct": 0.0125, "sl_atr": 3.5, "tp_r": 2.0, "hold_bars": 48,
    # 2026-10-27 FROZEN-BENCH CONFIG (tested on Binance Aug25-Jul26, BingX Dec25-Jul26, BingX Aug-Oct26, Bull Feb24-Jul25):
    "dump_move": 0.20, "dump_lb": 8, "dump_depth": 0.3,          # S2 dump-sweep short: 24h <= -20%, sweep of last 2h high by 0.3 ATR
    "ext_bars": 144, "ext_thr": 0.5, "ext_lock": 0.25,           # at 12h: if >= +0.5R keep up to 36h with stop at +0.25R, else close
    "crash_dd": 0.08, "crash_days": 14,                          # no SHORTS if BTC was >8% below its 30d high at any time in the last 14 days
    "late_s": int(os.environ.get("N2Z_LATE_SECONDS", 600)),
    "min_qv7": float(os.environ.get("N2Z_MIN_QV7", 1e6)),        # 2026-10-25: 7-day AVERAGE daily volume, same as the backtest (live used 24h volume -> thin pumping coins got in)
    "min_age_short": int(os.environ.get("N2Z_MIN_AGE_DAYS", 14)), # 2026-10-25: no SHORT on a coin listed < 14 days
    "guard_r": float(os.environ.get("N2Z_GUARD_R", 1.3)),         # 2026-10-25: close at market if a trade is losing more than this many R
    "open": {}, "cool": {}, "done_bars": [], "last_note": "",
}
N2Z_LOCK = _threading.RLock()
N2Z_BAR = 900000


def n2z_save():
    with N2Z_LOCK:
        st = {"open": N2Z["open"], "cool": N2Z["cool"], "done_bars": N2Z["done_bars"][-200:]}
    state_put("n2z_books", st)


def n2z_load():
    b = state_get("n2z_books", {}) or {}
    with N2Z_LOCK:
        N2Z["open"] = dict(b.get("open") or {})
        N2Z["cool"] = dict(b.get("cool") or {})
        N2Z["done_bars"] = list(b.get("done_bars") or [])
    print(f"[N2] zone-sweep state loaded: open {len(N2Z['open'])}")


_prev2_all_open_symbols = all_open_symbols


def all_open_symbols():
    s = set(_prev2_all_open_symbols())
    try:
        s |= set(N2Z["open"].keys())
    except Exception:
        pass
    return s


def _n2z_bars(sym, limit):
    cs = get_candles(sym, limit=limit, interval="15m") or []
    cs = [c for c in _closed_only(cs, N2Z_BAR) if _bar_ms(c) % N2Z_BAR == 0]
    out = []
    for c in cs:
        try:
            out.append({"time": _bar_ms(c), "open": o(c), "high": h(c), "low": l(c), "close": cl(c),
                        "qv": cl(c) * v(c)})
        except Exception:
            pass
    return out


def n2z_signal(O, H, L, C, Q, i):
    """Pure signal maths on closed 15m bars, bar i = the bar that just closed.
    Returns (side, atr, swept_level, r24) or None. Same rules as the backtest / Pine 1."""
    if i < 100:
        return None
    A = _atr_wilder_first(H, L, C)
    atr = A[i]
    if C[i] <= 0 or C[i - 96] <= 0 or atr <= 0:
        return None
    r24 = C[i] / C[i - 96] - 1
    lb = N2Z["lb"]
    hi12 = max(H[i - lb:i])
    lo12 = min(L[i - lb:i])
    body = abs(C[i] - O[i])
    ab = sum(abs(C[k] - O[k]) for k in range(i - 20, i)) / 20.0
    vma = sum(Q[i - 20:i]) / 20.0
    if atr / C[i] < N2Z["min_atr_pct"]:
        return None
    w0 = max(0, i - 671)
    if i + 1 - w0 < 96 or sum(Q[w0:i + 1]) / 7.0 < N2Z["min_qv7"]:   # = backtest rolling(672, min 96).sum()/7
        return None
    if (r24 >= N2Z["short_move"] and C[i] < O[i] and body >= ab
            and H[i] >= hi12 + N2Z["s_depth"] * atr and C[i] < hi12):
        return ("SHORT", atr, hi12, r24)
    db = N2Z["dump_lb"]
    hi2 = max(H[i - db:i])
    if (r24 <= -N2Z["dump_move"] and C[i] < O[i] and body >= ab
            and H[i] >= hi2 + N2Z["dump_depth"] * atr and C[i] < hi2):
        return ("SHORT", atr, hi2, r24)
    if (r24 <= -N2Z["long_move"] and C[i] > O[i] and body >= N2Z["l_body"] * ab
            and Q[i] >= N2Z["l_vol"] * vma and L[i] <= lo12 - N2Z["l_depth"] * atr and C[i] > lo12):
        return ("LONG", atr, lo12, r24)
    return None


def _n2z_vp(tp, vol, nb=40):
    lo, hi = min(tp), max(tp)
    if hi <= lo:
        return lo, lo, lo
    hist = [0.0] * nb
    for x, w in zip(tp, vol):
        b = min(nb - 1, max(0, int((x - lo) / (hi - lo) * nb)))
        hist[b] += w
    p = max(range(nb), key=lambda k: hist[k])
    a = bb = p
    tot = sum(hist)
    s = hist[p]
    while s < 0.7 * tot and (a > 0 or bb < nb - 1):
        la = hist[a - 1] if a > 0 else -1.0
        rb = hist[bb + 1] if bb < nb - 1 else -1.0
        if la >= rb:
            a -= 1
            s += la
        else:
            bb += 1
            s += rb
    w = (hi - lo) / nb
    return lo + (p + 0.5) * w, lo + (bb + 1) * w, lo + a * w


def n2z_zones(bars, i):
    """Confluence zones for the UTC day of bar i (Pine 1 / backtest rules).
    Returns [(lo, hi, score)] or [] when there is not enough history."""
    T = [b["time"] for b in bars]
    Hh = [b["high"] for b in bars]
    Ll = [b["low"] for b in bars]
    Cc = [b["close"] for b in bars]
    Oo = [b["open"] for b in bars]
    Qq = [b["qv"] for b in bars]
    days = {}
    order = []
    for k, t in enumerate(T[:i + 1]):
        d = t // 86400000
        if d not in days:
            days[d] = [k, k]
            order.append(d)
        days[d][1] = k
    today = T[i] // 86400000
    if today not in days or len(order) < 7:
        return []
    di = order.index(today)
    prev = order[:di]
    if len(prev) < 5:
        return []
    DH = {d: max(Hh[days[d][0]:days[d][1] + 1]) for d in prev}
    DL = {d: min(Ll[days[d][0]:days[d][1] + 1]) for d in prev}
    adr_days = prev[-14:]
    adr = sum(DH[d] - DL[d] for d in adr_days) / len(adr_days)
    if adr <= 0:
        return []
    y = prev[-1]
    ya, yb = days[y]
    t0 = days[today][0]
    DO = Oo[t0]
    poc, vah, val = _n2z_vp([(Hh[k] + Ll[k] + Cc[k]) / 3 for k in range(ya, yb + 1)], Qq[ya:yb + 1])
    lev = [(DH[y], 1), (DL[y], 2), (Cc[yb], 3), (DO, 4), (poc, 5), (vah, 6), (val, 7)]
    w7 = prev[-7:]
    lev += [(max(DH[d] for d in w7), 8), (min(DL[d] for d in w7), 9)]
    K = 16
    phs, pls = [], []
    for k in range(max(K, t0 - 960), t0 - K):
        lo_k, hi_k = k - K, k + K + 1
        if hi_k > len(Hh):
            break
        if Hh[k] == max(Hh[lo_k:hi_k]):
            phs.append(Hh[k])
        if Ll[k] == min(Ll[lo_k:hi_k]):
            pls.append(Ll[k])
    lev += [(x, 10) for x in phs[-6:]] + [(x, 11) for x in pls[-6:]]
    if DO > 0:
        mag = 10 ** math.floor(math.log10(DO))
        for m in (1, 2, 5):
            step = m * mag / 10
            lev.append((round(DO / step) * step, 12))
    lev.sort(key=lambda x: x[0])
    tol = 0.15 * adr
    out, cur = [], [lev[0]]
    for x in lev[1:]:
        if x[0] - cur[0][0] <= tol:
            cur.append(x)
        else:
            out.append(cur)
            cur = [x]
    out.append(cur)
    zones = []
    for g in out:
        ps = [x[0] for x in g]
        mid = (min(ps) + max(ps)) / 2
        half = max((max(ps) - min(ps)) / 2, 0.05 * adr)
        zones.append((mid - half, mid + half, len(set(x[1] for x in g))))
    return zones


def n2z_aplus(sym, bar_ts, level, atr):
    """True / False, or None if the zone history could not be loaded."""
    try:
        bars = _n2z_bars(sym, 1440)
        idx = next((k for k in range(len(bars) - 1, -1, -1) if bars[k]["time"] == bar_ts), None)
        if idx is None:
            return None
        zs = n2z_zones(bars, idx)
        if not zs:
            return None
        return any(sc >= 2 and lo - 0.5 * atr <= level <= hi + 0.5 * atr for lo, hi, sc in zs)
    except Exception as e:
        print(f"[N2 A+ {sym}] {e}")
        return None


def _n2z_lev(stop_pct, sym):
    lev = int(1.0 / max(1.5 * stop_pct, 1e-6))
    cap = min(N2Z["max_lev"], int(symbol_max_lev.get(sym, N2Z["max_lev"]) or N2Z["max_lev"]))
    return max(1, min(lev, cap))


N2Z_CRASH = {"bar": None, "mdd": None, "ok": None}


def n2z_crash_state(bar_ts):
    """2026-10-27. Same maths as the backtest: dd = BTC close / max(high of last 2880 15m bars) - 1,
    mdd = min(dd over the last 14 days of 15m bars). Shorts blocked when mdd < -8%.
    Returns (shorts_allowed, mdd). On data failure shorts are BLOCKED (fail safe)."""
    if N2Z_CRASH["bar"] == bar_ts and N2Z_CRASH["ok"] is not None:
        return N2Z_CRASH["ok"], N2Z_CRASH["mdd"]
    try:
        need = 2880 + N2Z["crash_days"] * 96 + 50
        rows, end = {}, None
        for _ in range(5):
            cs = get_candles("BTC-USDT", limit=1440, interval="15m", end_time=end) or []
            cs = [c for c in cs if _bar_ms(c) and _bar_ms(c) % N2Z_BAR == 0]
            if not cs:
                break
            for c in cs:
                rows[_bar_ms(c)] = (h(c), cl(c))
            oldest = min(_bar_ms(c) for c in cs)
            if len(rows) >= need:
                break
            end = oldest - 1
        ts = sorted(t for t in rows if t <= bar_ts)
        if len(ts) < 300:
            raise ValueError(f"only {len(ts)} BTC bars")
        Hs = [rows[t][0] for t in ts]; Cs = [rows[t][1] for t in ts]
        n = len(ts); W = 2880; M = N2Z["crash_days"] * 96
        dq = deque(); dd = []
        for k in range(n):
            while dq and Hs[dq[-1]] <= Hs[k]:
                dq.pop()
            dq.append(k)
            if dq[0] <= k - W:
                dq.popleft()
            dd.append(Cs[k] / Hs[dq[0]] - 1 if k + 1 >= 200 else None)
        recent = [x for x in dd[-M:] if x is not None]
        mdd = min(recent) if len(recent) >= 96 else 0.0
        ok = mdd >= -N2Z["crash_dd"]
        N2Z_CRASH.update({"bar": bar_ts, "mdd": mdd, "ok": ok})
        return ok, mdd
    except Exception as e:
        print(f"[N2 CRASH GATE] {e} - shorts blocked this bar")
        N2Z_CRASH.update({"bar": bar_ts, "mdd": None, "ok": False})
        return False, None


def _n2z_quality(sym, side):
    """2026-10-25 fix. Returns a skip reason or None.
    Liquidity = average daily quote volume of the last 7 COMPLETE days (backtest rule),
    and SHORTS need >= 14 days of listing history."""
    try:
        ds = get_candles(sym, limit=30, interval="1d") or []
        ds = sorted([c for c in ds if _bar_ms(c)], key=_bar_ms)
    except Exception as e:
        return f"daily candles failed ({e})"
    if len(ds) < 2:
        return "no daily history"
    full = ds[:-1]                       # drop today's unfinished day
    if side == "SHORT" and len(full) < N2Z["min_age_short"]:
        return f"new listing ({len(full)} days old, need {N2Z['min_age_short']})"
    last7 = full[-7:]
    qv7 = sum(cl(c) * v(c) for c in last7) / 7.0
    if qv7 < N2Z["min_qv7"]:
        return f"thin coin (7d avg volume ${qv7 / 1e6:.2f}M < ${N2Z['min_qv7'] / 1e6:.1f}M)"
    return None


def _n2z_candidates(tick):
    out = []
    for sym, t in tick.items():
        try:
            if not _clean_symbol(sym) or _coin_base(sym) == "BTC":
                continue
            if float(t.get("quoteVolume", 0) or 0) < N2Z["min_qv24"]:
                continue
            op = float(t.get("openPrice", 0) or 0)
            last = float(t.get("lastPrice", 0) or 0)
            if op > 0 and last > 0:
                mv = abs(last / op - 1)
                ok = mv >= 0.05
            else:
                raw = _ticker_gain_raw(t)
                ok = raw is not None and (abs(raw[0]) >= 5 or 0.05 <= abs(raw[0]) < 1)
            if ok:
                out.append(sym)
        except Exception:
            pass
    return sorted(out)


def _n2z_msg_signal(sym, side, entry, sl, tp, qty, ap, r24, why):
    tag = " A+" if ap else ""
    send_tg(f"🔔 N2 SIGNAL{tag} (not opened: {why})\n{sym} {side}\n"
            f"Entry ~{px_round(sym, entry)} | SL {px_round(sym, sl)} | TP {px_round(sym, tp)}\n"
            f"qty {qty} (${N2Z['risk']:.0f} risk) | 24h {r24 * 100:+.0f}%")


def n2z_open(sym, sig, bar_ts):
    side, atr, level, r24 = sig
    d = 1 if side == "LONG" else -1
    R = N2Z["sl_atr"] * atr
    px = get_current_price(sym)
    if not px or R <= 0:
        return "no price"
    prec = symbol_precision.get(sym, 4)
    qty = nx_min_qty(sym, round(N2Z["risk"] / R, prec), R)      # 2026-12-09: respect BingX minimum order
    ap = n2z_aplus(sym, bar_ts, level, atr)
    sl0, tp0 = px - d * R, px + d * N2Z["tp_r"] * R
    if qty <= 0:
        _n2z_msg_signal(sym, side, px, sl0, tp0, qty, ap, r24, "qty rounds to 0")
        return "qty0"
    lev = _n2z_lev(R / px, sym)
    need = qty * px / lev
    avail = get_available_margin()
    if avail is not None and avail < need * 1.2:
        _n2z_msg_signal(sym, side, px, sl0, tp0, qty, ap, r24, f"margin: need ${need:.1f}, free ${avail:.1f}")
        _st(N2Z, "skip_margin")
        return "margin"
    set_leverage_api(sym, lev)
    oid = place_market_order(sym, "BUY" if d == 1 else "SELL", qty, side)
    if not oid or oid == "N/A":
        _n2z_msg_signal(sym, side, px, sl0, tp0, qty, ap, r24, "BingX rejected the market order")
        return "rejected"
    time.sleep(1)
    fill = get_fill_price(oid, sym, 0.0) or px
    sl, tp = fill - d * R, fill + d * N2Z["tp_r"] * R
    close_side = "SELL" if d == 1 else "BUY"
    sl_id = place_sl_guarded(sym, close_side, side, px_round(sym, sl), qty)
    if sl_id is None:
        place_market_order(sym, close_side, qty, side)
        send_tg(f"⚠️ N2 {sym}: stop could not be placed - position closed at market (no naked risk).")
        send_journal(f"➖ N2 · {sym} · {side}\nstop বসানো যায়নি, তাই সাথে সাথে market-এ বন্ধ (naked risk নেই)\nNiti Journal")
        return "no stop"
    tp_id = place_tp_order(sym, close_side, side, px_round(sym, tp), qty)
    if not tp_id or tp_id == "N/A":
        tp_id = None
    t = {"symbol": sym, "side": side, "qty": qty, "entry": fill, "sl": sl, "tp": tp, "R": R,
         "sl_id": sl_id, "tp_id": tp_id, "tp_tries": 0, "lev": lev, "open_ts": time.time(),
         "bar_ts": int(bar_ts), "exit_due": (int(bar_ts) + (N2Z["hold_bars"] + 1) * N2Z_BAR) / 1000.0,
         "aplus": bool(ap), "r24": r24, "gone": 0}
    with N2Z_LOCK:
        N2Z["open"][sym] = t
    _st(N2Z, "fills")
    n2z_save()
    print(f"[N2] OPEN {sym} {side} {qty} @ {fill} SL {sl} TP {tp} lev {lev} A+={ap}")
    send_tg(f"✅ N2 {sym} {side}{' A+' if ap else ''} FILLED\n"
            f"Entry {px_round(sym, fill)} | SL {px_round(sym, sl)} | TP {px_round(sym, tp)} (2R)\n"
            f"Risk ${N2Z['risk']:.0f} | {lev}x | margin ${qty * fill / lev:.2f} | 24h {r24 * 100:+.0f}% | max 12h (36h if >= +0.5R)"
            + ("" if tp_id else "\n⚠️ TP order not accepted yet - bot will retry"))
    return "opened"


def n2z_finalize(sym, t, reason, pos=None):
    try:
        if pos is None:
            pos = _positions_map() or {}
        close_side = "SELL" if t["side"] == "LONG" else "BUY"
        left = pos.get((sym, t["side"]), 0)
        if left > 0:
            place_market_order(sym, close_side, min(t["qty"], left), t["side"])
            time.sleep(1)
        for k in ("sl_id", "tp_id"):
            if t.get(k):
                try:
                    cancel_order(sym, t[k])
                except Exception:
                    pass
        exit_px = 0.0
        if reason == "gone":
            tpf = get_fill_price(t["tp_id"], sym, 0.0) if t.get("tp_id") else 0.0
            slf = get_fill_price(t["sl_id"], sym, 0.0) if t.get("sl_id") else 0.0
            if tpf:
                reason, exit_px = "tp", tpf
            elif slf:
                reason, exit_px = "sl", slf
        exit_px = exit_px or get_current_price(sym) or t["entry"]
        d = 1 if t["side"] == "LONG" else -1
        pnl = get_income_pnl(sym, t["open_ts"] * 1000 - 120000)
        est = pnl is None
        if est:
            pnl = d * (exit_px - t["entry"]) * t["qty"] - 0.0011 * t["entry"] * t["qty"]
        r = pnl / max(N2Z["risk"], 1e-9)
        emoji = "✅" if pnl > 0.1 else ("❌" if pnl < -0.1 else "➖")
        how = {"tp": "TP (2R) লেগেছে", "sl": "SL লেগেছে", "time": "সময় শেষ (১২/৩৬ ঘণ্টা), market-এ বন্ধ",
               "gone": "BingX-এ position বন্ধ পাওয়া গেছে",
               "guard": "লস-গার্ড: ১.৩R পেরিয়েছিল, market-এ বন্ধ"}.get(reason, reason)
        hrs = (time.time() - t["open_ts"]) / 3600.0
        send_journal(f"{emoji} N2 · {sym} · {t['side']}{' A+' if t.get('aplus') else ''}\n"
                     f"Entry {px_round(sym, t['entry'])} → Exit {px_round(sym, exit_px)}\n{how}\n"
                     f"PnL {'+' if pnl >= 0 else '-'}${abs(pnl):.2f} ({r:+.2f}R) · {hrs:.1f} ঘণ্টা"
                     + (" (আনুমানিক)" if est else "") + "\nNiti Journal")
        send_tg(f"{emoji} N2 {sym} {t['side']} closed {'+' if pnl >= 0 else '-'}${abs(pnl):.2f} ({how})")
        with N2Z_LOCK:
            N2Z["open"].pop(sym, None)
            N2Z["cool"][sym] = time.time() + 60
            N_CLOSED.append({"tag": "n2z", "symbol": sym, "side": t["side"], "pnl": round(pnl, 2),
                             "r": round(r, 3), "open_ts": t["open_ts"], "close_ts": time.time()})
            closed = N_CLOSED[-2000:]
        state_put("n_closed", closed)
        _st(N2Z, "closed")
        n2z_save()
        print(f"[N2] CLOSED {sym} {reason} pnl {pnl:.2f}")
    except Exception as ex:
        print(f"[N2 CLOSE {sym}] {ex}")


def n2z_manage():
    if not N2Z["open"]:
        return
    pos = _positions_map()
    if pos is None:
        return
    now = time.time()
    for sym, t in list(N2Z["open"].items()):
        if now >= t["exit_due"]:
            if not t.get("ext") and pos.get((sym, t["side"]), 0) > 0:
                try:
                    px = get_current_price(sym)
                    d = 1 if t["side"] == "LONG" else -1
                    cur = d * (px - t["entry"]) / t["R"] if px and t.get("R") else -9
                except Exception:
                    cur = -9
                if cur >= N2Z["ext_thr"]:
                    cs = "SELL" if d == 1 else "BUY"
                    new_sl = t["entry"] + d * N2Z["ext_lock"] * t["R"]
                    if t.get("sl_id"):
                        try:
                            cancel_order(sym, t["sl_id"])
                        except Exception:
                            pass
                    sid = place_sl_guarded(sym, cs, t["side"], px_round(sym, new_sl), t["qty"])
                    if sid is None:
                        n2z_finalize(sym, t, "time", pos)
                        continue
                    t.update({"ext": True, "sl_id": sid, "sl": new_sl,
                              "exit_due": (t["bar_ts"] + (N2Z["ext_bars"] + 1) * N2Z_BAR) / 1000.0})
                    n2z_save()
                    send_tg(f"⏩ N2 {sym} {t['side']}: +{cur:.2f}R at 12h - kept open up to 36h, stop moved to +{N2Z['ext_lock']}R")
                    continue
            n2z_finalize(sym, t, "time", pos)
            continue
        if pos.get((sym, t["side"]), 0) <= 0:
            t["gone"] = t.get("gone", 0) + 1
            if t["gone"] >= 2:
                n2z_finalize(sym, t, "gone", pos)
            continue
        t["gone"] = 0
        try:
            px = get_current_price(sym)
            if px and t.get("R"):
                d = 1 if t["side"] == "LONG" else -1
                loss_r = -d * (px - t["entry"]) / t["R"]
                if loss_r >= N2Z["guard_r"]:
                    print(f"[N2 GUARD] {sym} losing {loss_r:.2f}R at {px} - closing at market")
                    n2z_finalize(sym, t, "guard", pos)
                    continue
        except Exception as e:
            print(f"[N2 GUARD {sym}] {e}")
        if not t.get("tp_id") and t.get("tp_tries", 0) < 5:
            t["tp_tries"] = t.get("tp_tries", 0) + 1
            cs = "SELL" if t["side"] == "LONG" else "BUY"
            tid = place_tp_order(sym, cs, t["side"], px_round(sym, t["tp"]), t["qty"])
            if tid and tid != "N/A":
                t["tp_id"] = tid
                n2z_save()


def n2z_scan(bar_ts):
    if "N2" in N_REMOVED:
        N2Z["last_note"] = "N2 removed 2026-12-25 - slot empty"
        return True
    tick = _ticker_map()
    if not tick:
        return False
    cands = _n2z_candidates(tick)
    late = time.time() - (bar_ts + N2Z_BAR) / 1000.0
    sigs = []
    for sym in cands:
        while api_backoff_active():
            time.sleep(20)
        try:
            bars = _n2z_bars(sym, 700)
            if not bars or bars[-1]["time"] != bar_ts:
                continue
            T, O, H, L, C, Q = _bars_arrays(bars)
            s = n2z_signal(O, H, L, C, Q, len(C) - 1)
            if s:
                sigs.append((sym, s))
        except Exception as e:
            print(f"[N2 SCAN {sym}] {e}")
        time.sleep(N_REQ_PAUSE)
    opened = 0
    for sym, s in sigs:
        side, atr, level, r24 = s
        d = 1 if side == "LONG" else -1
        px = get_current_price(sym) or 0.0
        R = N2Z["sl_atr"] * atr
        qty = round(N2Z["risk"] / R, symbol_precision.get(sym, 4)) if R > 0 else 0
        sl0, tp0 = px - d * R, px + d * N2Z["tp_r"] * R
        why = None
        if not N_CTRL.get("n2"):
            why = "N2 is OFF"
        elif late > N2Z["late_s"]:
            why = f"bot {late / 60:.0f} min late"
        elif sym in N2Z["open"]:
            why = "already in a N2 trade"
        elif len(N2Z["open"]) >= N2Z["max_concurrent"]:
            why = f"bot cap full ({len(N2Z['open'])}/{N2Z['max_concurrent']})"
        else:
            pos = _positions_map() or {}
            busy = (all_open_symbols() - set(N2Z["open"].keys())) | {sy for (sy, _p) in pos.keys()}
            if sym in busy:
                why = "coin already used by another engine"
        if not why and side == "SHORT":
            ok_sh, mdd = n2z_crash_state(bar_ts)
            if not ok_sh:
                why = ("crash filter: BTC " + (f"{mdd * 100:.1f}%" if mdd is not None else "data n/a")
                       + " below its 30d high within 14d - no shorts")
        if why:
            ap = n2z_aplus(sym, bar_ts, level, atr)
            _n2z_msg_signal(sym, side, px, sl0, tp0, qty, ap, r24, why)
            continue
        if n2z_open(sym, s, bar_ts) == "opened":
            opened += 1
    try:
        why_funnel("N2", bar_ts, [("movers checked", len(cands)), ("zone-sweep signal", len(sigs)), ("opened", opened)])
    except Exception:
        pass
    N2Z["last_note"] = (f"{datetime.fromtimestamp(bar_ts / 1000 + 900, timezone.utc).strftime('%m-%d %H:%M')} UTC: "
                        f"{len(cands)} movers checked, {len(sigs)} signal(s), {opened} opened")
    if sigs:
        print("[N2] " + N2Z["last_note"])
    return True


def n2z_loop():
    time.sleep(70)
    while True:
        try:
            now_ms = int(time.time() * 1000)
            boundary = now_ms // N2Z_BAR * N2Z_BAR
            bar_ts = boundary - N2Z_BAR
            if bar_ts not in N2Z["done_bars"] and now_ms - boundary >= 15000:
                if n2z_scan(bar_ts):
                    N2Z["done_bars"].append(bar_ts)
                    N2Z["done_bars"] = N2Z["done_bars"][-200:]
                    N2Z["cool"] = {s: v for s, v in N2Z["cool"].items() if v > time.time()}
                    n2z_save()
            n2z_manage()
        except Exception as ex:
            print(f"[N2 LOOP] {ex}")
        time.sleep(20)


def n2z_startup_verify():
    pos = _positions_map() or {}
    for sym, t in list(N2Z["open"].items()):
        try:
            if pos.get((sym, t["side"]), 0) <= 0:
                continue          # the manage loop finalizes it after two checks
            sl_id, _sp, tp_id, _tp = get_open_orders_for(sym)
            cs = "SELL" if t["side"] == "LONG" else "BUY"
            if sl_id is None:
                sl_id = place_sl_guarded(sym, cs, t["side"], px_round(sym, t["sl"]), t["qty"])
                print(f"[N2] {sym} stop re-placed after restart -> {sl_id}")
            if tp_id is None:
                tid = place_tp_order(sym, cs, t["side"], px_round(sym, t["tp"]), t["qty"])
                tp_id = tid if tid and tid != "N/A" else None
            t["sl_id"], t["tp_id"] = sl_id, tp_id
        except Exception as ex:
            print(f"[N2 VERIFY {sym}] {ex}")
    n2z_save()


def n2z_status_lines():
    on = "ON" if N_CTRL.get("n2") else "OFF - send /start"
    opens = ", ".join(f"{s} {t['side']}{' A+' if t.get('aplus') else ''}" for s, t in N2Z["open"].items()) or "none"
    L = [f"N2 (Zone Sweep 15m, SL 3.5ATR, 12h/36h): {on} | risk ${N2Z['risk']:.0f} | open {len(N2Z['open'])}/{N2Z['max_concurrent']}\n"
         f"  open: {opens}\n  last scan: {N2Z.get('last_note') or 'not yet'}\n"
         f"  crash filter: " + ("not checked yet" if N2Z_CRASH["ok"] is None else
                               ("shorts ALLOWED" if N2Z_CRASH["ok"] else "shorts BLOCKED")
                               + (f" (BTC 14d worst {N2Z_CRASH['mdd'] * 100:.1f}% from 30d high)" if N2Z_CRASH["mdd"] is not None else ""))]
    if N2X["open"]:
        L.append("N2-old (extreme-mover, closing out only): " +
                 ", ".join(f"{s} (exit {datetime.fromtimestamp(t['exit_due'], timezone.utc).strftime('%m-%d')})"
                           for s, t in N2X["open"].items()))
    return "\n".join(L)


# ============================================================================
# T-SERIES = SIGNAL-ONLY + PAPER TRACKING
# Every REV_* engine keeps scanning exactly as before; place_rev_limit no longer sends an
# order. It sends the signal to the signal-only DM and opens a PAPER trade that the bot
# fills / exits on live prices with the engine's own exit rules. Results -> Niti Paper.
# Per engine back to live: env <TAG>_MODE=live (e.g. T6L_MODE=live) or /tmode t6l live.
# ============================================================================
T_MODE_DEFAULT = os.environ.get("T_SERIES_MODE", "signal").lower()
_tmode_override = {}
PAPER = {}
PAPER_CLOSED = []
PAPER_LOCK = _threading.RLock()
PAPER_COST = float(os.environ.get("PAPER_COST_PCT", 0.0007))      # maker in + taker out, fraction of price
PAPER_SL_SLIP = float(os.environ.get("PAPER_SL_SLIP_PCT", 0.0005))
_paper_save_ts = {"ts": 0.0}
_paper_started = {"ts": time.time()}


def t_mode(eng):
    tag = str(eng.get("tag", "?"))
    return (_tmode_override.get(tag) or os.environ.get(f"{tag.upper()}_MODE", T_MODE_DEFAULT)).lower()


def _slot_label(eng):
    try:
        for slot, desc, e, on in _slot_engines():
            if e is eng:
                return slot
    except Exception:
        pass
    return eng.get("name", "?")


def _eng_by_tag(tag):
    for e in _all_engine_dicts():
        if e.get("tag") == tag and e.get("max_concurrent", 0) > 0:
            return e
    for e in _all_engine_dicts():
        if e.get("tag") == tag:
            return e
    return None


def _pbook(eng):
    return PAPER.setdefault(eng["tag"], {"pending": {}, "open": {}})


_paper_dirty = {"books": False}
PAPER_KEEP_DAYS = int(os.environ.get("PAPER_KEEP_DAYS", 60))


def _day_key(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y%m%d")


def paper_save(force=False):
    """Books only when they changed, at most once a minute (keeps Supabase traffic tiny)."""
    if not _paper_dirty["books"] and not force:
        return
    if not force and time.time() - _paper_save_ts["ts"] < 180:
        return
    _paper_save_ts["ts"] = time.time()
    _paper_dirty["books"] = False
    with PAPER_LOCK:
        books = json.loads(json.dumps(PAPER))
    state_put("paper_books", books)


def _paper_save_day(ts):
    k = _day_key(ts)
    with PAPER_LOCK:
        rows = [x for x in PAPER_CLOSED if _day_key(x.get("close_ts", 0)) == k]
    state_put("paper_closed_" + k, rows)


def paper_load():
    b = state_get("paper_books", {}) or {}
    with PAPER_LOCK:
        PAPER.clear()
        for tag, bk in b.items():
            PAPER[tag] = {"pending": dict(bk.get("pending") or {}), "open": dict(bk.get("open") or {})}
    m = state_get("paper_meta", None)
    if isinstance(m, dict) and m.get("started"):
        _paper_started["ts"] = float(m["started"])
    else:
        state_put("paper_meta", {"started": _paper_started["ts"]})
    rows = []
    start_day = max(_paper_started["ts"], time.time() - PAPER_KEEP_DAYS * 86400)
    t = start_day
    while t <= time.time() + 86400:
        part = state_get("paper_closed_" + _day_key(t), []) or []
        if isinstance(part, list):
            rows.extend(part)
        t += 86400
    with PAPER_LOCK:
        PAPER_CLOSED[:] = rows
    print(f"[PAPER] loaded {sum(len(x['open']) for x in PAPER.values())} open, "
          f"{sum(len(x['pending']) for x in PAPER.values())} pending, {len(PAPER_CLOSED)} closed")


_orig_place_rev_limit = place_rev_limit


def place_rev_limit(symbol, side, entry, sl, tp, eng):
    if t_mode(eng) == "live":
        return _orig_place_rev_limit(symbol, side, entry, sl, tp, eng)
    slot = _slot_label(eng)
    with PAPER_LOCK:
        bk = _pbook(eng)
        if symbol in bk["pending"] or symbol in bk["open"]:
            return None
        if len(bk["pending"]) + len(bk["open"]) >= max(1, int(eng.get("max_concurrent", 0) or 0)):
            _st(eng, "skip_papercap")
            return "MARGIN_SKIP"
        bk["pending"][symbol] = {"symbol": symbol, "side": side, "entry": float(entry), "sl": float(sl),
                                 "tp": (float(tp) if tp else None), "placed_ts": time.time(),
                                 "expire_ts": time.time() + eng.get("fill_bars", REV_FILL_BARS) * 900}
    _st(eng, "paper_signals")
    ps = "LONG" if side == "BUY" else "SHORT"
    send_l_signal(f"📡 {slot} · {ps} · {symbol}\n"
                  f"Entry {round(float(entry), 8)} (limit) | SL {round(float(sl), 8)} | "
                  f"TP {round(float(tp), 8) if tp else 'trail/time'}\n"
                  f"{eng.get('name', '')} · signal only, no order")
    print(f"[PAPER] {slot} {symbol} {ps} signal entry {entry} sl {sl} tp {tp}")
    _paper_dirty["books"] = True
    paper_save()
    return "PAPER"


def _paper_tp_at_fill(eng, side, fill, sl, tp_sig):
    """Same TP rule rev_track_pending applies to a real fill."""
    _tpm = eng.get("tp_mult")
    _ds = eng.get("dstop_pct")
    _tpr = eng.get("long_tp_r") if side == "BUY" else eng.get("short_tp_r")
    if (not _tpm) and (not _tpr):
        return None
    if _tpm and _ds:
        return fill * (1.0 + _ds * _tpm) if side == "BUY" else fill * (1.0 - _ds * _tpm)
    risk = abs(fill - sl)
    return fill + risk * _tpr if side == "BUY" else fill - risk * _tpr


_pc_cache = {}


def _paper_bars(sym):
    c = _pc_cache.get(sym)
    if c and time.time() - c[0] < 170:
        return c[1]
    try:
        cs = get_candles(sym, limit=4, interval="15m") or []
    except Exception:
        cs = []
    _pc_cache[sym] = (time.time(), cs)
    return cs


def _paper_range(sym, since_ts):
    """(low, high, last) over 15m bars that overlap [since_ts, now] plus the live price."""
    cs = _paper_bars(sym)
    lo, hi, last = None, None, None
    for c in cs:
        t0 = _bar_ms(c) / 1000.0
        if t0 + 900 < since_ts:
            continue
        lo = l(c) if lo is None else min(lo, l(c))
        hi = h(c) if hi is None else max(hi, h(c))
        last = cl(c)
    px = get_current_price(sym)
    if px:
        lo = px if lo is None else min(lo, px)
        hi = px if hi is None else max(hi, px)
        last = px
    return lo, hi, last


def _paper_close(eng, sym, t, exit_px, result):
    d = 1 if t["side"] == "BUY" else -1
    E, sl = t["entry"], t["sl"]
    R = abs(E - sl) or E * 0.01
    slip = PAPER_SL_SLIP if result == "SL" else 0.0
    r_mult = d * (exit_px - E) / R - (PAPER_COST + slip) * E / R
    pnl = r_mult * float(eng.get("risk_usdt", 0) or 0)
    held_h = (time.time() - t["open_ts"]) / 3600.0
    slot = _slot_label(eng)
    with PAPER_LOCK:
        PAPER_CLOSED.append({"tag": eng["tag"], "slot": slot, "symbol": sym, "side": t["side"],
                             "result": result, "r": round(r_mult, 3), "pnl": round(pnl, 2),
                             "open_ts": t["open_ts"], "close_ts": time.time()})
        _pbook(eng)["open"].pop(sym, None)
    eng.setdefault("last_fire", {})[sym] = time.time()
    ps = "LONG" if t["side"] == "BUY" else "SHORT"
    em = "✅" if r_mult > 0.05 else ("❌" if r_mult < -0.05 else "➖")
    send_paper(f"📝 PAPER {em} {slot} · {sym} {ps} · {result} · {r_mult:+.2f}R · "
               f"{'+' if pnl >= 0 else '-'}${abs(pnl):.2f} · {held_h:.0f}h")
    _paper_dirty["books"] = True
    _paper_save_day(time.time())


def _paper_exit_pos_hit(eng, sym, t):
    _xp = eng.get("exit_pos", 0.0)
    if not _xp or _xp <= 0:
        return None
    if time.time() - t.get("xp_ts", 0) < 900:
        return None
    t["xp_ts"] = time.time()
    _w = eng.get("exit_pos_window", eng.get("pos_window", 192))
    _c = get_candles(sym, limit=_w + REV_CANDLE_BUFFER, interval="15m")
    if _c:
        _tms = _bar_ms(_c[-1])
        if _tms and (_tms % 900000) != 0:
            _c = _c[:-1]
    if not _c or len(_c) < _w:
        return None
    seg = _c[-_w:]
    hi_, lo_ = max(h(x) for x in seg), min(l(x) for x in seg)
    if hi_ <= lo_:
        return None
    pos = (cl(_c[-1]) - lo_) / (hi_ - lo_)
    done = (pos <= _xp) if t["side"] == "SELL" else (pos >= (1.0 - _xp))
    return cl(_c[-1]) if done else None


def paper_tick():
    for tag in list(PAPER.keys()):
        eng = _eng_by_tag(tag)
        if eng is None:
            continue
        bk = PAPER[tag]
        # -------- pending -> fill / expire
        for sym, p in list(bk["pending"].items()):
            try:
                lo, hi, last = _paper_range(sym, p.get("last_chk", p["placed_ts"]))
                p["last_chk"] = time.time()
                filled = lo is not None and ((p["side"] == "BUY" and lo <= p["entry"]) or
                                             (p["side"] == "SELL" and hi >= p["entry"]))
                if filled:
                    tp = _paper_tp_at_fill(eng, p["side"], p["entry"], p["sl"], p.get("tp"))
                    with PAPER_LOCK:
                        bk["open"][sym] = {"symbol": sym, "side": p["side"], "entry": p["entry"],
                                           "sl": p["sl"], "tp": tp, "open_ts": time.time(),
                                           "last_chk": time.time(), "peak_fav": 0.0}
                        bk["pending"].pop(sym, None)
                    eng.setdefault("last_fire", {})[sym] = time.time()
                    _st(eng, "paper_fills")
                    _paper_dirty["books"] = True
                elif time.time() > p["expire_ts"]:
                    with PAPER_LOCK:
                        bk["pending"].pop(sym, None)
                    _st(eng, "paper_unfilled")
                    _paper_dirty["books"] = True
            except Exception as e:
                print(f"[PAPER PEND {sym}] {e}")
        if bk["open"]:
            _paper_dirty["books"] = True       # last_chk / peak_fav move every tick
        # -------- open -> exits (engine's own rules)
        for sym, t in list(bk["open"].items()):
            try:
                lo, hi, last = _paper_range(sym, t.get("last_chk", t["open_ts"]))
                t["last_chk"] = time.time()
                if lo is None or last is None:
                    continue
                E, sl, tp, side = t["entry"], t["sl"], t.get("tp"), t["side"]
                if side == "BUY":
                    if lo <= sl:
                        _paper_close(eng, sym, t, sl, "SL"); continue
                    if tp and hi >= tp:
                        _paper_close(eng, sym, t, tp, "TP"); continue
                    fav, fav_best = (last - E) / E, (hi - E) / E
                else:
                    if hi >= sl:
                        _paper_close(eng, sym, t, sl, "SL"); continue
                    if tp and lo <= tp:
                        _paper_close(eng, sym, t, tp, "TP"); continue
                    fav, fav_best = (E - last) / E, (E - lo) / E
                cap = eng.get("tp_cap", 0.0)
                if cap and fav_best >= cap:
                    _paper_close(eng, sym, t, E * (1 + cap) if side == "BUY" else E * (1 - cap), "cap-exit")
                    continue
                ta, tg = eng.get("trail_arm", 0.0), eng.get("trail_give", 0.0)
                if ta and tg:
                    t["peak_fav"] = max(t.get("peak_fav", 0.0), fav_best)
                    if t["peak_fav"] >= ta and fav <= t["peak_fav"] - tg:
                        _paper_close(eng, sym, t, last, "trail-exit"); continue
                xpx = _paper_exit_pos_hit(eng, sym, t)
                if xpx:
                    _paper_close(eng, sym, t, xpx, "signal-exit"); continue
                if time.time() - t["open_ts"] > eng.get("hold_seconds", REV_HOLD_SECONDS):
                    _paper_close(eng, sym, t, last, "time-stop"); continue
            except Exception as e:
                print(f"[PAPER OPEN {sym}] {e}")
    paper_save()


def paper_loop():
    time.sleep(40)
    while True:
        try:
            if not api_backoff_active():
                paper_tick()
        except Exception as e:
            print(f"[PAPER LOOP] {e}")
        time.sleep(60)


def _agg_closed(rows):
    n = len(rows)
    w = sum(1 for x in rows if x.get("pnl", 0) > 0)
    p = sum(x.get("pnl", 0) for x in rows)
    return n, (w / n * 100 if n else 0.0), p


def paper_report_text(since_ts=None, title="📝 PAPER (T-series, signal only)"):
    since_ts = since_ts or _paper_started["ts"]
    rows = [x for x in PAPER_CLOSED if x.get("close_ts", 0) >= since_ts]
    days = max((time.time() - since_ts) / 86400.0, 1e-9)
    L = [f"{title} - last {days:.1f} days"]
    by = {}
    for x in rows:
        by.setdefault(x.get("slot") or x.get("tag"), []).append(x)
    tags_open = {}
    for tag, bk in PAPER.items():
        e = _eng_by_tag(tag)
        tags_open[_slot_label(e) if e else tag] = (len(bk["open"]), len(bk["pending"]))
    names = sorted(set(by) | set(tags_open))
    for nm in names:
        n, wr, p = _agg_closed(by.get(nm, []))
        op, pe = tags_open.get(nm, (0, 0))
        wk = n / days * 7
        L.append(f"{nm}: {n} trades ({wk:.1f}/wk) | win {wr:.0f}% | {'+' if p >= 0 else '-'}${abs(p):.2f} | open {op} pending {pe}")
    n, wr, p = _agg_closed(rows)
    L.append(f"TOTAL: {n} trades | win {wr:.0f}% | {'+' if p >= 0 else '-'}${abs(p):.2f}")
    return "\n".join(L)


# ============================================================================
# FOLLOW UP = break alerts for manual trading (no orders)  -> TG_MANUAL_CHAT_ID
# Support/resistance, structure (BOS / CHoCH) and trendline breaks on 4h + 1d candle
# CLOSES, all coins with >= $2M 24h volume. Volume >= 1.5x required. Follow-ups:
# retest of the broken level, and failed break (close back inside within 2 candles).
# ============================================================================
FU_CTRL = {"on": os.environ.get("FU_AUTO_START", "1") == "1"}
FU_VOL_MULT = float(os.environ.get("FU_VOL_MULT", 1.5))
FU_MIN_QV24 = float(os.environ.get("FU_MIN_QVOL", 2_000_000))
FU_K = int(os.environ.get("FU_PIVOT_K", 3))
FU_LOOKBACK = int(os.environ.get("FU_LOOKBACK", 150))
FU_BREAK_ATR = float(os.environ.get("FU_BREAK_ATR", 0.2))
FU_CLUSTER_ATR = float(os.environ.get("FU_CLUSTER_ATR", 0.5))
FU_DEDUP_S = int(os.environ.get("FU_DEDUP_SECONDS", 24 * 3600))
FU_RETEST_BARS = int(os.environ.get("FU_RETEST_BARS", 6))
FU_FAIL_BARS = int(os.environ.get("FU_FAIL_BARS", 2))
_fu_sent = {}          # (sym, kind, dir) -> ts
_fu_watch = {}         # (sym, tf) -> {dir, level, bar_ts, atr, retest, failed}
_fu_stats = {"last_run": None, "coins": 0, "alerts": 0, "note": ""}


def _fu_pivots(H, L, end):
    """Fractal pivots (K bars each side) between end-FU_LOOKBACK and end (exclusive of the
    breaking bar). -> lists of (index, price)."""
    ph, pl = [], []
    lo_i = max(FU_K, end - FU_LOOKBACK)
    for i in range(lo_i, end - FU_K):
        wh = H[i - FU_K:i + FU_K + 1]
        wl = L[i - FU_K:i + FU_K + 1]
        if H[i] == max(wh) and wh.count(H[i]) == 1:
            ph.append((i, H[i]))
        if L[i] == min(wl) and wl.count(L[i]) == 1:
            pl.append((i, L[i]))
    return ph, pl


def _fu_levels(ph, pl, atr):
    pts = sorted([p for _, p in ph] + [p for _, p in pl])
    levels, grp = [], []
    for p in pts:
        if grp and p - grp[0] > FU_CLUSTER_ATR * atr:
            if len(grp) >= 2:
                levels.append((sum(grp) / len(grp), len(grp)))
            grp = []
        grp.append(p)
    if len(grp) >= 2:
        levels.append((sum(grp) / len(grp), len(grp)))
    return levels


def fu_events(bars):
    """Break events on the LAST bar of `bars` (closed candles). -> (events, levels, atr)."""
    T, O, H, L, C, Q = _bars_arrays(bars)
    n = len(C)
    if n < 60:
        return [], [], None
    atr = atr_series(H, L, C, 14)[-1]
    if not atr or atr <= 0:
        return [], [], None
    end = n - 1
    ph, pl = _fu_pivots(H, L, end)
    levels = _fu_levels(ph, pl, atr)
    pc, c = C[-2], C[-1]
    buf = FU_BREAK_ATR * atr
    q_avg = sum(Q[-21:-1]) / 20.0
    vr = Q[-1] / q_avg if q_avg > 0 else 0.0
    ev = []
    if vr >= FU_VOL_MULT:
        up = [(lv, tc) for lv, tc in levels if pc <= lv and c > lv + buf]
        dn = [(lv, tc) for lv, tc in levels if pc >= lv and c < lv - buf]
        if up:
            lv, tc = max(up)
            ev.append({"kind": "SR", "dir": 1, "level": lv, "touches": tc})
        if dn:
            lv, tc = min(dn)
            ev.append({"kind": "SR", "dir": -1, "level": lv, "touches": tc})
        if len(ph) >= 2 and len(pl) >= 2:
            (i1, h1), (i2, h2) = ph[-2], ph[-1]
            (j1, l1), (j2, l2) = pl[-2], pl[-1]
            trend = "up" if (h2 > h1 and l2 > l1) else ("down" if (h2 < h1 and l2 < l1) else "range")
            if pc <= h2 and c > h2 + buf:
                ev.append({"kind": "CHOCH" if trend == "down" else "BOS", "dir": 1, "level": h2, "trend": trend})
            if pc >= l2 and c < l2 - buf:
                ev.append({"kind": "CHOCH" if trend == "up" else "BOS", "dir": -1, "level": l2, "trend": trend})
            # trendlines through the last two pivots (falling highs / rising lows)
            if h2 < h1 and i2 - i1 >= 5:
                slope = (h2 - h1) / (i2 - i1)
                lt, lp = h2 + slope * (end - i2), h2 + slope * (end - 1 - i2)
                if lt > 0 and pc <= lp and c > lt + buf:
                    ev.append({"kind": "TL", "dir": 1, "level": lt})
            if l2 > l1 and j2 - j1 >= 5:
                slope = (l2 - l1) / (j2 - j1)
                lt, lp = l2 + slope * (end - j2), l2 + slope * (end - 1 - j2)
                if lt > 0 and pc >= lp and c < lt - buf:
                    ev.append({"kind": "TL", "dir": -1, "level": lt})
    for e in ev:
        e["vr"] = vr
    return ev, levels, atr


_FU_NAMES = {("SR", 1): "🟢 RESISTANCE BREAK", ("SR", -1): "🔴 SUPPORT BREAK",
             ("BOS", 1): "📈 STRUCTURE BREAK (BOS) ↑", ("BOS", -1): "📉 STRUCTURE BREAK (BOS) ↓",
             ("CHOCH", 1): "🔄 CHoCH ↑ (trend পাল্টানো)", ("CHOCH", -1): "🔄 CHoCH ↓ (trend পাল্টানো)",
             ("TL", 1): "✏️ TRENDLINE BREAK ↑", ("TL", -1): "✏️ TRENDLINE BREAK ↓"}


def _fu_fmt(sym, x):
    return px_round(sym, x)


def _fu_trend_1d(sym):
    bars = _dc["data"].get(sym)
    if not bars or len(bars) < 55:
        return "n/a"
    cs = [b["close"] for b in bars]
    e = ema_series(cs, 50)[-1]
    return "Up (1d EMA50 এর উপরে)" if cs[-1] > e else "Down (1d EMA50 এর নিচে)"


def _fu_next_level(levels, close, d):
    if d == 1:
        above = [lv for lv, _ in levels if lv > close]
        return min(above) if above else None
    below = [lv for lv, _ in levels if lv < close]
    return max(below) if below else None


def _fu_message(sym, d, items, btc24):
    """items: list of (tf, event, close, levels). One message per coin+direction."""
    items = sorted(items, key=lambda x: 0 if x[0] == "1d" else 1)
    tfs = [x[0] for x in items]
    main_tf, ev, close, levels = items[0]
    kinds = []
    for _tf, e, _c, _l in items:
        nm = _FU_NAMES[(e["kind"], d)]
        if nm not in kinds:
            kinds.append(nm)
    head = " + ".join(kinds) + f" · {_coin_base(sym)} · " + ("4h ⭐1d" if set(tfs) >= {"4h", "1d"} else
                                                            ("1d ⭐" if tfs == ["1d"] else "4h"))
    lv = ev["level"]
    touch = f" ({ev['touches']} touches)" if ev.get("touches") else ""
    nxt = _fu_next_level(levels, close, d)
    nxt_s = (f"{_fu_fmt(sym, nxt)} ({(nxt / close - 1) * 100:+.1f}%)" if nxt else "কাছাকাছি নেই")
    lbl = "পরের resistance" if d == 1 else "পরের support"
    tv = "https://www.tradingview.com/chart/?symbol=BINGX:" + sym.replace("-", "") + ".P"
    return (f"{head}\n"
            f"Level {_fu_fmt(sym, lv)}{touch} → Close {_fu_fmt(sym, close)}\n"
            f"Volume {ev['vr']:.1f}× · Trend: {_fu_trend_1d(sym)}\n"
            f"{lbl}: {nxt_s}\n"
            f"BTC 24h: {_fmt_pct(btc24)}\n"
            f"TradingView: {tv}")


def _fu_followups(sym, tf, bars):
    """Retest / failed-break messages for an earlier break on this coin+tf."""
    w = _fu_watch.get((sym, tf))
    if not w:
        return []
    T, O, H, L, C, Q = _bars_arrays(bars)
    k = sum(1 for t in T if t > w["bar_ts"])
    out = []
    lv, d, buf = w["level"], w["dir"], FU_BREAK_ATR * w["atr"]
    c, lo, hi = C[-1], L[-1], H[-1]
    if not w["failed"] and 1 <= k <= FU_FAIL_BARS and ((d == 1 and c < lv) or (d == -1 and c > lv)):
        w["failed"] = True
        out.append(f"❌ ভুয়া BREAK · {_coin_base(sym)} · {tf}\n"
                   f"Level {_fu_fmt(sym, lv)}-এর {'নিচে' if d == 1 else 'উপরে'} আবার close: {_fu_fmt(sym, c)}")
    elif not w["retest"] and not w["failed"] and 1 <= k <= FU_RETEST_BARS and (
            (d == 1 and lo <= lv + buf and c > lv) or (d == -1 and hi >= lv - buf and c < lv)):
        w["retest"] = True
        out.append(f"🔁 RETEST · {_coin_base(sym)} · {tf}\n"
                   f"ভাঙা level {_fu_fmt(sym, lv)} ছুঁয়ে আবার {'উপরে' if d == 1 else 'নিচে'} close: {_fu_fmt(sym, c)}\n"
                   f"TradingView: https://www.tradingview.com/chart/?symbol=BINGX:{sym.replace('-', '')}.P")
    if k > FU_RETEST_BARS:
        _fu_watch.pop((sym, tf), None)
    return out


def fu_cycle(boundary_ms):
    """One pass after a 4h close (and the 1d close at 00:00 UTC)."""
    do_1d = boundary_ms % 86400000 == 0
    if do_1d:
        daily_cache_refresh()
    tick = _ticker_map()
    syms = []
    for s, t in tick.items():
        try:
            if _clean_symbol(s) and float(t.get("quoteVolume", 0) or 0) >= FU_MIN_QV24:
                syms.append(s)
        except Exception:
            pass
    btc24 = rev_btc_24h()
    found = {}            # (sym, dir) -> [(tf, ev, close, levels)]
    follow = []
    now = time.time()
    for s in syms:
        while api_backoff_active():
            time.sleep(30)
        try:
            c4 = _closed_only(get_candles(s, limit=FU_LOOKBACK + 40, interval="4h") or [], 14400000)
            time.sleep(N_REQ_PAUSE)
            b4 = [{"time": _bar_ms(c), "open": o(c), "high": h(c), "low": l(c), "close": cl(c),
                   "qv": cl(c) * v(c)} for c in c4]
            sets = []
            if b4 and int(b4[-1]["time"]) + 14400000 == boundary_ms:
                sets.append(("4h", b4))
            if do_1d:
                bd = _dc["data"].get(s)
                if bd and int(bd[-1]["time"]) + 86400000 == boundary_ms:
                    sets.append(("1d", bd))
            for tf, bars in sets:
                follow += _fu_followups(s, tf, bars)
                ev, levels, atr = fu_events(bars)
                close = float(bars[-1]["close"])
                for e in ev:
                    found.setdefault((s, e["dir"]), []).append((tf, e, close, levels))
                if ev:
                    e0 = sorted(ev, key=lambda x: {"SR": 0, "BOS": 1, "CHOCH": 1, "TL": 2}[x["kind"]])[0]
                    _fu_watch[(s, tf)] = {"dir": e0["dir"], "level": e0["level"], "bar_ts": int(bars[-1]["time"]),
                                          "atr": atr, "retest": False, "failed": False}
        except Exception as ex:
            print(f"[FOLLOW UP {s}] {ex}")
    msgs = []
    for (s, d), items in found.items():
        kinds = sorted({e["kind"] for _tf, e, _c, _l in items})
        key = (s, ",".join(kinds), d)
        if now - _fu_sent.get(key, 0) < FU_DEDUP_S:
            continue
        _fu_sent[key] = now
        msgs.append(_fu_message(s, d, items, btc24))
    for k in [k for k, t in _fu_sent.items() if now - t > 3 * FU_DEDUP_S]:
        _fu_sent.pop(k, None)
    allm = msgs + follow
    if allm:
        batch = ""
        for m in allm:
            if len(batch) + len(m) + 2 > 3800:
                send_followup(batch)
                batch = ""
            batch = (batch + "\n\n" + m) if batch else m
        if batch:
            send_followup(batch)
    _fu_stats.update(last_run=now, coins=len(syms), alerts=len(msgs), note=f"{len(follow)} follow-ups")
    print(f"[FOLLOW UP] {len(syms)} coins, {len(msgs)} break alerts, {len(follow)} follow-ups"
          + (" (+1d)" if do_1d else ""))


def fu_loop():
    time.sleep(60)
    last = None
    while True:
        try:
            now_ms = int(time.time() * 1000)
            boundary = now_ms // 14400000 * 14400000
            if FU_CTRL["on"] and last != boundary and now_ms - boundary >= 150000:
                if now_ms - boundary <= 2 * 3600 * 1000:
                    fu_cycle(boundary)
                last = boundary
        except Exception as ex:
            print(f"[FOLLOW UP LOOP] {ex}")
        time.sleep(30)


# ============================================================================
# JOURNAL ROUTING, REPORTS, COMMANDS, STATUS
# ============================================================================
def journal_closed_trade(trade):
    """2026-10-11: the journal is N1/N2 only (they write their own entries). A T-series
    position that was still LIVE before the switch closes here and is reported in the
    Niti Paper channel as an old live trade (dedup kept)."""
    try:
        _k = _journal_key(trade)
        _now = time.time()
        for _old in [k for k, v in _journalled_keys.items() if _now - v > _JOURNAL_DEDUP_SECONDS]:
            _journalled_keys.pop(_old, None)
        if _k in _journalled_keys:
            print(f"[JOURNAL DEDUP] {trade.get('symbol')} already reported - skipping duplicate")
            return
        _journalled_keys[_k] = _now
    except Exception as e:
        print(f"[JOURNAL DEDUP ERROR] {e}")
    p = float(trade.get("pnl", 0) or 0)
    r = trade.get("exit_r")
    rs = f" · {float(r):+.2f}R" if isinstance(r, (int, float)) else ""
    send_paper(f"🔚 OLD LIVE (T, opened before the switch) · {trade.get('label', '?')} · "
               f"{trade.get('symbol')} {trade.get('side')} · {trade.get('result', '?')}{rs} · "
               f"{'+' if p >= 0 else '-'}${abs(p):.2f}")
    print(f"[OLD LIVE CLOSE] {trade}")


try:
    from zoneinfo import ZoneInfo as _ZI
    _NZ = _ZI("Pacific/Auckland")
except Exception:
    _NZ = timezone(timedelta(hours=13))
_rep_state = {"daily": None, "weekly": None}


def _n_rows(since_ts, tag=None):
    return [x for x in N_CLOSED if x.get("close_ts", 0) >= since_ts and (tag is None or x.get("tag") == tag)]


def n_report_lines(since_ts):
    out = []
    for e in N_ENGINES + [N2Z] + ([N2X] if N2X["open"] else []):
        n, wr, p = _agg_closed(_n_rows(since_ts, e["tag"]))
        out.append(f"{e['name']}: {n} trades | win {wr:.0f}% | {'+' if p >= 0 else '-'}${abs(p):.2f} | "
                   f"open {len(e['open'])}" + (f" pending {len(e['pending'])}" if "pending" in e else ""))
    return out


def send_daily_summary():
    """Called every 30s by trailing_loop. 23:55 NZ: one short day report to the main chat
    and the paper channel; Sunday 23:55 NZ: weekly N1/N2 summary to the journal."""
    now = datetime.now(_NZ)
    if now.hour != 23 or now.minute < 55:
        return
    day = now.date()
    if _rep_state["daily"] == day:
        return
    _rep_state["daily"] = day
    start = datetime(day.year, day.month, day.day, tzinfo=_NZ).timestamp()
    try:
        prow = [x for x in PAPER_CLOSED if x.get("close_ts", 0) >= start]
        pn, pw, pp = _agg_closed(prow)
        send_tg("📊 আজকের হিসাব (" + day.strftime("%d %b") + ")\n" + "\n".join(n_report_lines(start)) +
                f"\nPaper T (সব মিলিয়ে): {pn} trades | win {pw:.0f}% | {'+' if pp >= 0 else '-'}${abs(pp):.2f}")
        send_paper(paper_report_text(since_ts=start, title="📝 PAPER আজ"))
    except Exception as e:
        print(f"[DAILY REPORT] {e}")
    if now.weekday() == 6 and _rep_state["weekly"] != day:
        _rep_state["weekly"] = day
        try:
            wk = time.time() - 7 * 86400
            send_journal("📅 সাপ্তাহিক হিসাব (শেষ ৭ দিন)\n" + "\n".join(n_report_lines(wk)) + "\nNiti Journal")
        except Exception as e:
            print(f"[WEEKLY REPORT] {e}")


def n_status_text():
    L = ["===== N-SERIES (LIVE) ====="]
    for e in N_ENGINES:
        on = "ON" if N_CTRL.get(e["tag"]) else "OFF - send /start"
        opens = ", ".join(f"{s} {t['pos_side']}{' (50% booked)' if t.get('tp1_done') else ''}"
                          for s, t in e["open"].items()) or "none"
        pend = ", ".join(f"{s} {p['pos_side']} @ {px_round(s, p['entry'])}" for s, p in e["pending"].items()) or "none"
        L.append(f"{e['name']} ({e['tf']}): {on} | risk ${e['risk_usdt']:.0f} | open {len(e['open'])}/{e['max_concurrent']}\n"
                 f"  open: {opens}\n  pending: {pend}\n  last scan: {e.get('last_scan_note') or 'not yet'}")
    L.append(n2z_status_lines())
    L.append("Follow Up alerts: " + ("ON" if FU_CTRL["on"] else "OFF") +
             (f" | last run {datetime.fromtimestamp(_fu_stats['last_run'], timezone.utc).strftime('%m-%d %H:%M')} UTC, "
              f"{_fu_stats['coins']} coins, {_fu_stats['alerts']} alerts" if _fu_stats["last_run"] else ""))
    L.append("T-series: " + ("SIGNAL-ONLY (paper)" if T_MODE_DEFAULT != "live" else "LIVE") +
             (" | overrides: " + ", ".join(f"{k}={v}" for k, v in _tmode_override.items()) if _tmode_override else ""))
    L.append("State storage: " + state_status_text())
    return "\n".join(L)


_orig_slotmap_status_text = slotmap_status_text


def slotmap_status_text():
    try:
        base = _orig_slotmap_status_text()
    except Exception as e:
        base = f"(slot map unreadable: {e})"
    tl = []
    for slot, desc, e, on in _slot_engines():
        bk = PAPER.get(e.get("tag"), {"open": {}, "pending": {}})
        live_open = ", ".join(t.get("symbol", "?") for t in e["open"].values())
        paper_open = ", ".join(bk["open"].keys())
        tl.append(f"{slot}: paper open {len(bk['open'])} pending {len(bk['pending'])}"
                  + (f" [{paper_open}]" if paper_open else "")
                  + (f" | OLD LIVE still open: {live_open}" if live_open else ""))
    return n_status_text() + "\n\n===== T-SERIES (signal only) =====\n" + "\n".join(tl) + "\n\n" + base


def _n_cmd_start(_on):
    N_CTRL["n1"] = N_CTRL["n2"] = True
    _on.append("T-series = SIGNAL ONLY (paper)" if T_MODE_DEFAULT != "live" else "T-series LIVE")
    if FU_CTRL["on"]:
        _on.append("Follow Up alerts")


def _n_cmd_stop():
    N_CTRL["n1"] = N_CTRL["n2"] = False


def _n_handle_cmd(text):
    """Extra commands. Returns True if handled."""
    t = text.strip().lower()
    if t == "/paper":
        send_tg(paper_report_text())
        return True
    if t in ("/n", "/n_status"):
        send_tg(n_status_text())
        return True
    if t in ("/n1_start", "/n2_start", "/n1_stop", "/n2_stop"):
        tag = t[1:3]
        N_CTRL[tag] = t.endswith("start")
        send_tg(f"{tag.upper()} {'ON (live orders)' if N_CTRL[tag] else 'OFF (open trades keep their stops)'}")
        return True
    if t in ("/followup_on", "/followup_off", "/fu_on", "/fu_off"):
        FU_CTRL["on"] = t.endswith("on")
        send_tg(f"Follow Up alerts {'ON' if FU_CTRL['on'] else 'OFF'}")
        return True
    if t.startswith("/tmode"):
        parts = t.split()
        if len(parts) == 3 and parts[2] in ("live", "signal"):
            _tmode_override[parts[1]] = parts[2]
            send_tg(f"T engine '{parts[1]}' mode -> {parts[2].upper()}")
        else:
            send_tg("Use: /tmode <tag> live|signal   e.g. /tmode t6l signal\nTags: " +
                    ", ".join(sorted({e.get('tag', '?') for e in _all_engine_dicts() if e.get('max_concurrent', 0) > 0})))
        return True
    return False


def startup_channels_report():
    time.sleep(25)
    try:
        if TG_PAPER_ID:
            ok = send_tg("📝 Paper journal connected - T-series paper trades will appear here.", chat_id=TG_PAPER_ID)
            if not ok:
                send_tg("⚠️ Niti Paper channel not reachable - check TG_PAPER_CHAT_ID and that the bot is admin.")
        else:
            send_tg("⚠️ TG_PAPER_CHAT_ID is not set - paper results only in /paper.")
        if TG_MANUAL_ID:
            ok = send_tg("🔔 Follow Up connected - S/R, structure and trendline break alerts will appear here "
                         "(4h + 1d closes, volume >= 1.5x).", chat_id=TG_MANUAL_ID)
            if not ok:
                send_tg("⚠️ Follow Up channel not reachable - check TG_MANUAL_CHAT_ID and that the bot is admin.")
        else:
            send_tg("⚠️ TG_MANUAL_CHAT_ID is not set - Follow Up alerts are off.")
        if _state_info["ok"] is False:
            send_tg("⚠️ State table missing in Supabase - N1/N2 and paper state will NOT survive a redeploy.\n"
                    "Run the bot_state SQL once in Supabase (SQL editor).")
    except Exception as e:
        print(f"[STARTUP CHANNELS] {e}")


def slotmap_startup_report():
    time.sleep(150)
    try:
        send_tg("🧭 STARTUP\n" + n_status_text() +
                "\n\nT-series signals -> signal-only DM, paper -> Niti Paper\n"
                "/status = full status | /paper = paper results | /n = N1/N2 | /why = scan counters")
    except Exception as e:
        print(f"[STARTUP REPORT] {e}")


# ============================================================================
# 2026-10-29 JOURNAL FIX
# Problem: a closed trade's journal message could vanish while the short "closed" line
# still reached the bot chat. send_journal() dropped the message silently when
# TG_JOURNAL_CHAT_ID was empty, and a Telegram reject (wrong chat id / bot not admin)
# was only printed to the console. The startup report never checked the journal channel.
# Fix: every journal message is checked; if it cannot be delivered the bot chat gets a
# warning + the full journal text (marked), so no closed trade is ever lost.
# ============================================================================
_JRNL_WARN = {"ts": 0.0}


def send_journal(msg):
    ok = False
    if TG_JOURNAL_ID:
        try:
            ok = send_tg(msg, chat_id=TG_JOURNAL_ID)
        except Exception as e:
            print(f"[JOURNAL SEND] {e}")
            ok = False
    if ok:
        return True
    why = ("TG_JOURNAL_CHAT_ID is not set on Render" if not TG_JOURNAL_ID else
           "the journal channel rejected the message (check TG_JOURNAL_CHAT_ID and that the bot is admin)")
    now = time.time()
    head = ""
    if now - _JRNL_WARN["ts"] > 3600:
        _JRNL_WARN["ts"] = now
        head = f"⚠️ JOURNAL NOT DELIVERED: {why}.\n"
    try:
        send_tg(head + "📒 (journal copy)\n" + str(msg))
    except Exception as e:
        print(f"[JOURNAL FALLBACK] {e}")
    print(f"[JOURNAL NOT DELIVERED] {why}: {str(msg)[:160]}")
    return False


_orig_startup_channels_report = startup_channels_report


def startup_channels_report():
    _orig_startup_channels_report()
    try:
        if TG_JOURNAL_ID:
            ok = send_tg("📒 Niti Journal connected - every closed N1/N2/N3 trade will appear here.",
                         chat_id=TG_JOURNAL_ID)
            if not ok:
                send_tg("⚠️ Niti Journal channel not reachable - check TG_JOURNAL_CHAT_ID and that the bot is admin.\n"
                        "Until fixed, journal entries are copied to this chat.")
        else:
            send_tg("⚠️ TG_JOURNAL_CHAT_ID is not set - journal entries will be copied to this chat.")
    except Exception as e:
        print(f"[STARTUP JOURNAL CHECK] {e}")
    try:
        _n3_pick_route()
        if _N3_ROUTE["mode"] is None:
            send_tg("⚠️ N3: " + n3_route_text() +
                    "\nDeploy the Supabase Edge Function 'binance-n3' (code is in the bot file, N3 section).")
    except Exception as e:
        print(f"[STARTUP N3 ROUTE] {e}")


# ============================================================================
# N3 = THIN-COIN FAKE-SPIKE SHORT (live, real orders)                2026-10-29
# Spec = memory /areas/n3-thin-spike-short.md, exactly as backtested:
#   universe : BingX USDT perps, no NC* tokenized, no BTC; BingX 24h quote volume >= $1M
#   thin     : Binance futures 7-day avg daily quote volume <= $30M (measured on the 168
#              hourly bars that end 4 bars before the signal bar; coin not on Binance = 0;
#              listed on Binance with < 100 such bars -> skipped, as in the backtest)
#   signal   : on each CLOSED 1h bar: 4h return >= +12% AND last 1h bar >= +12% AND the
#              median 24h return of liquid alts >= -0.86%
#   entry    : SHORT at market right after the bar closes (= next 1h open)
#   exit     : stop +50% from entry, no TP, market close 48h after the entry open
#   size     : $50 notional (N3_NOTIONAL), 1x leverage by default (a +50% stop needs
#              <= 1x isolated or the position liquidates before the stop), cap 10
#   rules    : one signal per coin per 24h; skip a coin N2 (or any engine) holds
# Backtest cap10 $50: BingX Nov25-Jul26 3.8/wk 75% +$8.05/wk | BingX Jul29-Oct4 2026
# 18.0/wk 71% +$41.98/wk | Binance bull 23H2-24 2.1/wk 71% | 2025 10.1/wk 71% | 2026 16.5/wk 68%
# ============================================================================
N3 = {
    "tag": "n3", "name": "N3",
    "on": AUTO_RESUME_ON_START,
    "notional": float(os.environ.get("N3_NOTIONAL", 30)),       # 2026-12-06 N3 FINAL: $30 notional 2x
    "lev": int(os.environ.get("N3_LEV", 2)),
    "max_concurrent": int(os.environ.get("N3_MAX_OPEN", 10)),
    "r4": 0.12, "r1": 0.12, "med24_min": -1.0,               # 2026-12-14: alt-median filter (-0.86%) REMOVED. vm/n3_wide.py $/wk at $20
    # live vs no-breadth: Binance 2021 -0.38/-0.31, 2022 +0.25/+0.35, 2023 +0.22/+0.66, 2024 +0.61/+0.72, 2025 +3.74/+4.78, 2026 +3.34/+3.40;
    # BingX Dec25-Dec26 11.4/wk +$5.00 -> 16.4/wk +$5.41 (win 64% -> 63%). Better or equal in every year, +44% trades.
    "min_q24": 5e5, "max_bn_q7": 3e7, "bn_min_bars": 100,     # 2026-12-29 Faisal: floor $1M -> $500k, half size under $1M (vm/n3_floor.py, EXP027)
    "stop_pct": 0.20, "hold_h": 48, "cool_s": 86400,          # 2026-12-14: stop +30% -> +20% (BingX Dec25-Dec26 59.0R vs 32.8R; Binance 2021-26 96R vs 86R, positive in 5/6 years vs 4/6). TP = pre-spike close
    "late_s": int(os.environ.get("N3_LATE_SECONDS", 600)),
    "open": {}, "cool": {}, "done_bars": [], "last_note": "",
}
N3_LOCK = _threading.RLock()
N3_BAR = 3600000
BINANCE_FAPI_N3 = "https://fapi.binance.com"

# BingX name -> Binance futures name, for coins whose names differ (price-matched in the backtest)
N3_BN_ALIAS = {
    "1000000BABYDOGE-USDT": "1MBABYDOGEUSDT", "10000SATS-USDT": "1000SATSUSDT", "BEAM-USDT": "BEAMXUSDT",
    "BITLIGHT-USDT": "LIGHTUSDT", "BROCCOLI-USDT": "BROCCOLI714USDT", "CITREA-USDT": "CTRUSDT",
    "DATANETWORK-USDT": "DATAIPUSDT", "EDGEX-USDT": "EDGEUSDT", "FIGHTID-USDT": "FIGHTUSDT",
    "FLOKI-USDT": "1000FLOKIUSDT", "GENSYN-USDT": "AIGENSYNUSDT", "GRAMTON-USDT": "GRAMUSDT",
    "HYPERLANE-USDT": "HYPERUSDT", "LIGHTER-USDT": "LITUSDT", "LUNA-USDT": "LUNA2USDT",
    "LUNC-USDT": "1000LUNCUSDT", "METEORA-USDT": "METUSDT", "MIRANETWORK-USDT": "MIRAUSDT",
    "MONAD-USDT": "MONUSDT", "NEIROCTO-USDT": "NEIROUSDT", "NOMINA-USDT": "NOMUSDT",
    "OPENEDEN-USDT": "EDENUSDT", "OPENLEDGER-USDT": "OPENUSDT", "PLAYSOUT-USDT": "PLAYUSDT",
    "RATS-USDT": "1000RATSUSDT", "REDSTONE-USDT": "REDUSDT", "RON-USDT": "RONINUSDT",
    "SPACECOIN-USDT": "SPACEUSDT", "TRUMPSOL-USDT": "TRUMPUSDT",
}
_N3_BN = {"ts": 0.0, "syms": set()}


def n3_save():
    with N3_LOCK:
        st = {"open": N3["open"], "cool": N3["cool"], "done_bars": N3["done_bars"][-200:], "on": N3["on"]}
    state_put("n3_books", st)


def n3_load():
    b = state_get("n3_books", {}) or {}
    with N3_LOCK:
        N3["open"] = dict(b.get("open") or {})
        N3["cool"] = dict(b.get("cool") or {})
        N3["done_bars"] = list(b.get("done_bars") or [])
    print(f"[N3] state loaded: open {len(N3['open'])}")


_prev3_all_open_symbols = all_open_symbols


def all_open_symbols():
    s = set(_prev3_all_open_symbols())
    try:
        s |= set(N3["open"].keys())
    except Exception:
        pass
    return s


# Binance blocks Render's IP (same reason T3 uses Supabase). N3 tries Binance directly
# first; if that is blocked it goes through the Supabase Edge Function "binance-n3"
# (code in the comment below, deploy once), trying the same regions as T3.
#
# ---- supabase/functions/binance-n3/index.ts ----
# Deno.serve(async (req) => {
#   const u = new URL(req.url); const op = u.searchParams.get("op");
#   const B = "https://fapi.binance.com";
#   try {
#     if (op === "symbols") {
#       const j = await (await fetch(B + "/fapi/v1/exchangeInfo")).json();
#       const s = (j.symbols || []).filter((x: any) => x.quoteAsset === "USDT" &&
#                  x.contractType === "PERPETUAL").map((x: any) => x.symbol);
#       return Response.json({ symbols: s });
#     }
#     if (op === "klines") {
#       const q = new URLSearchParams({ symbol: u.searchParams.get("symbol") || "", interval: "1h",
#                  limit: u.searchParams.get("limit") || "200", endTime: u.searchParams.get("endTime") || "" });
#       const r = await fetch(B + "/fapi/v1/klines?" + q);
#       return new Response(await r.text(), { status: r.status, headers: { "content-type": "application/json" } });
#     }
#     return Response.json({ error: "bad op" }, { status: 400 });
#   } catch (e) { return Response.json({ error: String(e) }, { status: 502 }); }
# });
# ------------------------------------------------
# 2026-10-29: the function was deployed in Supabase as "rapid-responder" (Supabase picked
# the name). The bot tries both names, no Render setting needed.
N3_BN_FNS = [f for f in dict.fromkeys([os.environ.get("N3_BINANCE_FN", ""), "rapid-responder", "binance-n3"]) if f]
N3_BN_FN = N3_BN_FNS[0]
_N3_ROUTE = {"mode": None, "region": None, "fn": None, "ts": 0.0, "err": ""}


def _n3_fn_call(params, region, fn=None):
    url = SUPABASE_URL + "/functions/v1/" + (fn or _N3_ROUTE.get("fn") or N3_BN_FN)
    hd = {"apikey": SUPABASE_SERVICE_KEY, "Authorization": "Bearer " + SUPABASE_SERVICE_KEY, "x-region": region}
    r = requests.get(url, params=params, headers=hd, timeout=20)
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code} {r.text[:60]}")
    return r.json()


def _n3_direct_call(params):
    if params["op"] == "symbols":
        r = requests.get(BINANCE_FAPI_N3 + "/fapi/v1/exchangeInfo", timeout=15)
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code}")
        j = r.json()
        return {"symbols": [x.get("symbol") for x in j.get("symbols", []) or []
                            if x.get("quoteAsset") == "USDT" and x.get("contractType") == "PERPETUAL"]}
    q = {k: params[k] for k in ("symbol", "limit", "endTime")}
    q["interval"] = "1h"
    r = requests.get(BINANCE_FAPI_N3 + "/fapi/v1/klines", params=q, timeout=15)
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}")
    return r.json()


def _n3_pick_route():
    errs = []
    try:
        j = _n3_direct_call({"op": "symbols"})
        if j.get("symbols"):
            _N3_ROUTE.update(mode="direct", region=None, ts=time.time(), err="")
            return
    except Exception as e:
        errs.append(f"direct: {str(e)[:50]}")
    if SUPABASE_URL and SUPABASE_SERVICE_KEY:
        for fn in N3_BN_FNS:
            for reg in S1_REGIONS:
                try:
                    j = _n3_fn_call({"op": "symbols"}, reg, fn)
                    if j.get("symbols"):
                        _N3_ROUTE.update(mode="fn", region=reg, fn=fn, ts=time.time(), err="")
                        print(f"[N3 ROUTE] Binance via Supabase {fn} {reg}")
                        return
                    errs.append(f"{fn} {reg}: {str(j)[:50]}")
                except Exception as e:
                    errs.append(f"{fn} {reg}: {str(e)[:50]}")
                    if "404" in str(e):
                        break                              # this name does not exist - next name
    else:
        errs.append("SUPABASE_URL / SUPABASE_SERVICE_KEY not set")
    _N3_ROUTE.update(mode=None, region=None, ts=time.time(), err="; ".join(errs)[:300])
    print(f"[N3 ROUTE] Binance NOT reachable: {_N3_ROUTE['err']}")


def _n3_bn_get(params):
    """Binance data for N3 (direct or via Supabase). Raises on failure."""
    if _N3_ROUTE["mode"] is None and time.time() - _N3_ROUTE["ts"] > 600:
        _n3_pick_route()
    if _N3_ROUTE["mode"] == "direct":
        return _n3_direct_call(params)
    if _N3_ROUTE["mode"] == "fn":
        try:
            return _n3_fn_call(params, _N3_ROUTE["region"])
        except Exception:
            _N3_ROUTE.update(mode=None, ts=0.0)
            raise
    raise RuntimeError("Binance not reachable (" + (_N3_ROUTE["err"] or "no route") + ")")


def n3_route_text():
    if _N3_ROUTE["mode"] == "direct":
        return "Binance OK (direct)"
    if _N3_ROUTE["mode"] == "fn":
        return f"Binance OK (via Supabase {_N3_ROUTE.get('fn')} {_N3_ROUTE['region']})"
    if not _N3_ROUTE["ts"]:
        return "Binance not checked yet"
    return "Binance NOT REACHABLE - N3 cannot check the thin-coin rule and will NOT trade (" + _N3_ROUTE["err"] + ")"


def _n3_binance_symbols():
    if time.time() - _N3_BN["ts"] < 12 * 3600 and _N3_BN["syms"]:
        return _N3_BN["syms"]
    try:
        syms = set(_n3_bn_get({"op": "symbols"}).get("symbols") or [])
        if syms:
            _N3_BN.update({"ts": time.time(), "syms": syms})
    except Exception as e:
        print(f"[N3 BINANCE LIST] {e}")
    return _N3_BN["syms"]


def _n3_bn_symbol(sym):
    """BingX symbol -> Binance futures symbol, or None if not listed on Binance."""
    bn = _n3_binance_symbols()
    if not bn:
        return "ERR"
    if sym in N3_BN_ALIAS:
        a = N3_BN_ALIAS[sym]
        return a if a in bn else None
    b = str(sym).upper().split("-")[0]
    core = b
    for p in ("1000000", "10000", "1000", "1M"):
        if core.startswith(p) and len(core) > len(p):
            core = core[len(p):]
            break
    for p in ("", "1000", "1000000", "1M", "10000"):
        if p + core + "USDT" in bn:
            return p + core + "USDT"
    return None


def _n3_binance_q7(sym, signal_bar_ms):
    """7-day average daily Binance quote volume measured exactly like the backtest:
    mean of the 168 hourly bars ending 4 bars before the signal bar, x24.
    Returns (value, note). value None = skip (unknown / too little history)."""
    bsym = _n3_bn_symbol(sym)
    if bsym == "ERR":
        return None, "Binance symbol list unavailable"
    if bsym is None:
        return 0.0, "not on Binance"
    try:
        r = _n3_bn_get({"op": "klines", "symbol": bsym, "limit": 200,
                        "endTime": int(signal_bar_ms) + N3_BAR - 1})
        rows = [x for x in (r if isinstance(r, list) else []) if isinstance(x, list) and len(x) > 7]
    except Exception as e:
        return None, f"Binance klines failed ({e})"
    rows = [x for x in rows if int(x[0]) <= int(signal_bar_ms)]
    end = [x for x in rows if int(x[0]) <= int(signal_bar_ms) - 4 * N3_BAR]
    win = end[-168:]
    if len(win) < N3["bn_min_bars"]:
        return None, f"on Binance ({bsym}) but only {len(win)} h of history"
    q = sum(float(x[7]) for x in win) / len(win) * 24.0
    return q, f"Binance {bsym} 7d avg ${q / 1e6:.1f}M"


def _n3_med24(tick):
    vals = []
    for sym, t in tick.items():
        try:
            if not _clean_symbol(sym) or _coin_base(sym) == "BTC":
                continue
            if float(t.get("quoteVolume", 0) or 0) < N3["min_q24"]:
                continue
            op = float(t.get("openPrice", 0) or 0)
            last = float(t.get("lastPrice", 0) or 0)
            if op > 0 and last > 0:
                vals.append(last / op - 1)
        except Exception:
            pass
    if len(vals) < 20:
        return None
    vals.sort()
    m = len(vals) // 2
    return vals[m] if len(vals) % 2 else (vals[m - 1] + vals[m]) / 2


def _n3_candidates(tick):
    """Cheap ticker pre-filter. A 4h return >= +12% needs last >= 1.12 x the 24h low,
    and the backtest's BingX 24h volume rule (>= $1M)."""
    out = []
    for sym, t in tick.items():
        try:
            if not _clean_symbol(sym) or _coin_base(sym) == "BTC":
                continue
            if float(t.get("quoteVolume", 0) or 0) < N3["min_q24"] * 0.8:
                continue
            last = float(t.get("lastPrice", 0) or 0)
            lo = float(t.get("lowPrice", 0) or 0)
            if last > 0 and (lo <= 0 or last >= lo * (1 + N3["r4"] * 0.9)):
                out.append(sym)
        except Exception:
            pass
    return sorted(out)


def _n3_bars(sym, limit=40):
    cs = get_candles(sym, limit=limit, interval="1h") or []
    cs = [c for c in _closed_only(cs, N3_BAR) if _bar_ms(c) % N3_BAR == 0]
    out = []
    for c in sorted(cs, key=_bar_ms):
        try:
            out.append({"time": _bar_ms(c), "open": o(c), "high": h(c), "low": l(c), "close": cl(c),
                        "qv": cl(c) * v(c)})
        except Exception:
            pass
    return out


def n3_signal(bars, bar_ts):
    """bars = closed 1h bars, last one must be the signal bar. Returns (r4, r1, q24) or None."""
    if len(bars) < 25 or bars[-1]["time"] != bar_ts:
        return None
    C = [b["close"] for b in bars]
    if bars[-2]["time"] != bar_ts - N3_BAR or bars[-5]["time"] != bar_ts - 4 * N3_BAR:
        return None                      # gap in the hourly series -> do not guess
    r1 = C[-1] / C[-2] - 1
    r4 = C[-1] / C[-5] - 1
    q24 = sum(b["qv"] for b in bars[-24:])
    if r4 >= N3["r4"] and r1 >= N3["r1"] and q24 >= N3["min_q24"]:
        return r4, r1, q24, C[-2]          # C[-2] = close before the spike bar = take-profit level
    return None


def _n3_msg_signal(sym, px, r4, r1, why):
    send_tg(f"🔔 N3 SIGNAL (not opened: {why})\n{sym} SHORT ~{px_round(sym, px) if px else '?'}\n"
            f"4h {r4 * 100:+.0f}% | 1h {r1 * 100:+.0f}% | stop +{N3['stop_pct'] * 100:.0f}% | TP pre-spike close | 48h")


N3_FULL_Q24 = 1e6           # coins trading less than this a day on BingX get half the size


def n3_size_x(q24):
    return 1.0 if q24 is None or q24 >= N3_FULL_Q24 else 0.5


def n3_open(sym, sig, bar_ts):
    r4, r1, q24, bnote, pre = sig
    px = get_current_price(sym)
    if not px:
        return "no price"
    prec = symbol_precision.get(sym, 4)
    qty = round(N3["notional"] * n3_size_x(q24) / px, prec)
    # 2026-12-09: ALLO N3 was rejected (min 12.199, bot sent 10.048 after the 3% scale-down)
    qty = nx_min_qty(sym, qty, px * N3["stop_pct"])
    if qty <= 0:
        _n3_msg_signal(sym, px, r4, r1, "below BingX minimum order even at 6% risk")
        return "qty0"
    lev = max(1, min(N3["lev"], int(symbol_max_lev.get(sym, N3["lev"]) or N3["lev"])))
    need = qty * px / lev
    avail = get_available_margin()
    if avail is not None and avail < need * 1.1:
        _n3_msg_signal(sym, px, r4, r1, f"margin: need ${need:.1f}, free ${avail:.1f}")
        _st(N3, "skip_margin")
        return "margin"
    set_leverage_api(sym, lev)
    oid = place_market_order(sym, "SELL", qty, "SHORT")
    if not oid or oid == "N/A":
        _n3_msg_signal(sym, px, r4, r1, "BingX rejected the market order")
        return "rejected"
    time.sleep(1)
    fill = get_fill_price(oid, sym, 0.0) or px
    sl = fill * (1 + N3["stop_pct"])
    sl_id = place_sl_guarded(sym, "BUY", "SHORT", px_round(sym, sl), qty)
    if sl_id is None:
        place_market_order(sym, "BUY", qty, "SHORT")
        send_tg(f"⚠️ N3 {sym}: stop could not be placed - short closed at market (no naked risk).")
        send_journal(f"➖ N3 · {sym} · SHORT\nEntry {px_round(sym, fill)} → closed at market at once\n"
                     f"stop বসানো যায়নি, তাই সাথে সাথে বন্ধ (naked risk নেই)\nNiti Journal")
        return "no stop"
    tp = pre if fill > pre else fill * 0.97
    tp_id = place_tp_order(sym, "BUY", "SHORT", px_round(sym, tp), qty)
    if not tp_id or tp_id == "N/A":
        tp_id = None
    t = {"symbol": sym, "side": "SHORT", "qty": qty, "entry": fill, "sl": sl, "sl_id": sl_id,
         "tp": tp, "tp_id": tp_id, "tp_tries": 0,
         "lev": lev, "open_ts": time.time(), "bar_ts": int(bar_ts),
         "exit_due": (int(bar_ts) + (N3["hold_h"] + 1) * N3_BAR) / 1000.0,
         "r4": r4, "r1": r1, "bnote": bnote, "gone": 0}
    with N3_LOCK:
        N3["open"][sym] = t
    _st(N3, "fills")
    n3_save()
    print(f"[N3] OPEN {sym} SHORT {qty} @ {fill} SL {sl} lev {lev}")
    send_tg(f"✅ N3 {sym} SHORT FILLED\n"
            f"Entry {px_round(sym, fill)} | SL {px_round(sym, sl)} (+{N3['stop_pct'] * 100:.0f}%) | TP {px_round(sym, tp)} (pre-spike close) | max 48h\n"
            f"Notional ${qty * fill:.0f} | {lev}x | margin ${qty * fill / lev:.2f}\n"
            f"4h {r4 * 100:+.0f}% | 1h {r1 * 100:+.0f}% | {bnote}")
    return "opened"


def n3_finalize(sym, t, reason, pos=None):
    try:
        if pos is None:
            pos = _positions_map() or {}
        left = pos.get((sym, "SHORT"), 0)
        if left > 0:
            place_market_order(sym, "BUY", min(t["qty"], left), "SHORT")
            time.sleep(1)
        for _k in ("sl_id", "tp_id"):
            if t.get(_k):
                try:
                    cancel_order(sym, t[_k])
                except Exception:
                    pass
        exit_px = 0.0
        if reason == "gone":
            slf = get_fill_price(t["sl_id"], sym, 0.0) if t.get("sl_id") else 0.0
            tpf = get_fill_price(t["tp_id"], sym, 0.0) if t.get("tp_id") else 0.0
            if slf:
                reason, exit_px = "sl", slf
            elif tpf:
                reason, exit_px = "tp", tpf
        exit_px = exit_px or get_current_price(sym) or t["entry"]
        pnl = get_income_pnl(sym, t["open_ts"] * 1000 - 120000)
        est = pnl is None
        if est:
            pnl = -(exit_px - t["entry"]) * t["qty"] - 0.0011 * t["entry"] * t["qty"]
        notional = t["entry"] * t["qty"]
        emoji = "✅" if pnl > 0.1 else ("❌" if pnl < -0.1 else "➖")
        how = {"sl": "SL (+30%) লেগেছে", "tp": "TP লেগেছে (spike-এর আগের দামে ফিরেছে)", "time": "সময় শেষ (৪৮ ঘণ্টা), market-এ বন্ধ",
               "gone": "BingX-এ position বন্ধ পাওয়া গেছে"}.get(reason, reason)
        hrs = (time.time() - t["open_ts"]) / 3600.0
        send_journal(f"{emoji} N3 · {sym} · SHORT\n"
                     f"Entry {px_round(sym, t['entry'])} → Exit {px_round(sym, exit_px)}\n{how}\n"
                     f"PnL {'+' if pnl >= 0 else '-'}${abs(pnl):.2f} on ${notional:.0f} · {hrs:.1f} ঘণ্টা"
                     + (" (আনুমানিক)" if est else "") + "\nNiti Journal")
        send_tg(f"{emoji} N3 {sym} SHORT closed {'+' if pnl >= 0 else '-'}${abs(pnl):.2f} ({how})")
        with N3_LOCK:
            N3["open"].pop(sym, None)
            N_CLOSED.append({"tag": "n3", "symbol": sym, "side": "SHORT", "pnl": round(pnl, 2),
                             "r": round(pnl / max(notional, 1e-9), 4), "open_ts": t["open_ts"],
                             "close_ts": time.time()})
            closed = N_CLOSED[-2000:]
        state_put("n_closed", closed)
        _st(N3, "closed")
        n3_save()
        print(f"[N3] CLOSED {sym} {reason} pnl {pnl:.2f}")
    except Exception as ex:
        print(f"[N3 CLOSE {sym}] {ex}")


def n3_manage():
    if not N3["open"]:
        return
    pos = _positions_map()
    if pos is None:
        return
    now = time.time()
    for sym, t in list(N3["open"].items()):
        if now >= t["exit_due"]:
            n3_finalize(sym, t, "time", pos)
            continue
        if pos.get((sym, "SHORT"), 0) <= 0:
            t["gone"] = t.get("gone", 0) + 1
            if t["gone"] >= 2:
                n3_finalize(sym, t, "gone", pos)
            continue
        t["gone"] = 0
        if t.get("tp") and not t.get("tp_id") and t.get("tp_tries", 0) < 5:
            t["tp_tries"] = t.get("tp_tries", 0) + 1
            tid = place_tp_order(sym, "BUY", "SHORT", px_round(sym, t["tp"]), t["qty"])
            if tid and tid != "N/A":
                t["tp_id"] = tid
                n3_save()


def n3_scan(bar_ts):
    tick = _ticker_map()
    if not tick:
        return False
    med = _n3_med24(tick)
    cands = _n3_candidates(tick)
    late = time.time() - (bar_ts + N3_BAR) / 1000.0
    sigs = []
    for sym in cands:
        while api_backoff_active():
            time.sleep(20)
        try:
            bars = _n3_bars(sym, 40)
            s = n3_signal(bars, bar_ts)
            if s:
                sigs.append((sym, s, bars[-1]["close"]))
        except Exception as e:
            print(f"[N3 SCAN {sym}] {e}")
        time.sleep(N_REQ_PAUSE)
    opened = 0
    nfail = len(cands) - len(sigs)
    for sym, (r4, r1, q24, pre), last_c in sigs:
        why = None
        if sym in N3["cool"] and N3["cool"][sym] > bar_ts / 1000.0:
            globals()["why"]("N3", sym, "spike skipped: one signal per coin per 24h (cooldown)")
            continue                                   # one signal per coin per 24h (as backtested)
        with N3_LOCK:
            N3["cool"][sym] = bar_ts / 1000.0 + N3["cool_s"]
        if med is None:
            why = "market median unavailable"
        elif med < N3["med24_min"]:
            globals()["why"]("N3", sym, f"spike skipped: alt median 24h {med * 100:+.2f}% below {N3['med24_min'] * 100:+.2f}%")
            continue                                   # market filter fails -> not a signal
        bq7, bnote = _n3_binance_q7(sym, bar_ts)
        if bq7 is None:
            print(f"[N3] {sym} skipped: {bnote}")
            globals()["why"]("N3", sym, f"spike skipped: {bnote}")
            if "unavailable" in bnote or "failed" in bnote:
                _n3_msg_signal(sym, get_current_price(sym) or last_c, r4, r1,
                               "Binance data unreachable, thin-coin rule cannot be checked - " + n3_route_text())
            continue
        if bq7 > N3["max_bn_q7"]:
            print(f"[N3] {sym} skipped: fat coin ({bnote})")
            globals()["why"]("N3", sym, f"spike skipped: fat coin ({bnote}, limit ${N3['max_bn_q7'] / 1e6:.0f}M)")
            continue
        if not why:
            if not N3["on"]:
                why = "N3 is OFF"
            elif late > N3["late_s"]:
                why = f"bot {late / 60:.0f} min late"
            elif sym in N3["open"]:
                why = "already in a N3 trade"
            elif len(N3["open"]) >= N3["max_concurrent"]:
                why = f"N3 cap full ({len(N3['open'])}/{N3['max_concurrent']})"
            else:
                pos = _positions_map() or {}
                busy = (all_open_symbols() - set(N3["open"].keys())) | {sy for (sy, _p) in pos.keys()}
                if sym in busy:
                    why = "coin already used by another engine (N2 or other)"
        if why:
            globals()["why"]("N3", sym, f"spike not opened: {why}")
            _n3_msg_signal(sym, get_current_price(sym) or last_c, r4, r1, why)
            continue
        res = n3_open(sym, (r4, r1, q24, bnote, pre), bar_ts)
        if res == "opened":
            opened += 1
        else:
            globals()["why"]("N3", sym, f"spike not opened: {res}")
    meds = f"{med * 100:+.2f}%" if med is not None else "n/a"
    why_funnel("N3", bar_ts, [("BingX coins", len(tick)), ("ticker pre-filter (>= +10.8% off 24h low, vol)", len(cands)),
                              ("spike 1h>=12% & 4h>=12% & vol>=1M", len(sigs)), ("opened", opened)], f"alt median 24h {meds}")
    N3["last_note"] = (f"{datetime.fromtimestamp(bar_ts / 1000 + 3600, timezone.utc).strftime('%m-%d %H:%M')} UTC: "
                       f"{len(cands)} checked, {len(sigs)} spike(s), {opened} opened, alt median 24h {meds}")
    if sigs:
        print("[N3] " + N3["last_note"])
    return True


def n3_loop():
    time.sleep(90)
    while True:
        try:
            now_ms = int(time.time() * 1000)
            boundary = now_ms // N3_BAR * N3_BAR
            bar_ts = boundary - N3_BAR
            if bar_ts not in N3["done_bars"] and now_ms - boundary >= 20000:
                if n3_scan(bar_ts):
                    N3["done_bars"].append(bar_ts)
                    N3["done_bars"] = N3["done_bars"][-200:]
                    N3["cool"] = {s: v for s, v in N3["cool"].items() if v > time.time()}
                    n3_save()
            n3_manage()
        except Exception as ex:
            print(f"[N3 LOOP] {ex}")
        time.sleep(30)


def n3_startup_verify():
    pos = _positions_map() or {}
    for sym, t in list(N3["open"].items()):
        try:
            if pos.get((sym, "SHORT"), 0) <= 0:
                continue                                   # manage loop finalizes it after two checks
            sl_id, _sp, _tid, _tp = get_open_orders_for(sym)
            if sl_id is None:
                sl_id = place_sl_guarded(sym, "BUY", "SHORT", px_round(sym, t["sl"]), t["qty"])
                print(f"[N3] {sym} stop re-placed after restart -> {sl_id}")
            t["sl_id"] = sl_id
        except Exception as ex:
            print(f"[N3 VERIFY {sym}] {ex}")
    n3_save()


def n3_status_lines():
    if _N3_ROUTE["mode"] is None:
        try:
            _n3_pick_route()                               # /n3 always shows a fresh check
        except Exception as e:
            print(f"[N3 ROUTE] {e}")
    on = "ON" if N3["on"] else "OFF - send /n3_start"
    opens = ", ".join(f"{s} (exit {datetime.fromtimestamp(t['exit_due'], timezone.utc).strftime('%m-%d %H:%M')})"
                      for s, t in N3["open"].items()) or "none"
    return (f"N3 (thin-coin fake-spike SHORT, 1h, stop +30%, TP pre-spike close, 48h): {on} | ${N3['notional']:.0f} notional "
            f"{N3['lev']}x | open {len(N3['open'])}/{N3['max_concurrent']}\n"
            f"  open: {opens}\n  last scan: {N3.get('last_note') or 'not yet'}\n  data: {n3_route_text()}")


_orig_n_report_lines = n_report_lines


def n_report_lines(since_ts):
    out = _orig_n_report_lines(since_ts)
    try:
        n, wr, p = _agg_closed(_n_rows(since_ts, "n3"))
        out.append(f"N3: {n} trades | win {wr:.0f}% | {'+' if p >= 0 else '-'}${abs(p):.2f} | open {len(N3['open'])}")
    except Exception as e:
        print(f"[N3 REPORT] {e}")
    return out


_orig_n_status_text = n_status_text


def n_status_text():
    base = _orig_n_status_text()
    try:
        return base + "\n" + n3_status_lines()
    except Exception as e:
        return base + f"\nN3: status unavailable ({e})"


_orig_n_cmd_start = _n_cmd_start


def _n_cmd_start(_on):
    _orig_n_cmd_start(_on)
    N3["on"] = True
    n3_save()
    _on.append("N3 LIVE")


_orig_n_cmd_stop = _n_cmd_stop


def _n_cmd_stop():
    _orig_n_cmd_stop()
    N3["on"] = False
    n3_save()


_orig_n_handle_cmd = _n_handle_cmd


def _n_handle_cmd(text):
    t = text.strip().lower()
    if t in ("/n3_start", "/n3_stop"):
        N3["on"] = t.endswith("start")
        n3_save()
        send_tg("N3 " + ("ON (live orders, $%.0f notional, %dx, cap %d)" % (N3["notional"], N3["lev"], N3["max_concurrent"])
                         if N3["on"] else "OFF (open trades keep their +30% stop, TP and 48h exit)"))
        return True
    if t in ("/n3", "/n3_status"):
        send_tg(n3_status_lines())
        return True
    return _orig_n_handle_cmd(text)


# ============================================================================
# N4 = FUNDING-FARMER SHORT (live, real orders)                          2026-10-30
# Spec = memory /areas/n4-funding-short.md, exactly as backtested:
#   idea     : when funding is deeply negative, retail longs buy before the settlement to
#              collect it and sell right after it -> price drops in the first hour
#   universe : BingX USDT perps, no NC* tokenized, no BTC
#   signal   : the SETTLED funding print of a coin is <= -0.30%
#   entry    : SHORT at market right after that settlement (bot checks every few seconds)
#   exit     : stop +8% from entry, no TP; market close 60 min after entry OR 15 min before
#              the coin's next settlement, whichever comes first (never pays funding)
#   size     : $50 notional (N4_NOTIONAL), 5x leverage (margin ~$10), cap 10
#   rules    : skip a coin any other engine (N2/N3/...) holds; one trade per settlement
# Backtest BingX, 0.1%/side, $50: bear Nov25-Jul26 41/wk win 61% +$11.57/wk |
# recent Jul29-Oct4 2026 75/wk win 59% +$24.35/wk | OKX Jul27-Oct27 2026 33/wk 61% +$10.60/wk
# ============================================================================
N4 = {
    "tag": "n4", "name": "N4",
    "on": False,   # 2026-12-08 RETIRED here: Faisal moved N4 to its own bot (VM omee-n4-live, separate sub-account, 5-min exit)
    "notional": float(os.environ.get("N4_NOTIONAL", 50)),
    "lev": int(os.environ.get("N4_LEV", 5)),
    "max_concurrent": int(os.environ.get("N4_MAX_OPEN", 10)),
    "fr_max": -0.0075, "pre_fr": -0.005, "sl_pct": 0.08,      # 2026-12-06 N4 fix: settled funding <= -0.75%
    "max_hold": 3600, "exit_before": 900,
    "late_s": int(os.environ.get("N4_LATE_SECONDS", 300)),
    "open": {}, "done": {}, "last_note": "", "last_sig": "",
}
N4_LOCK = _threading.RLock()
_N4_PREM = {"ts": 0.0, "map": {}, "err": ""}     # sym -> (lastFundingRate, nextFundingTime ms)
_N4_WATCH = {}                                    # sym -> (rate seen before settlement, settlement ms, prev settlement ms)
_N4_RETRY = {}                                    # (sym, settlement ms) -> hit still waiting for the settled print
_N4_TRY = {}                                      # (sym, settlement ms) -> last try ms


def n4_save():
    with N4_LOCK:
        st = {"open": N4["open"], "done": dict(list(N4["done"].items())[-500:])}
    state_put("n4_books", st)


def n4_load():
    b = state_get("n4_books", {}) or {}
    with N4_LOCK:
        N4["open"] = dict(b.get("open") or {})
        N4["done"] = dict(b.get("done") or {})
    print(f"[N4] state loaded: open {len(N4['open'])}")


_prev4_all_open_symbols = all_open_symbols


def all_open_symbols():
    s = set(_prev4_all_open_symbols())
    try:
        s |= set(N4["open"].keys())
    except Exception:
        pass
    return s


def _n4_premium_all():
    """All symbols' predicted funding + next settlement time in one call."""
    try:
        r = requests.get(BASE_URL + "/openApi/swap/v2/quote/premiumIndex", timeout=10).json()
        d = r.get("data")
        if isinstance(d, dict):
            d = [d]
        out = {}
        for x in d or []:
            try:
                sym = x.get("symbol", "")
                fr = x.get("lastFundingRate")
                nft = int(x.get("nextFundingTime") or 0)
                if sym and fr is not None and nft > 0:
                    out[sym] = (float(fr), nft)
            except Exception:
                pass
        if out:
            _N4_PREM.update({"ts": time.time(), "map": out, "err": ""})
        else:
            _N4_PREM["err"] = f"premiumIndex returned no rows ({str(r)[:80]})"
    except Exception as e:
        _N4_PREM["err"] = f"premiumIndex failed ({str(e)[:80]})"
    return _N4_PREM["map"]


def _n4_next_settlement(sym):
    try:
        r = requests.get(BASE_URL + "/openApi/swap/v2/quote/premiumIndex", params={"symbol": sym}, timeout=8).json()
        d = r.get("data")
        if isinstance(d, list):
            d = d[0] if d else None
        return int(d.get("nextFundingTime") or 0) if d else 0
    except Exception:
        return 0


def _n4_settled(sym, expect_ms):
    """The settled funding print at expect_ms (no cache). Returns rate or None."""
    try:
        r = requests.get(BASE_URL + "/openApi/swap/v2/quote/fundingRate",
                         params={"symbol": sym, "limit": 3}, timeout=8).json()
        d = r.get("data") or []
        if isinstance(d, dict):
            d = [d]
        for x in d:
            ft = int(x.get("fundingTime") or 0)
            if abs(ft - expect_ms) <= 60000:
                return float(x.get("fundingRate"))
    except Exception as e:
        print(f"[N4 FUNDING {sym}] {e}")
    return None


def _n4_msg_signal(sym, fr, why):
    N4["last_sig"] = f"{sym} {fr * 100:.2f}% - not opened: {why}"
    send_tg(f"🔔 N4 SIGNAL (not opened: {why})\n{sym} SHORT after funding {fr * 100:.2f}%\n"
            f"stop +8% | exit <=60 min")


def n4_open(sym, fr, settle_ms, prev_ms):
    px = get_current_price(sym)
    if not px:
        _n4_msg_signal(sym, fr, "no price")
        return "no price"
    prec = symbol_precision.get(sym, 4)
    qty = round(N4["notional"] / px, prec)
    if qty <= 0:
        _n4_msg_signal(sym, fr, "qty rounds to 0")
        return "qty0"
    lev = max(1, min(N4["lev"], int(symbol_max_lev.get(sym, N4["lev"]) or N4["lev"])))
    need = qty * px / lev
    avail = get_available_margin()
    if avail is not None and avail < need * 1.2:
        _n4_msg_signal(sym, fr, f"margin: need ${need:.1f}, free ${avail:.1f}")
        _st(N4, "skip_margin")
        return "margin"
    set_leverage_api(sym, lev)
    oid = place_market_order(sym, "SELL", qty, "SHORT")
    if not oid or oid == "N/A":
        _n4_msg_signal(sym, fr, "BingX rejected the market order")
        return "rejected"
    time.sleep(1)
    fill = get_fill_price(oid, sym, 0.0) or px
    sl = fill * (1 + N4["sl_pct"])
    sl_id = place_sl_guarded(sym, "BUY", "SHORT", px_round(sym, sl), qty)
    if sl_id is None:
        place_market_order(sym, "BUY", qty, "SHORT")
        send_tg(f"⚠️ N4 {sym}: stop could not be placed - short closed at market (no naked risk).")
        send_journal(f"➖ N4 · {sym} · SHORT\nEntry {px_round(sym, fill)} → closed at market at once\n"
                     f"stop বসানো যায়নি, তাই সাথে সাথে বন্ধ (naked risk নেই)\nNiti Journal")
        return "no stop"
    now = time.time()
    nxt = _n4_next_settlement(sym)
    if not nxt or nxt <= settle_ms:
        nxt = settle_ms + max(3600000, settle_ms - prev_ms if prev_ms else 3600000)
    exit_due = min(now + N4["max_hold"], nxt / 1000.0 - N4["exit_before"])
    if exit_due <= now + 60:
        exit_due = now + 60
    t = {"symbol": sym, "side": "SHORT", "qty": qty, "entry": fill, "sl": sl, "sl_id": sl_id,
         "lev": lev, "open_ts": now, "settle_ms": int(settle_ms), "next_ms": int(nxt),
         "exit_due": exit_due, "fr": fr, "gone": 0}
    with N4_LOCK:
        N4["open"][sym] = t
    _st(N4, "fills")
    n4_save()
    print(f"[N4] OPEN {sym} SHORT {qty} @ {fill} SL {sl} lev {lev} fr {fr}")
    send_tg(f"✅ N4 {sym} SHORT FILLED\n"
            f"Entry {px_round(sym, fill)} | SL {px_round(sym, sl)} (+8%) | no TP | exit "
            f"{datetime.fromtimestamp(exit_due, timezone.utc).strftime('%H:%M')} UTC\n"
            f"Notional ${qty * fill:.0f} | {lev}x | margin ${qty * fill / lev:.2f}\n"
            f"settled funding {fr * 100:.2f}%")
    return "opened"


def n4_finalize(sym, t, reason, pos=None):
    try:
        if pos is None:
            pos = _positions_map() or {}
        left = pos.get((sym, "SHORT"), 0)
        if left > 0:
            place_market_order(sym, "BUY", min(t["qty"], left), "SHORT")
            time.sleep(1)
        if t.get("sl_id"):
            try:
                cancel_order(sym, t["sl_id"])
            except Exception:
                pass
        exit_px = 0.0
        if reason == "gone":
            slf = get_fill_price(t["sl_id"], sym, 0.0) if t.get("sl_id") else 0.0
            if slf:
                reason, exit_px = "sl", slf
        exit_px = exit_px or get_current_price(sym) or t["entry"]
        pnl = get_income_pnl(sym, t["open_ts"] * 1000 - 120000)
        est = pnl is None
        if est:
            pnl = -(exit_px - t["entry"]) * t["qty"] - 0.0011 * t["entry"] * t["qty"]
        notional = t["entry"] * t["qty"]
        emoji = "✅" if pnl > 0.1 else ("❌" if pnl < -0.1 else "➖")
        how = {"sl": "SL (+8%) লেগেছে", "time": "সময় শেষ, market-এ বন্ধ",
               "gone": "BingX-এ position বন্ধ পাওয়া গেছে"}.get(reason, reason)
        mins = (time.time() - t["open_ts"]) / 60.0
        send_journal(f"{emoji} N4 · {sym} · SHORT\n"
                     f"Entry {px_round(sym, t['entry'])} → Exit {px_round(sym, exit_px)}\n{how}\n"
                     f"PnL {'+' if pnl >= 0 else '-'}${abs(pnl):.2f} on ${notional:.0f} · {mins:.0f} মিনিট"
                     + (" (আনুমানিক)" if est else "") + f" · funding {t.get('fr', 0) * 100:.2f}%\nNiti Journal")
        send_tg(f"{emoji} N4 {sym} SHORT closed {'+' if pnl >= 0 else '-'}${abs(pnl):.2f} ({how})")
        with N4_LOCK:
            N4["open"].pop(sym, None)
            N_CLOSED.append({"tag": "n4", "symbol": sym, "side": "SHORT", "pnl": round(pnl, 2),
                             "r": round(pnl / max(notional, 1e-9), 4), "open_ts": t["open_ts"],
                             "close_ts": time.time()})
            closed = N_CLOSED[-2000:]
        state_put("n_closed", closed)
        _st(N4, "closed")
        n4_save()
        print(f"[N4] CLOSED {sym} {reason} pnl {pnl:.2f}")
    except Exception as ex:
        print(f"[N4 CLOSE {sym}] {ex}")


def n4_manage():
    if not N4["open"]:
        return
    now = time.time()
    due = [s for s, t in N4["open"].items() if now >= t["exit_due"]]
    pos = _positions_map()
    if pos is None:
        return
    for sym, t in list(N4["open"].items()):
        if sym in due:
            n4_finalize(sym, t, "time", pos)
            continue
        if pos.get((sym, "SHORT"), 0) <= 0:
            t["gone"] = t.get("gone", 0) + 1
            if t["gone"] >= 2:
                n4_finalize(sym, t, "gone", pos)
            continue
        t["gone"] = 0


def n4_check_settlements():
    """Called every few seconds. Finds coins whose settlement just passed with a deeply
    negative print and opens the short."""
    now_ms = int(time.time() * 1000)
    hits = []
    for sym, (fr, sms, pms) in list(_N4_WATCH.items()):
        if now_ms < sms + 2000:
            continue
        _N4_WATCH.pop(sym, None)
        key = f"{sym}:{sms}"
        if key in N4["done"]:
            continue
        N4["done"][key] = 1
        hits.append((sym, fr, sms, pms))
    opened = 0
    # 2026-12-07: BingX publishes the settled print with a delay; the old 3 x 2 s retry skipped EVERY
    # candidate (4/4 on 12-05/06, 1000XEC at -1.31% included). Now each hit is retried on every call
    # (every few seconds) for up to 3 min, inside the 5-min late window.
    for h in hits:
        _N4_RETRY[(h[0], h[2])] = h
    hits = list(_N4_RETRY.values())
    ready = []
    for sym, fr_pre, sms, pms in hits:
        if now_ms - _N4_TRY.get((sym, sms), 0) < 8000:
            continue                                    # one try per coin every ~8 s
        _N4_TRY[(sym, sms)] = now_ms
        settled = _n4_settled(sym, sms)
        age = now_ms - sms
        if settled is None and age < 90000:
            continue                                    # keep waiting
        if settled is None and age < 180000 and fr_pre > N4["fr_max"]:
            continue
        _N4_RETRY.pop((sym, sms), None)
        _N4_TRY.pop((sym, sms), None)
        if settled is None:
            if fr_pre <= N4["fr_max"]:
                settled = fr_pre                        # last predicted rate seconds before settlement
                print(f"[N4] {sym} settled print still missing after {age / 1000:.0f}s - using the last predicted {fr_pre * 100:.2f}%")
            else:
                print(f"[N4] {sym} settled print not found after {age / 1000:.0f}s (pre {fr_pre * 100:.2f}%) - skipped")
                globals()["why"]("N4", sym, f"skipped: settled funding print missing after {age / 1000:.0f}s, predicted {fr_pre * 100:.2f}% not deep enough")
                continue
        ready.append((sym, fr_pre, sms, pms, settled))
    for sym, fr_pre, sms, pms, settled in ready:
        if settled > N4["fr_max"]:
            globals()["why"]("N4", sym, f"no signal: settled funding {settled * 100:.2f}% is above {N4['fr_max'] * 100:.2f}% (predicted was {fr_pre * 100:.2f}%)")
            continue                                    # settled above -0.75% -> not a signal
        late = time.time() - sms / 1000.0
        why = None
        if not N4["on"]:
            why = "N4 is OFF"
        elif late > N4["late_s"]:
            why = f"bot {late / 60:.0f} min late"
        elif sym in N4["open"]:
            why = "already in a N4 trade"
        elif len(N4["open"]) >= N4["max_concurrent"]:
            why = f"N4 cap full ({len(N4['open'])}/{N4['max_concurrent']})"
        else:
            pos = _positions_map() or {}
            busy = (all_open_symbols() - set(N4["open"].keys())) | {sy for (sy, _p) in pos.keys()}
            if sym in busy:
                why = "coin already used by another engine (N2/N3 or other)"
        if why:
            globals()["why"]("N4", sym, f"funding {settled * 100:.2f}% not traded: {why}")
            _n4_msg_signal(sym, settled, why)
            continue
        res = n4_open(sym, settled, sms, pms)
        if res == "opened":
            opened += 1
        else:
            globals()["why"]("N4", sym, f"funding {settled * 100:.2f}% not opened: {res}")
    if ready:
        hits = ready
        N4["last_note"] = (f"{datetime.now(timezone.utc).strftime('%m-%d %H:%M')} UTC: "
                           f"{len(hits)} coin(s) settled near/below {N4['pre_fr'] * 100:.2f}%, {opened} opened")
        if len(N4["done"]) > 800:
            N4["done"] = dict(list(N4["done"].items())[-500:])
        n4_save()


def n4_refresh_watch():
    m = _n4_premium_all()
    for sym, (fr, nft) in m.items():
        try:
            if not _clean_symbol(sym) or _coin_base(sym) == "BTC":
                continue
        except Exception:
            continue
        old = _N4_WATCH.get(sym)
        if fr <= N4["pre_fr"]:
            prev = old[2] if old else 0
            if old and old[1] != nft:
                prev = old[1]
            _N4_WATCH[sym] = (fr, nft, prev)
        elif old and old[1] == nft:
            _N4_WATCH.pop(sym, None)                   # rate recovered before its settlement


def n4_loop():
    time.sleep(100)
    last_ref = 0.0
    last_man = 0.0
    while True:
        try:
            now = time.time()
            # refresh the funding snapshot every 30 s (every 10 s in the 3 minutes before an hour mark)
            near = (now % 3600) > 3420
            if now - last_ref >= (10 if near else 30):
                n4_refresh_watch()
                last_ref = now
            if _N4_WATCH:
                n4_check_settlements()
            if now - last_man >= 10:
                n4_manage()
                last_man = now
        except Exception as ex:
            print(f"[N4 LOOP] {ex}")
        time.sleep(2)


def n4_startup_verify():
    pos = _positions_map() or {}
    for sym, t in list(N4["open"].items()):
        try:
            if pos.get((sym, "SHORT"), 0) <= 0:
                continue                                   # manage loop finalizes it after two checks
            sl_id, _sp, _tid, _tp = get_open_orders_for(sym)
            if sl_id is None:
                sl_id = place_sl_guarded(sym, "BUY", "SHORT", px_round(sym, t["sl"]), t["qty"])
                print(f"[N4] {sym} stop re-placed after restart -> {sl_id}")
            t["sl_id"] = sl_id
        except Exception as ex:
            print(f"[N4 VERIFY {sym}] {ex}")
    n4_save()


def n4_status_lines():
    on = "ON" if N4["on"] else "OFF - send /n4_start"
    opens = ", ".join(f"{s} (exit {datetime.fromtimestamp(t['exit_due'], timezone.utc).strftime('%H:%M')})"
                      for s, t in N4["open"].items()) or "none"
    data = ("OK" if _N4_PREM["map"] and time.time() - _N4_PREM["ts"] < 120 else
            ("NOT OK - " + (_N4_PREM["err"] or "no funding snapshot yet")))
    watch = ", ".join(f"{s} {v[0] * 100:.2f}%" for s, v in sorted(_N4_WATCH.items(), key=lambda kv: kv[1][0])[:6]) or "none"
    return (f"N4 (funding-farmer SHORT, funding <= -0.75%, stop +8%, <=60 min): {on} | ${N4['notional']:.0f} "
            f"notional {N4['lev']}x | open {len(N4['open'])}/{N4['max_concurrent']}\n"
            f"  open: {opens}\n  watching (next settlement <= -0.50%): {watch}\n"
            f"  last: {N4.get('last_note') or 'no settlement signal yet'}\n  funding data: {data}")


_orig4_n_report_lines = n_report_lines


def n_report_lines(since_ts):
    out = _orig4_n_report_lines(since_ts)
    try:
        n, wr, p = _agg_closed(_n_rows(since_ts, "n4"))
        out.append(f"N4: {n} trades | win {wr:.0f}% | {'+' if p >= 0 else '-'}${abs(p):.2f} | open {len(N4['open'])}")
    except Exception as e:
        print(f"[N4 REPORT] {e}")
    return out


_orig4_n_status_text = n_status_text


def n_status_text():
    base = _orig4_n_status_text()
    try:
        return base + "\n" + n4_status_lines()
    except Exception as e:
        return base + f"\nN4: status unavailable ({e})"


_orig4_n_cmd_start = _n_cmd_start


def _n_cmd_start(_on):
    _orig4_n_cmd_start(_on)
    N4["on"] = False   # 2026-12-08: N4 retired in this bot (runs on the VM bot omee-n4-live)


_orig4_n_cmd_stop = _n_cmd_stop


def _n_cmd_stop():
    _orig4_n_cmd_stop()
    N4["on"] = False


_orig4_n_handle_cmd = _n_handle_cmd


def _n_handle_cmd(text):
    t = text.strip().lower()
    if t in ("/n4_start", "/n4_stop"):
        N4["on"] = False   # 2026-12-08: N4 retired in this bot (runs on the VM bot omee-n4-live); open trades keep their exits
        send_tg("N4 is retired in this bot. It now runs as its own bot on the VM (separate sub-account, 5-min exit). Open N4 trades here keep their +8% stop and time exit.")
        return True
        N4["on"] = t.endswith("start")
        send_tg("N4 " + ("ON (live orders, $%.0f notional, %dx, cap %d)" % (N4["notional"], N4["lev"], N4["max_concurrent"])
                         if N4["on"] else "OFF (open trades keep their +8% stop and time exit)"))
        return True
    if t in ("/n4", "/n4_status"):
        send_tg(n4_status_lines())
        return True
    return _orig4_n_handle_cmd(text)


# ============================================================================
# NX = DECEMBER 2026 N-SET (live, real orders)                           2026-12-06
# Faisal confirmed the whole N1-N7 set (memory /areas/live-set-2026-12.md). This block:
#   * retires the old N1 (Niti 12h): no new entries, existing positions keep their exits
#   * N1  = funding squeeze SHORT (ex-T2 SHORT), 1h
#   * N2  = Zone Sweep (existing N2Z code) changed to: LONGS only, settled funding < 0,
#           stop 5 ATR, TP 3R, 12h flat (no 36h extension, no 1.3R guard)
#   * N3  = stop +30%, TP at the pre-spike 1h close, $30 notional 2x (edited in the N3 block)
#   * N4  = settled funding <= -0.75% (edited in the N4 block)
#   * N5  = 4h AMD: box manipulation + expansion, LIMIT at box POC, breadth 75% in the trade
#           direction, switch ON only while breadth > 50%
#   * N6  = 1h EMA40 pullback SHORT with EMA SCALP RK 2h Sell state, stop 3 ATR, 50% at 0.75R,
#           rest TP 4R, ON only while breadth > 70%, close >= 0.372 ATR below EMA40
#   * N7  = 1h deep-dip LONG: bottom 2% of the 24h range + next close above that bar's high,
#           stop 8 x (ATR/2), trail armed at +5% exits on 1.5% give-back, 4 days max
#   * one shared $200 margin ceiling across every N engine; one position per coin
# Breadth = share of liquid alts (7d avg daily $ volume >= $1M, 800+ hourly bars) whose
# 1h close is below their own 1h EMA800, last completed hour (same as the backtest).
# Backtests: chart-connector vm branch (tser3, n2_r5, n3tp_omee, omee_v2, n6_q, ltest4,
# acct7). $200 account BingX Jul 6 - Nov 30 2026: 67 trades/wk, win 69%, +$573 ($3 N7 risk).
# ============================================================================
# ============================================================================
# 2026-12-07 WHY RECORDER (Faisal: "kon strategy keno kaj korche na, bot theke collect koro").
# Every engine now writes, for each closed bar:
#   [FUNNEL] <engine> <bar UTC>: how many coins passed each rule, step by step, and how many opened
#   [WHY] <engine> <coin>: the exact reason a coin that (nearly) signalled was NOT traded
# Kept in memory + state file "why_log" (last 3000 lines), Telegram /why shows the latest funnels and skips.
WHY_LOG = []
WHY_FUNNEL = {}
_WHY_LOCK = _threading.Lock()


def why(eng, sym, reason):
    rec = {"ts": int(time.time()), "eng": eng, "sym": sym, "why": str(reason)[:200]}
    with _WHY_LOCK:
        WHY_LOG.append(rec)
        del WHY_LOG[:-3000]
    print(f"[WHY] {eng} {sym}: {reason}")


def why_funnel(eng, bar_ts, steps, note=""):
    """steps = list of (label, count) in rule order."""
    when = datetime.fromtimestamp(bar_ts / 1000, timezone.utc).strftime('%m-%d %H:%M')
    line = " > ".join(f"{k} {v}" for k, v in steps) + (f" | {note}" if note else "")
    with _WHY_LOCK:
        WHY_FUNNEL[eng] = f"{when} bar: {line}"
    print(f"[FUNNEL] {eng} {when} UTC bar: {line}")


def why_save():
    try:
        with _WHY_LOCK:
            state_put("why_log", {"log": WHY_LOG[-3000:], "funnel": WHY_FUNNEL})
    except Exception as e:
        print(f"[WHY SAVE] {e}")


def why_load():
    try:
        d = state_get("why_log") or {}
        WHY_LOG.extend(d.get("log", [])[-3000:])
        WHY_FUNNEL.update(d.get("funnel", {}))
    except Exception as e:
        print(f"[WHY LOAD] {e}")


NX_ACCOUNT_CAP = float(os.environ.get("NX_ACCOUNT_CAP", 200))
# 2026-12-07 CAPITULATION PAUSE (rebound study, chart-connector vm rb_state / rb_gen, Binance 2021-2026):
# when >= 90% of liquid alts are below their 1h EMA800 OR the median liquid alt is >= 40% below its
# 30-day high, the trend shorts N1, N5 (short side) and N6 take no NEW entries. Those trades averaged
# -0.035R (N1), -0.15R (N5), -0.06..-0.28R (N6) and removed -114R (2021-24) / -75R (2025-26) of losses;
# N3 / N4 / N7 do well in the same hours and keep running.
NX_CAPIT_BR = 0.90
NX_CAPIT_DD = -0.40
_NX_EQ = {"t": 0.0, "v": None}


def nx_cap():
    """Shared margin ceiling = min($200, live account equity). 2026-12-07: the account holds ~$33 while the
    ceiling was a fixed $200, so N5 kept sending limits BingX could not fund (rejected every ~23 s)."""
    if time.time() - _NX_EQ["t"] > 300:
        v = None
        try:
            v = get_balance()
        except Exception:
            v = None
        _NX_EQ["t"] = time.time()
        if v:
            _NX_EQ["v"] = v
    v = _NX_EQ["v"]
    return NX_ACCOUNT_CAP if not v else min(NX_ACCOUNT_CAP, v)
NX_H1 = 3600000
NX_H2 = 7200000
NX_H4 = 14400000
NX_LOCK = _threading.RLock()

NX = {
    "n1": {"tag": "nx1", "name": "N1", "on": AUTO_RESUME_ON_START, "risk": 3.0, "lev": 10, "max_concurrent": 10,
           "open": {}, "cool": {}, "last_note": ""},
    "n5": {"tag": "nx5", "name": "N5", "on": AUTO_RESUME_ON_START, "risk": 10.0, "lev": 10, "max_concurrent": 10,
           "open": {}, "pending": {}, "last_note": ""},
    "n6": {"tag": "nx6", "name": "N6", "on": AUTO_RESUME_ON_START, "risk": 3.0, "lev": 10, "max_concurrent": 10,
           "open": {}, "last_note": "", "uni": [], "uni_day": -1},
    "n7": {"tag": "nx7", "name": "N7", "on": AUTO_RESUME_ON_START, "risk": 3.0, "lev": 10, "max_concurrent": 10,
           "open": {}, "cool": {}, "watch": {}, "last_note": ""},
}
NXB = {"hour": None, "value": None, "count": 0, "hist": {}, "note": "not computed yet", "dd30": None, "dd_hist": {}}
NXC = {}            # sym -> {"t","o","h","l","c","qv": lists of closed 1h bars (<= 1500), "ema": EMA800, "n": bars seen}
NX_STATE = {"done_hour": None, "done_4h": None}

# ---- old N1 (Niti 12h) retired: no new entries
try:
    N1_ENG["max_concurrent"] = 0
    N1_ENG["name"] = "old N1 (12h, retired)"
    N_CTRL["n1"] = False
except Exception as _e:
    print(f"[NX] old N1 retire: {_e}")

# ---- N2 = Zone Sweep, LONGS only + funding < 0, stop 5 ATR, TP 3R, 12h flat
N2Z.update({"sl_atr": 5.0, "tp_r": 3.0, "hold_bars": 48, "ext_thr": 1e9, "guard_r": 1e9})
_nx_n2z_signal_orig = n2z_signal
_NX_FUND = {}
_NX_FUND_ERR = {}      # sym -> why the last funding lookup gave nothing (WHY recorder)


def _nx_last_funding(sym):
    """Last SETTLED funding print of a coin (cached 5 min). None if unknown."""
    c = _NX_FUND.get(sym)
    if c and time.time() - c[0] < 300:
        return c[1]
    val = None
    try:
        r = requests.get(BASE_URL + "/openApi/swap/v2/quote/fundingRate", params={"symbol": sym, "limit": 5}, timeout=8).json()
        d = r.get("data") or []
        if isinstance(d, dict):
            d = [d]
        d = [x for x in d if x.get("fundingRate") is not None and int(x.get("fundingTime") or 0) <= time.time() * 1000]
        if d:
            val = float(max(d, key=lambda x: int(x.get("fundingTime") or 0)).get("fundingRate"))
        else:
            _NX_FUND_ERR[sym] = f"BingX fundingRate returned no print (code {r.get('code')} {str(r.get('msg', ''))[:40]})"
    except Exception as e:
        print(f"[NX FUNDING {sym}] {e}")
        _NX_FUND_ERR[sym] = f"fundingRate call failed ({e})"
    _NX_FUND[sym] = (time.time(), val)
    return val


_NX_N2_SYM = {"sym": None}


def n2z_signal(O, H, L, C, Q, i):
    s = _nx_n2z_signal_orig(O, H, L, C, Q, i)
    if not s or s[0] != "LONG":
        return None
    sym = _NX_N2_SYM.get("sym")
    if sym:
        fr = _nx_last_funding(sym)
        if fr is None or not fr < 0:
            return None
    return s


_nx_n2z_bars_orig = _n2z_bars


def _n2z_bars(sym, limit):
    _NX_N2_SYM["sym"] = sym           # n2z_scan fetches the bars right before it calls n2z_signal
    return _nx_n2z_bars_orig(sym, limit)


# ---------------------------------------------------------------- maths (pure python)
def _nx_ema(x, n, seed=None):
    a = 2.0 / (n + 1)
    out = []
    e = seed
    for v_ in x:
        e = v_ if e is None else a * v_ + (1 - a) * e
        out.append(e)
    return out


def _nx_rma(x, n):
    out = []
    e = None
    for v_ in x:
        e = v_ if e is None else e + (v_ - e) / n
        out.append(e)
    return out


def _nx_tr(H, L, C):
    return [H[0] - L[0]] + [max(H[k] - L[k], abs(H[k] - C[k - 1]), abs(L[k] - C[k - 1])) for k in range(1, len(C))]


def _nx_bars(sym, interval, limit, bar_ms, end_time=None):
    cs = get_candles(sym, limit=limit, interval=interval, end_time=end_time) or []
    cs = [c for c in _closed_only(cs, bar_ms) if _bar_ms(c) % bar_ms == 0]
    out = []
    seen = set()
    for c in sorted(cs, key=_bar_ms):
        try:
            t = _bar_ms(c)
            if t in seen:
                continue
            seen.add(t)
            out.append((t, o(c), h(c), l(c), cl(c), v(c)))
        except Exception:
            pass
    return out


# ---------------------------------------------------------------- shared 1h cache + breadth
def _nx_cache_put(sym, bars):
    d = NXC.get(sym)
    if d is None or not d["t"] or (bars and bars[0][0] > d["t"][-1] + 8 * NX_H1 and len(bars) < 100):
        d = {"t": [], "o": [], "h": [], "l": [], "c": [], "qv": [], "ema": None, "n": 0}
        NXC[sym] = d
    for (t, o_, h_, l_, c_, v_) in bars:
        if d["t"] and t <= d["t"][-1]:
            continue                                # (a missing hour is simply skipped, like the backtest's bar series)
        d["t"].append(t); d["o"].append(o_); d["h"].append(h_); d["l"].append(l_); d["c"].append(c_)
        d["qv"].append(c_ * v_)
        d["ema"] = c_ if d["ema"] is None else (2.0 / 801) * c_ + (1 - 2.0 / 801) * d["ema"]
        d["n"] += 1
    for k in ("t", "o", "h", "l", "c", "qv"):
        if len(d[k]) > 1500:
            del d[k][:len(d[k]) - 1500]
    return d


def nx_refresh_cache(hour_ts):
    """Bring every coin's closed 1h bars up to the bar that opened at hour_ts.
    New coins load 1440 bars (EMA800 seed), known coins only the newest few bars."""
    tick = _ticker_map()
    if not tick:
        return False
    syms = []
    for sym, t in tick.items():
        try:
            if _clean_symbol(sym) and _coin_base(sym) != "BTC" and float(t.get("quoteVolume", 0) or 0) >= 2e5:
                syms.append(sym)
        except Exception:
            pass
    for sym in list(NXC.keys()):
        if sym not in tick:
            NXC.pop(sym, None)
    loaded = 0
    for sym in sorted(syms):
        while api_backoff_active():
            time.sleep(20)
        d = NXC.get(sym)
        try:
            if d and d["t"] and d["t"][-1] >= hour_ts:
                continue
            if d and d["t"] and hour_ts - d["t"][-1] <= 5 * NX_H1:
                bars = _nx_bars(sym, "1h", 8, NX_H1)
            else:
                bars = _nx_bars(sym, "1h", 1440, NX_H1)
                loaded += 1
            if bars:
                _nx_cache_put(sym, bars)
        except Exception as e:
            print(f"[NX CACHE {sym}] {e}")
        time.sleep(N_REQ_PAUSE)
    if loaded:
        print(f"[NX] 1h cache: {len(NXC)} coins, {loaded} loaded in full")
    return True


def nx_breadth(hour_ts):
    """Share of liquid alts with the hour_ts bar's close below their own EMA800.
    2026-12-07: also the median drawdown of the liquid alts from their 30-day (720 x 1h) high
    (NXB["dd30"], capitulation pause)."""
    below = cnt = 0
    dds = []
    day0 = hour_ts // 86400000 * 86400000
    for sym, d in NXC.items():
        try:
            if not d["t"] or d["t"][-1] != hour_ts or len(d["t"]) < 200:
                continue
            # 7d average daily $ volume of the 7 FULL days before this bar's day (backtest: rolling(7).shift(1))
            q = 0.0
            k = len(d["t"]) - 1
            while k >= 0 and d["t"][k] >= day0:
                k -= 1
            cut = day0 - 7 * 86400000
            n_ = 0
            while k >= 0 and d["t"][k] >= cut:
                q += d["qv"][k]; k -= 1; n_ += 1
            if k >= 0 and d["t"][0] > cut or n_ == 0 or q / 7.0 < 1e6:   # needs 7 days of history; a missing hour counts as 0
                continue
            hi30 = max(d["h"][-720:])
            if hi30 > 0:
                dds.append(d["c"][-1] / hi30 - 1.0)
            if d["n"] < 800:
                continue
            cnt += 1
            if d["c"][-1] < d["ema"]:
                below += 1
        except Exception:
            pass
    val = below / cnt if cnt >= 30 else None
    NXB.update({"hour": hour_ts, "value": val, "count": cnt,
                "note": (f"{val * 100:.0f}% of {cnt} liquid alts below EMA800" if val is not None
                         else f"not enough coins ({cnt}) - engines that need breadth stay idle")})
    NXB["hist"][hour_ts] = val
    for k_ in [k_ for k_ in NXB["hist"] if k_ < hour_ts - 3 * 86400000]:
        NXB["hist"].pop(k_, None)
    dd = None
    if len(dds) >= 30:
        dds.sort()
        m_ = len(dds) // 2
        dd = dds[m_] if len(dds) % 2 else 0.5 * (dds[m_ - 1] + dds[m_])
    NXB["dd30"] = dd
    NXB["dd_hist"][hour_ts] = dd
    for k_ in [k_ for k_ in NXB["dd_hist"] if k_ < hour_ts - 3 * 86400000]:
        NXB["dd_hist"].pop(k_, None)
    on, note = nx_capitulation(hour_ts)
    NXB["note"] += f" | median alt {dd * 100:.0f}% from 30d high" if dd is not None else ""
    if on != NXB.get("capit_on"):
        if NXB.get("capit_on") is not None:
            send_tg(("🛑 " if on else "✅ ") + note)
        NXB["capit_on"] = on
    return val


def nx_capitulation(hour_ts=None):
    """(on, note): capitulation pause for the trend shorts N1 / N5-short / N6 (see NX_CAPIT_*)."""
    if hour_ts is None:
        br, dd = NXB.get("value"), NXB.get("dd30")
    else:
        br, dd = NXB["hist"].get(hour_ts), NXB["dd_hist"].get(hour_ts)
    on = (br is not None and br >= NX_CAPIT_BR) or (dd is not None and dd <= NX_CAPIT_DD)
    note = (f"capitulation pause {'ON - N1/N5 short/N6 take no new shorts' if on else 'off'} "
            f"(breadth {'n/a' if br is None else f'{br * 100:.0f}%'} vs {NX_CAPIT_BR * 100:.0f}%, "
            f"median alt {'n/a' if dd is None else f'{dd * 100:.0f}%'} from 30d high vs {NX_CAPIT_DD * 100:.0f}%)")
    return on, note


# ---------------------------------------------------------------- shared account rules
def nx_margin_used():
    tot = 0.0
    books = [N3["open"], N4["open"], N2Z["open"]] + [e["open"] for e in NX.values()]
    for b in books:
        for t in list(b.values()):
            try:
                tot += float(t["qty"]) * float(t["entry"]) / max(1.0, float(t.get("lev", 1)))
            except Exception:
                pass
    # 2026-12-09: only N5 limits that actually REST on BingX (have an order id) hold margin.
    # Before, 4 unplaced N5 setups (sized at the old $10 risk) were counted as ~$23 "in use", the
    # ceiling read "in use $27 of $20" and every N1/N5/N6/N7 entry was refused from 12-08 00:00 on.
    for t in list(NX["n5"]["pending"].values()):
        if not t.get("oid"):
            continue
        try:
            tot += float(t["qty"]) * float(t["entry"]) / max(1.0, float(t.get("lev", 1)))
        except Exception:
            pass
    return tot


def nx_busy(sym, own=None, mine=()):
    """True if another engine (or any BingX position) already holds this coin.
    own = this engine's open book; mine = extra keys of this engine to ignore (N5 pending)."""
    if own is not None and sym in own:
        return True
    s = set(all_open_symbols()) - set(mine)
    if own is not None:
        s -= set(own.keys())
    if sym in s:
        return True
    pos = _positions_map() or {}
    return any(sy == sym for (sy, _p) in pos.keys())


_nx_avail_orig = get_available_margin


def get_available_margin():
    """2026-12-06: every engine's entry check sees at most the room left under the shared $200
    ceiling (N2/N3/N4 call this before opening; the NX engines check it too)."""
    a = _nx_avail_orig()
    try:
        room = nx_cap() - nx_margin_used()
    except Exception:
        return a
    return room if a is None else min(a, room)


_prevx_all_open_symbols = all_open_symbols


def all_open_symbols():
    s = set(_prevx_all_open_symbols())
    try:
        for e in NX.values():
            s |= set(e["open"].keys())
        s |= set(NX["n5"]["pending"].keys())
    except Exception:
        pass
    return s


def nx_save():
    with NX_LOCK:
        st = {k: {"open": e["open"], "cool": e.get("cool", {}), "pending": e.get("pending", {}),
                  "watch": e.get("watch", {}), "on": e["on"]} for k, e in NX.items()}
    state_put("nx_books", st)


def nx_load():
    b = state_get("nx_books", {}) or {}
    with NX_LOCK:
        for k, e in NX.items():
            x = b.get(k) or {}
            e["open"] = dict(x.get("open") or {})
            if "cool" in e:
                e["cool"] = dict(x.get("cool") or {})
            if "pending" in e:
                e["pending"] = dict(x.get("pending") or {})
            if "watch" in e:
                e["watch"] = dict(x.get("watch") or {})
    try:                                    # 2026-12-24: live N7 JOE long (opened 08:02 UTC) lost from the book by the Supabase outage
        if "JOE-USDT" not in NX["n7"]["open"] and time.time() < 1798095600 + 97 * 3600:
            for p in get_open_positions():
                if p["symbol"] == "JOE-USDT" and p["pos_side"] == "LONG" and abs(p["amt"] - 1294) < 1 and abs(p["avg"] / 0.01815 - 1) < 0.005:
                    sid, sp, _a, _b = get_open_orders_for("JOE-USDT")
                    with NX_LOCK:
                        NX["n7"]["open"]["JOE-USDT"] = {
                            "symbol": "JOE-USDT", "side": "LONG", "qty": p["amt"], "entry": p["avg"], "sl": sp or 0.01584181893843071, "tp": None,
                            "sl_id": sid, "tp_id": None, "tp_tries": 0, "lev": 5, "open_ts": 1798099320.0, "gone": 0, "R": 0.00230818,
                            "exit_due": 1798095600 + 97 * 3600, "peak": 0.01879, "armed": False, "bar_ts": 1798095600000}
                    nx_save()
                    print(f"[NX] JOE-USDT put back into the N7 book (stop {sp}, order {sid})")
    except Exception as ex:
        print(f"[NX JOE] {ex}")
    try:                                    # 2027-01-01: two NS5 shorts opened while saving was off (HTTP 500) - put them back
        lost = {"PROVE-USDT": (230.92, 0.1131, 0.12599, 0.09351, 5, 1798722060.0),
                "CLAWDE-USDT": (14778, 0.001156, 0.00137, 0.0008625, 3, 1798754460.0)}
        want = {s_: v for s_, v in lost.items() if s_ not in NX["ns5"]["open"] and time.time() < v[5] + 49 * 3600}
        for p in (get_open_positions() if want else []):
            v = want.get(p["symbol"])
            if not v or p["pos_side"] != "SHORT" or p["cross"] or abs(p["amt"] / v[0] - 1) > 0.005 or abs(p["avg"] / v[1] - 1) > 0.005:
                continue
            sym = p["symbol"]
            sid, sp, tid, _tp = get_open_orders_for(sym)
            with NX_LOCK:
                NX["ns5"]["open"][sym] = {
                    "symbol": sym, "side": "SHORT", "qty": p["amt"], "entry": p["avg"], "sl": sp or v[2], "tp": v[3],
                    "sl_id": sid, "tp_id": tid, "tp_tries": 0, "lev": int(p["lev"] or v[4]), "open_ts": v[5], "gone": 0,
                    "R": abs(v[2] - v[1]), "exit_due": v[5] + 48 * 3600, "bar_ts": int(v[5] // 3600) * 3600000 - 3600000}
            nx_save()
            print(f"[NS5] {sym} put back into the NS5 book (stop {sid}, tp {tid})")
    except Exception as ex:
        print(f"[NS5 PUT BACK] {ex}")
    print("[NX] state loaded: " + ", ".join(f"{e['name']} open {len(e['open'])}" for e in NX.values()))


def _nx_msg_signal(e, sym, side, entry, sl, tp, why):
    if e["name"] in N_REMOVED:
        return
    globals()["why"](e["name"], sym, f"signal {side} not opened: {why}")
    send_tg(f"🔔 {e['name']} SIGNAL (not opened: {why})\n{sym} {side} ~{px_round(sym, entry) if entry else '?'}\n"
            f"SL {px_round(sym, sl) if sl else '?'}" + (f" | TP {px_round(sym, tp)}" if tp else ""))


def _nx_gate(e, sym, side, entry, sl, tp, need_margin):
    """Common pre-trade checks. Returns None if the trade may open, else the reason."""
    _ev = nx_event_pause()
    if _ev:
        return f"event pause: {_ev}"
    if e["name"] in N_REMOVED:
        return f"{e['name']} removed, slot empty"
    if e["name"] in NX_LIVE_PAUSED:
        return f"{e['name']} live paused, paper only ({NX_LIVE_PAUSED[e['name']]})"
    if not e["on"]:
        return f"{e['name']} is OFF"
    if sym in e["open"] or sym in e.get("pending", {}):
        return f"already in a {e['name']} trade"
    if len(e["open"]) + len(e.get("pending", {})) >= e["max_concurrent"]:
        return f"{e['name']} cap full ({len(e['open'])}/{e['max_concurrent']})"
    if nx_busy(sym, e["open"]):
        return "coin already used by another engine"
    used = nx_margin_used()
    cap_ = nx_cap() - float(e.get("reserve", 0))     # 2026-12-24: N5 leaves room for N3
    if used + need_margin > cap_:
        return f"account full (in use ${used:.0f} of ${cap_:.0f}, need ${need_margin:.0f})"
    avail = get_available_margin()
    if avail is not None and avail < need_margin * 1.15:
        return f"margin: need ${need_margin:.1f}, free ${avail:.1f}"
    return None


def _nx_lev(e, sym, stop_pct):
    """2026-12-06 fix (HBAR N6 short was LIQUIDATED: stop +10.3% at 10x isolated -> liquidation came first).
    Leverage is capped so the liquidation price sits well beyond the stop: lev <= 1 / (1.5 x stop%)
    (same rule N2 uses). A +10% stop -> 6x, +25% -> 2x, +50% -> 1x."""
    lev = int(1.0 / max(1.5 * stop_pct, 1e-6))
    cap = min(e["lev"], int(symbol_max_lev.get(sym, e["lev"]) or e["lev"]))
    return max(1, min(lev, cap))


def _nx_market_open(e, sym, side, sl, tp, risk, extra=None, tp_qty_frac=1.0):
    """Market entry, stop (and TP) on the exchange. qty = risk / |fill - sl|."""
    d = 1 if side == "LONG" else -1
    px = get_current_price(sym)
    if not px:
        globals()["why"](e["name"], sym, "signal not opened: no current price from BingX")
        return "no price"
    dist = d * (px - sl)
    if dist <= 0:
        _nx_msg_signal(e, sym, side, px, sl, tp, "price already beyond the stop")
        return "bad stop"
    prec = symbol_precision.get(sym, 4)
    risk = nx_risk(risk, e.get("risk_pct"))
    qty = nx_min_qty(sym, round(risk / dist, prec), dist)
    if qty <= 0:
        _nx_msg_signal(e, sym, side, px, sl, tp, "below BingX minimum order even at 6% risk")
        return "qty0"
    lev = _nx_lev(e, sym, dist / px)
    why = _nx_gate(e, sym, side, px, sl, tp, qty * px / lev)
    if why:
        _nx_msg_signal(e, sym, side, px, sl, tp, why)
        return "gate"
    set_leverage_api(sym, lev)
    oid = place_market_order(sym, "BUY" if d == 1 else "SELL", qty, side)
    if not oid or oid == "N/A":
        _nx_msg_signal(e, sym, side, px, sl, tp, "BingX rejected the market order")
        return "rejected"
    time.sleep(1)
    fill = get_fill_price(oid, sym, 0.0) or px
    cs = "SELL" if d == 1 else "BUY"
    sl_id = place_sl_guarded(sym, cs, side, px_round(sym, sl), qty)
    if sl_id is None:
        place_market_order(sym, cs, qty, side)
        send_tg(f"⚠️ {e['name']} {sym}: stop could not be placed - closed at market (no naked risk).")
        send_journal(f"➖ {e['name']} · {sym} · {side}\nstop বসানো যায়নি, তাই সাথে সাথে market-এ বন্ধ (naked risk নেই)\nNiti Journal")
        return "no stop"
    tp_id = None
    if tp:
        tq = round(qty * tp_qty_frac, prec) if tp_qty_frac < 1 else qty
        tp_id = place_tp_order(sym, cs, side, px_round(sym, tp), tq)
        if not tp_id or tp_id == "N/A":
            tp_id = None
    t = {"symbol": sym, "side": side, "qty": qty, "entry": fill, "sl": sl, "tp": tp, "sl_id": sl_id,
         "tp_id": tp_id, "tp_tries": 0, "lev": lev, "open_ts": time.time(), "gone": 0, "R": abs(fill - sl)}
    if extra:
        t.update(extra)
    with NX_LOCK:
        e["open"][sym] = t
    _st(e, "fills")
    nx_save()
    print(f"[{e['name']}] OPEN {sym} {side} {qty} @ {fill} SL {sl} TP {tp} lev {lev}")
    send_tg(f"✅ {e['name']} {sym} {side} FILLED\nEntry {px_round(sym, fill)} | SL {px_round(sym, sl)}"
            + (f" | TP {px_round(sym, tp)}" if tp else " | no TP") + "\n"
            f"Risk ${risk:.0f} | {lev}x | margin ${qty * fill / lev:.2f}"
            + ("" if (tp_id or not tp) else "\n⚠️ TP order not accepted yet - bot will retry"))
    return "opened"


def nx_finalize(e, sym, t, reason, pos=None):
    try:
        if pos is None:
            pos = _positions_map() or {}
        side = t["side"]
        d = 1 if side == "LONG" else -1
        cs = "SELL" if d == 1 else "BUY"
        left = pos.get((sym, side), 0)
        if left > 0:
            place_market_order(sym, cs, left, side)
            time.sleep(1)
        for k in ("sl_id", "tp_id", "tp2_id"):
            if t.get(k):
                try:
                    cancel_order(sym, t[k])
                except Exception:
                    pass
        exit_px = get_current_price(sym) or t["entry"]
        pnl = get_income_pnl(sym, t["open_ts"] * 1000 - 120000)
        est = pnl is None
        if est:
            pnl = d * (exit_px - t["entry"]) * t["qty"] - 0.0011 * t["entry"] * t["qty"]
        notional = t["entry"] * t["qty"]
        emoji = "✅" if pnl > 0.1 else ("❌" if pnl < -0.1 else "➖")
        how = {"time": "সময় শেষ, market-এ বন্ধ", "gone": "BingX-এ position বন্ধ (SL/TP/trail)",
               "trail": "trail stop লেগেছে"}.get(reason, reason)
        hrs = (time.time() - t["open_ts"]) / 3600.0
        send_journal(f"{emoji} {e['name']} · {sym} · {side}\n"
                     f"Entry {px_round(sym, t['entry'])} → Exit ~{px_round(sym, exit_px)}\n{how}\n"
                     f"PnL {'+' if pnl >= 0 else '-'}${abs(pnl):.2f} on ${notional:.0f} · {hrs:.1f} ঘণ্টা"
                     + (" (আনুমানিক)" if est else "") + "\nNiti Journal")
        send_tg(f"{emoji} {e['name']} {sym} {side} closed {'+' if pnl >= 0 else '-'}${abs(pnl):.2f} ({how})")
        with NX_LOCK:
            e["open"].pop(sym, None)
            N_CLOSED.append({"tag": e["tag"], "symbol": sym, "side": side, "pnl": round(pnl, 2),
                             "r": round(pnl / max(notional, 1e-9), 4), "open_ts": t["open_ts"], "close_ts": time.time()})
            closed = N_CLOSED[-2000:]
        state_put("n_closed", closed)
        _st(e, "closed")
        nx_save()
        print(f"[{e['name']}] CLOSED {sym} {reason} pnl {pnl:.2f}")
    except Exception as ex:
        print(f"[{e['name']} CLOSE {sym}] {ex}")


# ---------------------------------------------------------------- N1 funding squeeze short (1h)
def nx_n1_scan(hour_ts):
    e = NX["n1"]
    sigs = 0
    # 2026-12-24 N1 v3 (chart-connector vm/n1_front2.py): entry unchanged, exits TP 0.4R / 48h -> TP 2R / 168h, and only while
    # < 30% of liquid alts are over their 1h EMA50 and 55-92% are under EMA800. At real costs the 0.4R target was break-even
    # or negative (Binance 2020-24 -0.02..-0.06R). v3 at $10 risk, trades/wk, win, $/wk: Binance 2022 4.9 58% +12.1; 2020-21
    # 2.4 51% +1.3; 2023-24 4.8 52% +2.5; 2025-26 11.3 53% +6.4; BingX live 1y 5.4 62% +13.1. A random coin shorted in the same
    # hours earns about the same, so the edge is the market gate (shared with N5 v4) -> paper only.
    br_, ab_, _l = nx_n5_state(hour_ts)
    if br_ is None or not (ab_ < 0.30 and 0.55 < br_ < 0.92):
        cap_note = (f"N1 gate closed (under EMA800 {'n/a' if br_ is None else f'{br_ * 100:.0f}%'}, "
                    f"over EMA50 {'n/a' if ab_ is None else f'{ab_ * 100:.0f}%'}; needs 55-92% and < 30%)")
        e["last_note"] = f"{datetime.fromtimestamp(hour_ts / 1000 + 3600, timezone.utc).strftime('%m-%d %H:%M')} UTC: {cap_note}"
        why_funnel("N1", hour_ts, [("coins", len(NXC))], "NO SCAN - " + cap_note)
        return
    k = dict.fromkeys(("coins", "bar ok", "24h vol>=1M", "24h +5..30%", "below top1% 6/12/24h", "ATR>=1.2%",
                       "no cooldown", "funding<=-0.03%", "stop 1..25%", "opened"), 0)
    fna = fpos = 0
    for sym, d in list(NXC.items()):
        k["coins"] += 1
        try:
            if not d["t"] or d["t"][-1] != hour_ts or len(d["c"]) < 60:
                continue
            k["bar ok"] += 1
            C, H, L = d["c"], d["h"], d["l"]
            i = len(C) - 1
            if sum(d["qv"][-24:]) < 1e6:
                continue
            k["24h vol>=1M"] += 1
            r96 = C[i] / C[i - 24] - 1
            if not (0.05 <= r96 <= 0.30):
                continue
            k["24h +5..30%"] += 1
            ok = True
            for W in (6, 12, 24):
                hh, ll = max(H[i - W + 1:i + 1]), min(L[i - W + 1:i + 1])
                if not (hh > ll) or (C[i] - ll) / (hh - ll) >= 0.99:
                    ok = False
                    break
            if not ok:
                continue
            k["below top1% 6/12/24h"] += 1
            atr = _atr_wilder_first(H, L, C)[i]
            if atr / C[i] < 0.012:
                continue
            k["ATR>=1.2%"] += 1
            if sym in e["cool"] and e["cool"][sym] > hour_ts:
                why("N1", sym, "candidate skipped: 8h cooldown after an earlier signal")
                continue
            k["no cooldown"] += 1
            _NX_FUND_ERR.pop(sym, None)
            fr = _nx_last_funding(sym)
            if fr is None:
                fna += 1
                why("N1", sym, f"candidate skipped: funding unknown - {_NX_FUND_ERR.get(sym, 'no print')}")
                continue
            if fr > -0.0003:
                fpos += 1
                continue
            k["funding<=-0.03%"] += 1
            e["cool"][sym] = hour_ts + 8 * NX_H1            # 8h cooldown from the signal bar (backtest thin 8)
            sl = C[i] + 5.0 * atr
            dist = sl - C[i]
            if dist / C[i] > 0.25 or dist / C[i] < 0.01:
                why("N1", sym, f"signal skipped: stop {dist / C[i] * 100:.1f}% away (allowed 1-25%)")
                continue
            k["stop 1..25%"] += 1
            tp = C[i] - 2.0 * dist
            sigs += 1
            due = (hour_ts + 169 * NX_H1) / 1000.0
            if _nx_market_open(e, sym, "SHORT", sl, tp, e["risk"], {"exit_due": due, "fr": fr, "bar_ts": hour_ts}) == "opened":
                k["opened"] += 1
        except Exception as ex:
            print(f"[N1 SCAN {sym}] {ex}")
            why("N1", sym, f"scan error: {ex}")
    why_funnel("N1", hour_ts, list(k.items()), f"funding n/a {fna}, funding above -0.03% {fpos}")
    e["last_note"] = f"{datetime.fromtimestamp(hour_ts / 1000 + 3600, timezone.utc).strftime('%m-%d %H:%M')} UTC: {sigs} signal(s)"


# ---------------------------------------------------------------- N7 deep-dip long (1h)
# 2026-12-14 N7 market gate: open a deep-dip long only while the median liquid-alt 72h return >= -10%
# (alts not in a broad multi-day crash). Binance R per year 2021-26 base -22.7/+1.0/+4.7/+29.7/-11.5/+30.3
# -> gated +0.3/+0.5/+6.7/+10.9/+23.2/+30.7 (positive every year, win 71% -> 75%); BingX Dec25-Dec26
# +39.2R -> +39.4R, 74% -> 76% win. Plateau: -3%..-7% also positive every year.
N7_MED72_MIN = -0.10


def nx_alt_med72(hour_ts):
    v = sorted(d["c"][-1] / d["c"][-73] - 1 for d in NXC.values()
               if len(d["t"]) >= 80 and d["t"][-1] == hour_ts and d["c"][-73] > 0)
    return v[len(v) // 2] if len(v) >= 50 else None


def nx_n7_scan(hour_ts):
    e = NX["n7"]
    sigs = 0
    med72 = nx_alt_med72(hour_ts)
    k = dict.fromkeys(("dips waiting", "confirmed (close > dip high)", "stop 0.5..50%", "opened"), 0)
    # 1) confirmations for coins that hit the deep-dip mask one bar earlier
    for sym, w in list(e["watch"].items()):
        e["watch"].pop(sym, None)
        k["dips waiting"] += 1
        d = NXC.get(sym)
        try:
            if not d or d["t"][-1] != hour_ts or d["t"][-2] != w["bar"]:
                why("N7", sym, "dip dropped: hourly bars missing / gap, confirmation not checkable")
                continue
            C, H, L = d["c"], d["h"], d["l"]
            j = len(C) - 1
            if not C[j] > w["hi"]:
                why("N7", sym, f"dip not confirmed: close {C[j]:.6g} not above the dip bar high {w['hi']:.6g}")
                continue
            k["confirmed (close > dip high)"] += 1
            atr = 0.5 * _atr_wilder_first(H, L, C)[j]
            sl = C[j] - 8.0 * atr
            if sl <= 0 or not (0.005 <= (C[j] - sl) / C[j] <= 0.5):
                why("N7", sym, f"signal skipped: stop {((C[j] - sl) / C[j] * 100) if C[j] else 0:.1f}% away (allowed 0.5-50%)")
                continue
            k["stop 0.5..50%"] += 1
            if med72 is not None and med72 < N7_MED72_MIN:
                why("N7", sym, f"signal skipped: alt median 72h {med72*100:.1f}% < {N7_MED72_MIN*100:.0f}% (market gate)")
                continue
            sigs += 1
            due = (hour_ts + 97 * NX_H1) / 1000.0
            if _nx_market_open(e, sym, "LONG", sl, None, e["risk"], {"exit_due": due, "peak": C[j], "armed": False, "bar_ts": hour_ts}) == "opened":
                k["opened"] += 1
        except Exception as ex:
            print(f"[N7 CONFIRM {sym}] {ex}")
            why("N7", sym, f"scan error: {ex}")
    # 2) new deep-dip bars (bottom 2% of the 24h range, ATR/2 >= 1.2%, 24h $vol >= $1M)
    for sym, d in list(NXC.items()):
        try:
            if not d["t"] or d["t"][-1] != hour_ts or len(d["c"]) < 60:
                continue
            if sym in e["cool"] and e["cool"][sym] > hour_ts:
                continue
            C, H, L = d["c"], d["h"], d["l"]
            i = len(C) - 1
            if sum(d["qv"][-24:]) < 1e6:
                continue
            hh, ll = max(H[i - 23:i + 1]), min(L[i - 23:i + 1])
            if not hh > ll or (C[i] - ll) / (hh - ll) > 0.02:
                continue
            if 0.5 * _atr_wilder_first(H, L, C)[i] / C[i] < 0.012:
                continue
            e["cool"][sym] = hour_ts + 24 * NX_H1
            e["watch"][sym] = {"bar": hour_ts, "hi": H[i]}
        except Exception as ex:
            print(f"[N7 SCAN {sym}] {ex}")
    e["cool"] = {s: v_ for s, v_ in e["cool"].items() if v_ > hour_ts}
    why_funnel("N7", hour_ts, list(k.items()) + [("new dips (bottom 2% of 24h, ATR ok, vol ok)", len(e["watch"]))])
    e["last_note"] = (f"{datetime.fromtimestamp(hour_ts / 1000 + 3600, timezone.utc).strftime('%m-%d %H:%M')} UTC: "
                      f"{sigs} entry(ies), {len(e['watch'])} dip(s) waiting for confirmation")


# ---------------------------------------------------------------- N6 EMA40 short (1h) + RK 2h state
def _nx_rk_state(sym):
    """EMA SCALP by RK (Strategy 2, ADX 20 rising) on closed 2h bars -> last state (+1 Buy, -1 Sell, 0)."""
    bars = _nx_bars(sym, "2h", 1000, NX_H2)
    for _try in range(2):                                    # 2026-12-09: BingX 100410 "retry later" lost N6 candidates; retry
        if len(bars) >= 300:
            break
        time.sleep(2.0 + 2.0 * _try)
        bars = _nx_bars(sym, "2h", 1000, NX_H2)
        print(f"[N6 RK] {sym} 2h retry {_try + 1}: got {len(bars)} bars")
    if len(bars) < 300:
        return None
    O = [b[1] for b in bars]; H = [b[2] for b in bars]; L = [b[3] for b in bars]; C = [b[4] for b in bars]
    n = len(C)
    tr = [H[0] - L[0]] + [max(H[k] - L[k], abs(H[k] - C[k - 1]), abs(L[k] - C[k - 1])) for k in range(1, n)]
    pdm = [0.0] * n; mdm = [0.0] * n
    for k in range(1, n):
        up = H[k] - H[k - 1]; dn = L[k - 1] - L[k]
        pdm[k] = up if (up > dn and up > 0) else 0.0
        mdm[k] = dn if (dn > up and dn > 0) else 0.0
    trr = _nx_rma(tr, 14)
    pr = _nx_rma(pdm[1:], 14)
    mr = _nx_rma(mdm[1:], 14)
    dip = [None] + [100 * pr[k - 1] / trr[k] if trr[k] else 0.0 for k in range(1, n)]
    dim = [None] + [100 * mr[k - 1] / trr[k] if trr[k] else 0.0 for k in range(1, n)]
    dx = [abs(dip[k] - dim[k]) / ((dip[k] + dim[k]) or 1) for k in range(1, n)]
    adx = [None] + [100 * x for x in _nx_rma(dx, 14)]
    f1 = _nx_ema(C, 26); f2 = _nx_ema(C, 50)
    tr_r = _nx_rma(tr, 200)
    cond = 0
    for k in range(201, n):
        if adx[k] is None or adx[k - 1] is None:
            continue
        sma = sum(C[k - 200:k]) / 200.0                      # SMA200 of the previous bar (mt = sma shifted 1)
        ratr = tr_r[k] * 0.618
        top, bot = sma + ratr, sma - ratr
        rch = ((O[k] <= top) or (C[k] <= top)) and ((O[k] >= bot) or (C[k] >= bot))
        madir = 1 if f1[k] > f2[k] else -1
        mtdir = 1 if C[k] >= sma else -1
        td = 0 if rch else (1 if (mtdir == 1 and madir == 1) else (-1 if (mtdir == -1 and madir == -1) else 0))
        ok = adx[k] >= 20.0 and adx[k] > adx[k - 1]
        p = cond
        xl = (td != 1 or madir == -1) and p == 1
        xs = (td != -1 or madir == 1) and p == -1
        if p != 1 and ok and td == 1:
            cond = 1
        elif p != -1 and ok and td == -1:
            cond = -1
        elif p != 0 and (xl or xs):
            cond = 0
    return cond


def nx_n6_universe(hour_ts):
    e = NX["n6"]
    day = hour_ts // 86400000
    if e["uni_day"] == day and e["uni"]:
        return e["uni"]
    v_ = []
    for sym, d in NXC.items():
        if len(d["qv"]) >= 720:
            v_.append((sum(d["qv"][-720:]), sym))
    e["uni"] = [s for _, s in sorted(v_, reverse=True)[:120]]
    e["uni_day"] = day
    return e["uni"]


def nx_n6_scan(hour_ts):
    e = NX["n6"]
    br = NXB["hist"].get(hour_ts)
    sigs = 0
    if br is None or br <= 0.70:
        e["last_note"] = (f"{datetime.fromtimestamp(hour_ts / 1000 + 3600, timezone.utc).strftime('%m-%d %H:%M')} UTC: "
                          f"switch OFF (breadth {'n/a' if br is None else f'{br * 100:.0f}%'} <= 70%)")
        why_funnel("N6", hour_ts, [("universe", len(e.get("uni") or []))], f"NO SCAN - breadth {'n/a' if br is None else f'{br * 100:.0f}%'} <= 70% (switch off)")
        return
    cap_on, cap_note = nx_capitulation(hour_ts)
    if cap_on:
        e["last_note"] = f"{datetime.fromtimestamp(hour_ts / 1000 + 3600, timezone.utc).strftime('%m-%d %H:%M')} UTC: {cap_note}"
        why_funnel("N6", hour_ts, [("universe", len(e.get("uni") or []))], "NO SCAN - " + cap_note)
        return
    k = dict.fromkeys(("universe", "bar ok", "EMA40 touch + red close", ">=0.372 ATR below EMA40", "coin free",
                       "RK 2h = Sell", "stop above price", "opened"), 0)
    rk_none = 0
    for sym in nx_n6_universe(hour_ts):
        k["universe"] += 1
        d = NXC.get(sym)
        try:
            if not d or d["t"][-1] != hour_ts or len(d["c"]) < 300:
                continue
            k["bar ok"] += 1
            O, H, L, C = d["o"], d["h"], d["l"], d["c"]
            i = len(C) - 1
            e40 = _nx_ema(C, 40)
            if not (C[i - 1] < e40[i - 1] and H[i] >= e40[i] and C[i] < e40[i] and C[i] < O[i]):
                continue
            k["EMA40 touch + red close"] += 1
            atr = _nx_rma(_nx_tr(H, L, C), 14)[i]
            if atr <= 0 or (e40[i] - C[i]) / atr < 0.372:
                continue
            k[">=0.372 ATR below EMA40"] += 1
            if sym in e["open"] or nx_busy(sym, e["open"]):
                why("N6", sym, "candidate skipped: coin already held (N6 or another engine)")
                continue
            k["coin free"] += 1
            st = _nx_rk_state(sym)
            time.sleep(N_REQ_PAUSE)
            if st is None:
                rk_none += 1
                why("N6", sym, "candidate skipped: 2h bars unavailable (RK state unknown)")
                continue
            if st != -1:
                continue
            k["RK 2h = Sell"] += 1
            sl = H[i] + 3.0 * atr
            px = get_current_price(sym) or C[i]
            dist = sl - px
            if dist <= 0:
                why("N6", sym, "signal skipped: price already above the stop")
                continue
            k["stop above price"] += 1
            sigs += 1
            due = (hour_ts + NX_H1) / 1000.0 + 10 * 86400
            if _nx_market_open(e, sym, "SHORT", sl, px - 0.75 * dist, e["risk"],
                               {"exit_due": due, "tp2": px - 4.0 * dist, "part": False, "bar_ts": hour_ts}, tp_qty_frac=0.5) == "opened":
                k["opened"] += 1
        except Exception as ex:
            print(f"[N6 SCAN {sym}] {ex}")
            why("N6", sym, f"scan error: {ex}")
    why_funnel("N6", hour_ts, list(k.items()), f"breadth {br * 100:.0f}%, RK unknown {rk_none}")
    e["last_note"] = (f"{datetime.fromtimestamp(hour_ts / 1000 + 3600, timezone.utc).strftime('%m-%d %H:%M')} UTC: "
                      f"breadth {br * 100:.0f}%, {sigs} entry(ies)")


# ---------------------------------------------------------------- N5 4h AMD (limit at box POC)
def _nx_poc(sym, a, b, lo, hi, bins=40):
    bars = _nx_bars(sym, "15m", 700, 900000, end_time=b)
    tpv = [((x[2] + x[3] + x[4]) / 3.0, x[5]) for x in bars if a <= x[0] < b]
    if not tpv or hi <= lo:
        return (lo + hi) / 2
    vol = [0.0] * bins
    for tp_, vv in tpv:
        k = int((tp_ - lo) / (hi - lo) * bins)
        vol[min(max(k, 0), bins - 1)] += vv
    return lo + (vol.index(max(vol)) + 0.5) * (hi - lo) / bins


def _nx_n5_signal(bars, br_sig):
    """bars = closed 4h bars (t,o,h,l,c,v). Runs the backtest loop over the recent bars and returns
    the setup whose expansion is the LAST bar, or None."""
    n = len(bars)
    if n < 130:
        return None
    T = [b[0] for b in bars]; H = [b[2] for b in bars]; L = [b[3] for b in bars]; C = [b[4] for b in bars]
    atr = _atr_wilder_first(H, L, C)
    i = max(41, n - 200)
    while i < n - 1:
        top = max(H[i - 40:i]); bot = min(L[i - 40:i])
        if not (bot <= C[i - 1] <= top):
            i += 1
            continue
        if C[i] < bot:
            side = 1
        elif C[i] > top:
            side = -1
        else:
            i += 1
            continue
        e_ = None
        for j in range(i + 1, min(i + 41, n)):
            if (side == 1 and C[j] > top) or (side == -1 and C[j] < bot):
                e_ = j
                break
        if e_ is None:
            i += 1
            continue
        if e_ == n - 1:
            ext = min(L[i:e_ + 1]) if side == 1 else max(H[i:e_ + 1])
            sl = ext - side * 1.0 * atr[e_]
            return {"side": side, "i_t": T[i], "box_a": T[i - 40], "top": top, "bot": bot, "sl": sl, "sig_t": T[e_] + NX_H4,
                    "c": C[e_], "box": (top - bot) / C[e_]}
        i = e_ + 1
    return None


def nx_n5_state(hs):
    """Market state for N5 v4 at the close of the 1h bar hs, exactly as vm/n5_exact.py: over liquid alts (7-day average
    quote volume >= $1M/day, 200+ bars) br = share under the 1h EMA800 (coins with 800+ bars), ab = share over the 1h EMA50.
    Returns (br, ab, liquid set); br/ab are None with fewer than 20 coins."""
    liq = set()
    below = above = 0
    for sym, d in list(NXC.items()):
        try:
            if not d["t"] or d["t"][-1] != hs or d["n"] < 200 or d["t"][0] > hs - 168 * NX_H1:
                continue
            q = 0.0
            k = len(d["t"]) - 2                            # the 168 hours before this bar
            while k >= 0 and d["t"][k] >= hs - 168 * NX_H1:
                q += d["qv"][k]
                k -= 1
            if q / 7.0 < 1e6:
                continue
            liq.add(sym)
            c = d["c"][-1]
            if d["n"] >= 800 and c < d["ema"]:
                below += 1
            cs = d["c"][-600:]
            e50 = cs[0]
            for x in cs[1:]:
                e50 += (x - e50) * 2.0 / 51
            if c > e50:
                above += 1
        except Exception:
            pass
    n = len(liq)
    return (below / n, above / n, liq) if n >= 20 else (None, None, liq)


def nx_n5_gate(side, br, ab):
    """N5 v4 market gate (side +1 long / -1 short)."""
    if br is None or ab is None or not (ab < N5_AB_LO or ab > 1 - N5_AB_LO):
        return False
    return br < 0.45 if side == 1 else 0.55 < br < 0.92


def nx_n5_scan(bar4_ts):
    """N5 v4 as approved: MARKET entry right after the 4h bar that completes the expansion. bar4_ts = its open time."""
    e = NX["n5"]
    hs = bar4_ts + NX_H4 - NX_H1
    when = datetime.fromtimestamp(bar4_ts / 1000 + 14400, timezone.utc).strftime('%m-%d %H:%M')
    br, ab, liq = nx_n5_state(hs)
    st_ = (f"under EMA800 {'n/a' if br is None else f'{br * 100:.0f}%'}, over EMA50 {'n/a' if ab is None else f'{ab * 100:.0f}%'} "
           f"of {len(liq)} liquid alts")
    if not (nx_n5_gate(1, br, ab) or nx_n5_gate(-1, br, ab)):
        e["last_note"] = f"{when} UTC: {st_} - gate closed"
        why_funnel("N5", bar4_ts, [("coins", len(NXC))], f"NO SCAN - gate closed ({st_}; needs over-EMA50 < 20% or > 80%)")
        return
    k = dict.fromkeys(("liquid coins", "4h bars ok", "AMD setup on this bar", "side fits market", "box<=30% & size ok", "opened"), 0)
    for sym in sorted(liq):
        k["liquid coins"] += 1
        try:
            while api_backoff_active():
                time.sleep(20)
            bars = _nx_bars(sym, "4h", 220, NX_H4)
            time.sleep(N_REQ_PAUSE)
            if not bars or bars[-1][0] != bar4_ts:
                continue
            k["4h bars ok"] += 1
            s = _nx_n5_signal(bars, br)
            if not s:
                continue
            k["AMD setup on this bar"] += 1
            d = s["side"]
            if not nx_n5_gate(d, br, ab):
                why("N5", sym, f"setup skipped: {'long' if d == 1 else 'short'} not allowed now ({st_})")
                continue
            k["side fits market"] += 1
            R = (s["c"] - s["sl"]) * d
            if s["box"] > N5_BOX_MAX or R <= 0 or s["c"] / R > N5_NOTIONAL_X:
                why("N5", sym, f"setup skipped: box {s['box'] * 100:.0f}%, stop {R / s['c'] * 100:.1f}% (needs box <= 30%, stop >= 1.7%)")
                continue
            k["box<=30% & size ok"] += 1
            px = get_current_price(sym)
            if not px or abs(px / s["c"] - 1) > 0.25 * R / s["c"]:   # price already ran > 0.25R from the signal close
                why("N5", sym, "setup skipped: price moved more than 0.25R from the signal close")
                continue
            tp = s["c"] + d * N5_TP_R * R
            res = _nx_market_open(e, sym, "LONG" if d == 1 else "SHORT", s["sl"], tp, e["risk"],
                                  {"exit_due": s["sig_t"] / 1000.0 + 10 * 86400, "bar_ts": bar4_ts})
            if res == "opened":
                k["opened"] += 1
            else:
                why("N5", sym, f"signal not opened: {res}")
        except Exception as ex:
            print(f"[N5 SCAN {sym}] {ex}")
    nx_save()
    why_funnel("N5", bar4_ts, list(k.items()), st_)
    e["last_note"] = f"{when} UTC: {st_}, {k['opened']} opened"


def nx_n5_pending():
    """Keeps each N5 limit on the exchange only while the switch is ON (yesterday's Fear & Greed > 22, 2026-12-13);
    detects fills and then places the stop and the 1.5R TP."""
    e = NX["n5"]
    if not e["pending"]:
        return
    br = NXB["value"]
    switch = n5_switch_on(br)
    now = time.time()
    for sym, p in list(e["pending"].items()):
        try:
            if p.get("oid"):
                info = get_order_info(p["oid"], sym)
                if info and info["status"] == "FILLED":
                    with NX_LOCK:
                        e["pending"].pop(sym, None)
                    d = 1 if p["side"] == "LONG" else -1
                    cs = "SELL" if d == 1 else "BUY"
                    fill = info["avg"] or p["entry"]
                    sl_id = place_sl_guarded(sym, cs, p["side"], px_round(sym, p["sl"]), p["qty"])
                    if sl_id is None:
                        place_market_order(sym, cs, p["qty"], p["side"])
                        send_tg(f"⚠️ N5 {sym}: stop could not be placed - closed at market (no naked risk).")
                        nx_save()
                        continue
                    tp_id = place_tp_order(sym, cs, p["side"], px_round(sym, p["tp"]), p["qty"])
                    t = {"symbol": sym, "side": p["side"], "qty": p["qty"], "entry": fill, "sl": p["sl"], "tp": p["tp"],
                         "sl_id": sl_id, "tp_id": tp_id if tp_id and tp_id != "N/A" else None, "tp_tries": 0,
                         "lev": p["lev"], "open_ts": now, "gone": 0, "exit_due": now + 10 * 86400, "R": abs(fill - p["sl"])}
                    with NX_LOCK:
                        e["open"][sym] = t
                    nx_save()
                    send_tg(f"✅ N5 {sym} {p['side']} FILLED at POC {px_round(sym, fill)} | SL {px_round(sym, p['sl'])} | "
                            f"TP {px_round(sym, p['tp'])} | max 10 days")
                    continue
                if info and info["status"] in ("CANCELLED", "CANCELED", "EXPIRED", "REJECTED"):
                    p["oid"] = None
            if True:      # 2026-12-24: N5 v4 enters at market, old POC limits are pulled and dropped
                if p.get("oid"):
                    cancel_order(sym, p["oid"])
                with NX_LOCK:
                    e["pending"].pop(sym, None)
                nx_save()
                continue
            if p.get("oid") and (not switch or not e["on"]):
                cancel_order(sym, p["oid"])
                p["oid"] = None
                nx_save()
                continue
            if not p.get("oid") and switch and e["on"]:
                if nx_busy(sym, e["open"], mine=(sym,)):
                    continue
                if p.get("retry_at", 0) > now:
                    continue
                # 2026-12-09: re-size at placement time with today's 3%-of-equity risk (setups made
                # earlier kept the old size) and check the ceiling WITH this order's own margin.
                try:
                    _R = abs(p["entry"] - p["sl"])
                    _q = nx_min_qty(sym, round(N5_RISK_USD / _R, symbol_precision.get(sym, 4)), _R) if _R > 0 else 0
                    if _q <= 0:
                        with NX_LOCK:
                            e["pending"].pop(sym, None)
                        why("N5", sym, "setup dropped: below BingX minimum order even at 6% risk")
                        nx_save()
                        continue
                    if _q > 0:
                        p["qty"] = _q
                        p["lev"] = _nx_lev(e, sym, _R / p["entry"])
                except Exception:
                    pass
                need = p["qty"] * p["entry"] / max(1, p["lev"])
                if nx_margin_used() + need > nx_cap():
                    continue
                avail = get_available_margin()
                if avail is not None and avail < need * 1.15:
                    p["retry_at"] = now + 900
                    if not p.get("margin_note"):
                        p["margin_note"] = 1
                        why("N5", sym, f"limit not placed: needs ${need:.1f} margin, free ${avail:.1f} (re-check every 15 min)")
                    continue
                set_leverage_api(sym, p["lev"])
                oid, _r = place_limit_entry(sym, "BUY" if p["side"] == "LONG" else "SELL", p["side"], p["entry"], p["qty"])
                if oid and oid != "N/A":
                    p["oid"] = oid
                    nx_save()
                else:
                    p["retry_at"] = now + 900                   # 2026-12-07: was retried every ~23 s all day
                    why("N5", sym, f"limit rejected by BingX: {str(_r)[:120]} (retry in 15 min)")
        except Exception as ex:
            print(f"[N5 PENDING {sym}] {ex}")


# ---------------------------------------------------------------- manage (time exits, N6 partial, N7 trail)
def nx_manage():
    if not any(e["open"] for e in NX.values()):
        return
    pos = _positions_map()
    if pos is None:
        return
    now = time.time()
    for k, e in NX.items():
        for sym, t in list(e["open"].items()):
            try:
                side = t["side"]
                d = 1 if side == "LONG" else -1
                cs = "SELL" if d == 1 else "BUY"
                amt = pos.get((sym, side), 0)
                if now >= t.get("exit_due", now + 1):
                    nx_finalize(e, sym, t, "time", pos)
                    continue
                if amt <= 0:
                    t["gone"] = t.get("gone", 0) + 1
                    if t["gone"] >= 2:
                        nx_finalize(e, sym, t, "gone", pos)
                    continue
                t["gone"] = 0
                if k == "n6" and not t.get("part") and amt < t["qty"] * 0.75:
                    # first half booked at +0.75R -> stop to entry, rest TP 4R
                    if t.get("sl_id"):
                        try:
                            cancel_order(sym, t["sl_id"])
                        except Exception:
                            pass
                    sid = place_sl_guarded(sym, cs, side, px_round(sym, t["entry"]), amt)
                    if sid is None:
                        nx_finalize(e, sym, t, "time", pos)
                        continue
                    t2 = place_tp_order(sym, cs, side, px_round(sym, t["tp2"]), amt)
                    t.update({"part": True, "sl_id": sid, "sl": t["entry"], "tp_id": None,
                              "tp2_id": t2 if t2 and t2 != "N/A" else None})
                    nx_save()
                    send_tg(f"🎯 N6 {sym}: 50% booked at +0.75R, stop moved to entry, rest TP 4R")
                    continue
                if k == "n7":
                    px = get_current_price(sym)
                    if px:
                        if px > t.get("peak", t["entry"]):
                            t["peak"] = px
                        if not t.get("armed") and t["peak"] >= t["entry"] * 1.05:
                            t["armed"] = True
                        if t.get("armed"):
                            tsl = t["peak"] * (1 - 0.015)
                            if tsl > t["sl"] * 1.0005:
                                if px <= tsl:
                                    nx_finalize(e, sym, t, "trail", pos)
                                    continue
                                if t.get("sl_id"):
                                    try:
                                        cancel_order(sym, t["sl_id"])
                                    except Exception:
                                        pass
                                sid = place_sl_guarded(sym, cs, side, px_round(sym, tsl), amt)
                                if sid is None:
                                    nx_finalize(e, sym, t, "trail", pos)
                                    continue
                                t.update({"sl_id": sid, "sl": tsl})
                                nx_save()
                if t.get("tp") and not t.get("tp_id") and not t.get("part") and t.get("tp_tries", 0) < 5:
                    t["tp_tries"] = t.get("tp_tries", 0) + 1
                    q = t["qty"] if k != "n6" else round(t["qty"] * 0.5, symbol_precision.get(sym, 4))
                    tid = place_tp_order(sym, cs, side, px_round(sym, t["tp"]), q)
                    if tid and tid != "N/A":
                        t["tp_id"] = tid
                        nx_save()
            except Exception as ex:
                print(f"[{e['name']} MANAGE {sym}] {ex}")


# ---------------------------------------------------------------- BTC guardian (2026-12-14)
# Faisal: the bot must look after open trades itself. Backtest (vm/guard_all.py, each engine's real trade list,
# Binance 2021-2026 + BingX Dec25-Dec26, in R): closing N1/N6 SHORTS at the close of any 1h BTC candle that rose
# >= +2% beat the plain exits in bull AND bear years:
#   N1 sumR base -131/+36/-110/+64/+213/+344, BingX +41  ->  guard -72/+78/-74/+63/+213/+347, BingX +53
#   N6 sumR base  -22/+175/-59/+127/+72/+123, BingX +288 ->  guard +133/+260/-26/+263/+50/+245, BingX +353
# N3 / N7 showed no gain (kept unchanged). Live N1/N6 shorts are closed at market; paper the same at the last price.
NX_BTC_GUARD = 0.02
NX_BTC_GUARD_ENG = ("n1", "n6", "ns5")      # 2026-12-29: NS5 (ex-NT) was tested with this guard


def nx_btc_guard(hour_ts):
    try:
        cs_ = get_candles("BTC-USDT", limit=3, interval="1h")
        bar = next((c for c in cs_ if int(c["time"]) == int(hour_ts)), None)
        if bar is None:
            return
        r = float(bar["close"]) / float(bar["open"]) - 1
        if r < NX_BTC_GUARD:
            return
        print(f"[BTC GUARD] BTC 1h candle {r*100:+.2f}% >= +{NX_BTC_GUARD*100:.0f}% -> closing N1/N6/NS5 shorts (live + paper)")
        pos = None
        for k in NX_BTC_GUARD_ENG:
            e = NX.get(k)
            if not e:
                continue
            for sym, t in list(e["open"].items()):
                if t.get("side") == "SHORT":
                    if pos is None:
                        pos = _positions_map() or {}
                    nx_finalize(e, sym, t, f"BTC guard (BTC 1h {r*100:+.1f}%)", pos)
        for sym, t in list(NP["open"].items()):
            if t.get("eng") in ("N1", "N6", "NT") and t.get("side") == "SHORT":
                px = get_current_price(sym)
                if px:
                    _np_close(sym, t, px, "btc-guard")
        np_save()
    except Exception as ex:
        print(f"[BTC GUARD] {ex}")


# ---------------------------------------------------------------- loop
NX_RISK_PCT = 0.10          # 2026-12-14 Faisal ("mirgin thik kor"): max loss per trade 3% -> 10% of live equity (was ~$0.60, $1-margin trades)
# 2026-12-09: no NEW live entries around high-impact US macro events (FOMC decision + press conference).
# Existing positions keep their exchange stops; N5 resting limits are pulled during the window.
# The $200 paper account keeps trading through the window, so it shows what the pause cost or saved.
# ---------------------------------------------------------------- N5 switch: Fear & Greed (2026-12-13)
# Binance 2021-2026 yearly test of the N5 trade list: the old switch (breadth > 50%) LOST in 2022 (-43R) and 2024 (-32R).
# Switch ON only while yesterday's Fear & Greed > 22 is positive in all 6 years (+3/+23/+18/+40/+124/+97 R), 19/24
# quarters positive, plateau 20-30; on BingX Dec25-Dec26 +33.8R vs +21.7R for the breadth switch at a similar count.
N5_FNG_MIN = 22
# 2026-12-14: breadth threshold 0.75 -> 0.70. Binance 2021-2026 with F&G>22: more trades AND more $ in every year
# (tr/wk 4.6/3.2/7.8/14.0/16.9/12.1 vs 3.4/2.9/6.1/11.8/15.7/8.5; $/wk +1.4/+6.4/+2.1/+22.8/+28.3/+20.2 vs +0.5/+5.0/+1.0/+9.5/+24.0/+18.2)
N5_BT = 0.70
# 2026-12-24 N5 v4 LIVE (Faisal: "n5 live kor. 10 dollar risk ei", chose "৪০টাই দাও" after the ~$400 open-risk warning):
# box height <= 30%, up to 40 open + limits, fixed $10 risk per trade (no equity-% cap for N5). Rest unchanged:
# breadth 0.70, capitulation pause for shorts (>= 90% of alts under EMA800 or median alt <= -40% from 30d high),
# Fear & Greed > 22 switch, limit at box POC, stop 1 ATR(4h) beyond the manipulation, TP 1.5R, max 10 days.
# Backtest (BingX live v3 1h, Dec25-Dec26): 11.5 trades/wk, 67% win, +$27/wk at $10 risk, peak notional ~$3,185.
# 2026-12-24 (second fix): the commit above did NOT run the rules that gave the 67% / +$27 test. It kept the POC limit,
# TP 1.5R, the 70/30 breadth gate and the Fear & Greed > 22 switch (F&G was 5-14 since 12-09, so N5 sent no order at all).
# Now the approved v4: MARKET entry after the expansion close, TP 2R, gate = over-EMA50 share < 20% or > 80% AND long only
# with < 45% / short only with 55-92% of liquid alts under EMA800, coin 7-day volume >= $1M/day, box / close <= 30%,
# stop >= 1.67% away, 10 days, no F&G. vm/n5_exact.py, $10 risk, cap 40, win / $ per week: BingX live 1y 63% +15.7,
# Binance 2022 67% +11.6, 2020-21 53% +3.2, 2023-24 59% +24.8, 2025-26 58% +17.5; side flipped loses in all five.
N5_BOX_MAX = 0.30
N5_AB_LO = 0.20
N5_TP_R = 2.0
N5_NOTIONAL_X = 60.0
# Size: $3 (1.5% of equity). vm/n5_acct.py on a real $200 account with BingX margin: at $10 only 10-11 trades fit and the
# account fell to $80 (2025-26); at $3 up to 36-40 fit, $/wk +4.5 / +3.4 / +1.0 / +5.7 / +3.3, lowest $128.
N5_RISK_USD = 2.0          # 2026-12-29 Faisal: $3 -> $2 (same total profit, smaller falls: results/bot_margin)
NX["n5"]["risk_pct"] = 0.015
NX["n5"]["reserve"] = 17.0
try:
    NX["n5"]["max_concurrent"] = 40
    NX["n5"]["risk"] = N5_RISK_USD
except Exception as _e:
    print(f"[NX] N5 v4 setup: {_e}")
_FNG = {"v": None, "day": None, "ts": 0}


def fng_yesterday():
    """Fear & Greed value of the last COMPLETED UTC day (alternative.me), cached 1h. None if unavailable."""
    now = time.time()
    if now - _FNG["ts"] < 3600 and _FNG["v"] is not None:
        return _FNG["v"]
    try:
        r = requests.get("https://api.alternative.me/fng/?limit=3", timeout=10).json()
        today0 = int(now // 86400) * 86400
        for row in r.get("data", []):
            if int(row["timestamp"]) < today0:
                _FNG.update(v=int(row["value"]), day=int(row["timestamp"]), ts=now)
                return _FNG["v"]
    except Exception as ex:
        print(f"[FNG] fetch failed: {ex}")
    _FNG["ts"] = now - 3000            # retry in ~10 min, keep the last value if any
    return _FNG["v"]


def n5_switch_on(br):
    """N5 limits rest / fill only while this is True. Falls back to the old breadth > 50% switch if F&G is unavailable."""
    f = fng_yesterday()
    if f is None:
        return br is not None and br > 0.50
    return f > N5_FNG_MIN


NX_EVENT_PAUSES = [
    (datetime(2026, 12, 9, 18, 30, tzinfo=timezone.utc).timestamp(),
     datetime(2026, 12, 9, 21, 0, tzinfo=timezone.utc).timestamp(), "FOMC 9 Dec (08:00 NZ decision, 08:30 press conf.)"),
]


# 2026-12-09: N6 LIVE entries paused (paper keeps trading every N6 signal at full spec).
# Evidence: n6_limit2 omee (Binance 2y + BingX live 1h, strict fill, cap 3): N6 signals do NOT beat a matched
# random short on another coin at the same time (control equal or better in every period), at market or limit
# entry. Live: 4 N6 closes, all losses. Paper 12-09: 7 N6 stops (~-$3 each) in one alt bounce.
# Open N6 positions keep their exchange stops/TPs. Re-enable only after a fix passes omee.
NX_LIVE_PAUSED = {"N6": "no edge over matched control in the 12-09 omee",
                  "N1": "2026-12-14: live 9 trades net -$1.11 (wins avg +$0.24 vs losses avg -$0.58, TP 0.4R), paper -$6.38; loses in bull years; paper only until paper turns positive"}


def nx_event_pause(now=None):
    now = now or time.time()
    for a, b, name in NX_EVENT_PAUSES:
        if a <= now < b:
            return name
    return None
NX_MIN_BUMP_PCT = 0.12      # 2026-12-09: if 3% risk is below BingX's minimum order, the minimum is used
                            # as long as its risk stays <= 6% of equity; otherwise the signal is skipped


def nx_min_qty(sym, qty, R):
    """Returns qty raised to BingX's minimum order size when that keeps the risk <= 6% of equity,
    else 0 (skip). R = price distance entry->stop."""
    _load_price_prec()
    mq = float(symbol_min_qty.get(sym, 0) or 0)
    if mq <= 0 or qty >= mq:
        return qty
    try:
        cap = nx_cap()
    except Exception:
        cap = None
    if cap and mq * R <= NX_MIN_BUMP_PCT * cap:
        return mq
    return 0
_NX_BASE = {"n2z_risk": None, "n3_notional": None}


N3_NOTIONAL_USD = 20.0      # 2026-12-14 Faisal: "confident strategy te mirgin barau, 20 dollar dau" -> N3 (most confident) trades $20 notional
                            # (stop +20% -> max loss ~$4 per trade + fees)
NX_RISK_PCT_GOOD = 0.15     # 2026-12-14 Faisal: "j strategy valo result dicche okhane mirgin barai dau" -> N3 and N5
                            # (positive in the most bull+bear years, N3 best live/paper) risk 15% of equity, others 10%


# 2026-12-25 (Faisal: "ami r o taka pathacchi, 200 hishab korei trade rakh"): N5, N6B and NS4 are sized as on a $200 account
# ($3 a trade) even while the balance is lower. Margin checks still use the real balance.
NX_SIZE_EQUITY = 200.0


def nx_risk(base, pct=None):
    """2026-12-08: the account holds ~$16-33, but sizes were set for $200 ($10 risk = 30-60% of the
    account per stop). Every trade now risks at most 3% of live equity (base size stays the ceiling)."""
    try:
        cap = nx_cap()
    except Exception:
        cap = None
    if not cap:
        return base
    if pct:                                 # N5, N6B, NS4
        cap = max(cap, NX_SIZE_EQUITY)
    return min(base, (pct or NX_RISK_PCT) * cap)


def nx_scale_legacy():
    """Same 3% cap for N2 (risk-based) and N3 (fixed notional, stop +30% -> loss = 0.30 x notional)."""
    try:
        if _NX_BASE["n2z_risk"] is None:
            _NX_BASE["n2z_risk"] = float(N2Z["risk"])
            _NX_BASE["n3_notional"] = float(N3["notional"])
        cap = nx_cap()
        if cap:
            N2Z["risk"] = min(_NX_BASE["n2z_risk"], NX_RISK_PCT * cap)
            N3["notional"] = min(_NX_BASE["n3_notional"], max(N3_NOTIONAL_USD, NX_RISK_PCT_GOOD * cap / N3["stop_pct"]))
    except Exception as ex:
        print(f"[NX SCALE] {ex}")


NX_AUTO_SEEN = {}


def nx_auto_switch_shadow(hour_ts):
    """SHADOW MODE (no effect on trading): logs what the live/paper auto-switch rule would do.
    live -> paper: last 8 live closes net < 0 AND last 8 paper closes net < 0.
    paper -> live: last 15 paper closes net > 0, win >= 55%, profit factor > 1.2 (N6 stays manual)."""
    for X in ("N1", "N2", "N3", "N5", "N6", "N7"):
        tags = (X.lower(), X.lower() + "z")
        live = [c["pnl"] for c in N_CLOSED if c.get("tag") in tags][-8:]
        pap = [c["pnl"] for c in list(NP["closed"]) if c.get("eng") == X]
        paused = X in NX_LIVE_PAUSED
        verdict = "keep"
        if not paused:
            if len(live) >= 8 and sum(live) < 0 and len(pap) >= 8 and sum(pap[-8:]) < 0:
                verdict = "would PAUSE"
        elif X != "N6" and len(pap) >= 15:
            p15 = pap[-15:]
            gw = sum(x for x in p15 if x > 0)
            gl = -sum(x for x in p15 if x < 0)
            if sum(p15) > 0 and sum(1 for x in p15 if x > 0) / 15.0 >= 0.55 and (gl == 0 or gw / gl > 1.2):
                verdict = "would RESUME"
        if NX_AUTO_SEEN.get(X) != verdict:
            NX_AUTO_SEEN[X] = verdict
            if verdict != "keep":
                print(f"[AUTO SWITCH shadow] {X} {verdict} | live8 {sum(live):+.2f} ({len(live)}) paper n={len(pap)} last8 {sum(pap[-8:]):+.2f}")


def nx_loop():
    time.sleep(120)
    last_man = 0.0
    while True:
        try:
            now_ms = int(time.time() * 1000)
            hour_ts = now_ms // NX_H1 * NX_H1 - NX_H1          # open time of the 1h bar that just closed
            nx_scale_legacy()
            if NX_STATE["done_hour"] != hour_ts and now_ms - (hour_ts + NX_H1) >= 25000:
                if now_ms - (hour_ts + NX_H1) > 1800000:
                    NX_STATE["done_hour"] = hour_ts            # restart late in the hour: wait for the next close
                elif nx_refresh_cache(hour_ts):
                    nx_breadth(hour_ts)
                    NX_STATE["done_hour"] = hour_ts
                    nx_btc_guard(hour_ts)
                    try:                                       # 2027-01-02: new N2 + NS3, first orders of the hour
                        n23_scan(hour_ts)
                    except Exception as ex:
                        print(f"[N2/NS3 SCAN] {ex}")
                    try:
                        nx_auto_switch_shadow(hour_ts)
                    except Exception as _e:
                        print(f"[AUTO SWITCH shadow] error {_e}")
                    for fn in (nx_n1_scan, nx_n7_scan, nx_n6_scan, nx_ntest_scan):
                        try:
                            fn(hour_ts)
                        except Exception as ex:
                            print(f"[NX SCAN {fn.__name__}] {ex}")
                    nx_save()                                  # 2027-01-02: the old 4h N2 scan (nx_n5_scan) is replaced by n23_scan
                    why_save()
            if time.time() - last_man >= 20:
                nx_n5_pending()
                nx_manage()
                try:
                    nx_orphan_sweep()
                except Exception as ex:
                    print(f"[NX ORPHAN SWEEP] {ex}")
                last_man = time.time()
        except Exception as ex:
            print(f"[NX LOOP] {ex}")
        time.sleep(10)


def nx_startup_verify():
    pos = _positions_map() or {}
    for e in NX.values():
        for sym, t in list(e["open"].items()):
            try:
                if pos.get((sym, t["side"]), 0) <= 0:
                    continue
                sl_id, _sp, _tid, _tp = get_open_orders_for(sym)
                if sl_id is None:
                    cs = "SELL" if t["side"] == "LONG" else "BUY"
                    sl_id = place_sl_guarded(sym, cs, t["side"], px_round(sym, t["sl"]), pos.get((sym, t["side"]), t["qty"]))
                    print(f"[{e['name']}] {sym} stop re-placed after restart -> {sl_id}")
                t["sl_id"] = sl_id
                # 2026-12-06: trades opened before the leverage fix may liquidate before their stop.
                # Add isolated margin so the effective leverage matches the safe rule.
                need = _nx_lev(e, sym, abs(t["sl"] - t["entry"]) / t["entry"])
                if need < t.get("lev", need):
                    notional = t["qty"] * t["entry"]
                    add = round(notional / need - notional / t["lev"], 2)
                    if add > 0:
                        r = requests.post(BASE_URL + "/openApi/swap/v2/trade/positionMargin",
                                          params=build_signed_params({"symbol": sym, "positionSide": t["side"],
                                                                      "amount": add, "type": 1}),
                                          headers={"X-BX-APIKEY": API_KEY}, timeout=10).json()
                        print(f"[{e['name']}] {sym} add margin ${add} (lev {t['lev']} -> {need}): {r}")
                        if r.get("code") == 0:
                            t["lev"] = need
                            send_tg(f"🛡 {e['name']} {sym}: +${add} margin added so liquidation sits beyond the stop (now ~{need}x)")
            except Exception as ex:
                print(f"[{e['name']} VERIFY {sym}] {ex}")
    nx_save()


def nx_status_lines():
    out = [f"Breadth: {NXB['note']} | account: margin in use ${nx_margin_used():.0f} / ${nx_cap():.0f}",
           nx_capitulation()[1]]
    desc = {"n1": "funding squeeze SHORT 1h v3 (paper), stop 5 ATR, TP 2R, 168h, weak-alt gate",
            "n5": "new N2 2027-01-02: 4h trap and break read every hour, stop 0.4x the old one, TP 5R, 10 days, 8 a side",
            "n6": "EMA40 pullback SHORT + RK 2h Sell, stop 3 ATR, 50% at 0.75R, TP 4R, ON only breadth > 70%",
            "n7": "deep-dip LONG 1h, stop 8x ATR/2, trail +5%/1.5%, 4 days",
            "n6b": "new NS3 2027-01-02: 168h box breakdown SHORT, stop 0.6 box, TP 2 boxes, 14 days, only while BTC falls",
            "ns5": "fading pump SHORT v3, entry on a green hour, stop 1.5 ATR, TP 6 ATR, 96h, BTC guard, only while > 30% of alts are over EMA50",
            }
    for k, e in NX.items():
        on = "ON" if e["on"] else f"OFF - send /{k}_start"
        opens = ", ".join(f"{s} {t['side']}" for s, t in e["open"].items()) or "none"
        extra = ""
        if k == "n5":
            extra = "\n  pending: " + (", ".join(f"{s} {p['side']} @ {px_round(s, p['entry'])}{' (on book)' if p.get('oid') else ''}"
                                                for s, p in e["pending"].items()) or "none")
        out.append(f"{e['name']} ({desc.get(k, '')}): {on} | risk ${e['risk']:.0f} {e['lev']}x | open {len(e['open'])}/{e['max_concurrent']}\n"
                   f"  open: {opens}{extra}\n  last: {e.get('last_note') or 'not yet'}")
    return "\n".join(out)


_origx_n_report_lines = n_report_lines


def n_report_lines(since_ts):
    out = _origx_n_report_lines(since_ts)
    try:
        for e in NX.values():
            n, wr, p = _agg_closed(_n_rows(since_ts, e["tag"]))
            out.append(f"{e['name']}: {n} trades | win {wr:.0f}% | {'+' if p >= 0 else '-'}${abs(p):.2f} | open {len(e['open'])}")
    except Exception as ex:
        print(f"[NX REPORT] {ex}")
    return out


_origx_n_status_text = n_status_text


def n_status_text():
    base = _origx_n_status_text()
    try:
        return base + "\n" + nx_status_lines()
    except Exception as ex:
        return base + f"\nNX: status unavailable ({ex})"


_origx_n_cmd_start = _n_cmd_start


def _n_cmd_start(_on):
    _origx_n_cmd_start(_on)
    N_CTRL["n1"] = False                       # old N1 stays retired
    for e in NX.values():
        e["on"] = True
    nx_save()
    NS4_SW["on"] = True
    _on.append("N5, N6B, NS4, NS5 LIVE and the paper engines")


_origx_n_cmd_stop = _n_cmd_stop


def _n_cmd_stop():
    _origx_n_cmd_stop()
    NS4_SW["on"] = False
    for e in NX.values():
        e["on"] = False
    nx_save()


_origx_n_handle_cmd = _n_handle_cmd


def _n_handle_cmd(text):
    t = text.strip().lower()
    for k, e in NX.items():
        if t in (f"/{k}_start", f"/{k}_stop"):
            e["on"] = t.endswith("start")
            nx_save()
            send_tg(f"{e['name']} " + (f"ON (live orders, ${e['risk']:.0f} risk, {e['lev']}x, cap {e['max_concurrent']})"
                                      if e["on"] else "OFF (open trades keep their stops)"))
            return True
        if t in (f"/{k}", f"/{k}_status"):
            send_tg(nx_status_lines())
            return True
    if t in ("/breadth",):
        send_tg("Breadth: " + NXB["note"])
        return True
    return _origx_n_handle_cmd(text)


_why_prev_cmd = _n_handle_cmd


def _n_handle_cmd(text):
    t = text.strip().lower()
    if t.startswith("/why"):
        parts = t.split()
        eng = parts[1].upper() if len(parts) > 1 else None
        with _WHY_LOCK:
            fun = [f"{k}: {v}" for k, v in sorted(WHY_FUNNEL.items()) if not eng or k == eng]
            last = [x for x in WHY_LOG if not eng or x["eng"] == eng][-15:]
        lines = ["🔎 WHY - last bar per engine:"] + fun + ["", "Last skipped signals:"]
        lines += [f"{datetime.fromtimestamp(x['ts'], timezone.utc).strftime('%m-%d %H:%M')} {x['eng']} {x['sym']}: {x['why']}" for x in last]
        send_tg("\n".join(lines)[:3900])
        return True
    return _why_prev_cmd(text)


# ============================================================================
# 2026-12-07 deploy-overlap guard. On 12-05 22:37 the OLD instance kept running for ~40 s after the new one
# started and placed 4 N5 limit orders that no instance tracked (NEAR one probably filled with no stop).
# SIGTERM (Render's stop signal) now blocks every NEW entry order of this instance; closes and stops still go.
import signal as _signal
BOT_STOPPING = {"on": False}


def _on_sigterm(signum, frame):
    BOT_STOPPING["on"] = True
    print("[SHUTDOWN] SIGTERM received - this instance places no new entries")
    _threading.Timer(25.0, lambda: os._exit(0)).start()


def _is_entry(side, pos_side):
    side, pos_side = str(side).upper(), str(pos_side).upper()
    return (side == "BUY" and pos_side == "LONG") or (side == "SELL" and pos_side == "SHORT")


_pmo_guarded = place_market_order


def place_market_order(symbol, side, qty, pos_side):
    if BOT_STOPPING["on"] and _is_entry(side, pos_side):
        print(f"[SHUTDOWN] entry refused {symbol} {side} {pos_side}")
        return "N/A"
    return _pmo_guarded(symbol, side, qty, pos_side)


_ple_guarded = place_limit_entry


def place_limit_entry(symbol, side, pos_side, price, qty):
    if BOT_STOPPING["on"]:
        print(f"[SHUTDOWN] limit entry refused {symbol} {side} {pos_side}")
        return "N/A", {"code": -1, "msg": "instance stopping"}
    return _ple_guarded(symbol, side, pos_side, price, qty)


_NX_ORPH = {"t": 0.0, "warned": {}}


def nx_orphan_sweep():
    """Every 15 min: (1) duplicate N5 entry limits on BingX (same coin as a tracked N5 setup, other order id)
    are cancelled; (2) any open position that NO engine tracks and that has NO stop on the exchange gets an
    emergency stop 20% beyond its average price + a Telegram alert (never closed automatically)."""
    if time.time() - _NX_ORPH["t"] < 900:
        return
    _NX_ORPH["t"] = time.time()
    try:
        r = requests.get(BASE_URL + "/openApi/swap/v2/trade/openOrders", params=build_signed_params({}),
                         headers={"X-BX-APIKEY": API_KEY}, timeout=15).json()
        orders = r.get("data", {}).get("orders", []) or []
    except Exception as e:
        print(f"[ORPHAN SWEEP] {e}")
        return
    pend = NX["n5"]["pending"]
    for od in orders:
        try:
            sym = od.get("symbol")
            if str(od.get("type", "")).upper() != "LIMIT" or not _is_entry(od.get("side"), od.get("positionSide")):
                continue
            p = pend.get(sym)
            if p and str(p.get("oid")) != str(od.get("orderId")):
                cancel_order(sym, od.get("orderId"))
                send_tg(f"🧹 duplicate N5 entry order on {sym} @ {od.get('price')} cancelled (not the tracked one)")
        except Exception as e:
            print(f"[ORPHAN SWEEP ORDER] {e}")
    stops = {(od.get("symbol"), str(od.get("positionSide", "")).upper()) for od in orders
             if str(od.get("type", "")).upper() in ("STOP_MARKET", "STOP")}
    try:
        held = all_open_symbols()
        for p in get_open_positions():
            sym, ps = p["symbol"], str(p["pos_side"]).upper()
            if sym in held or (sym, ps) in stops or ns4_is_vm(p, held):
                continue
            avg = float(p.get("avg") or 0)
            if avg <= 0:
                continue
            sp = avg * (0.8 if ps == "LONG" else 1.2)
            sid = place_sl_guarded(sym, "SELL" if ps == "LONG" else "BUY", ps, px_round(sym, sp), p["amt"])
            key = f"{sym}:{ps}"
            if not _NX_ORPH["warned"].get(key):
                _NX_ORPH["warned"][key] = 1
                send_tg(f"⚠️ {sym} {ps} {p['amt']} @ {avg} is open on BingX but NO engine tracks it and it had no stop.\n"
                        f"Emergency stop placed at {px_round(sym, sp)} (20% away) -> {sid}. Close it by hand if it is not wanted.")
    except Exception as e:
        print(f"[ORPHAN SWEEP POS] {e}")



# ============================================================================
# 2026-12-09  NP = $200 PAPER ACCOUNT for the N-set (N1, N2, N3, N5, N6, N7)
# Every signal that reaches the order step is ALSO traded on paper at the engine's FULL spec risk
# (N1/N6/N7 $3, N5 $10) on a virtual $200 account - whether the live account opened it or not
# (live may refuse on margin / 3% cap / minimum order). Shows what the set earns with real margin.
# Exits mirror the live rules: stop, TP, N6 50% at 0.75R then stop to entry + TP 4R, N7 trail
# (+5% arm, 1.5% give-back), time exits. Costs: 0.07% round trip + 0.05% slip on stops.
# Log tag [NPAPER]; Telegram: /np  (also in /n status); closes go to the Niti Paper channel.
# ============================================================================
NP_START = 200.0
NP = {"open": {}, "pending": {}, "closed": [], "start_ts": time.time()}
NP_LOCK = _threading.RLock()
NP_COST, NP_SLIP = 0.0007, 0.0005
NP_CAPS = {"N6": 10}   # paper keeps the spec cap even when the live cap is lowered


# 2026-12-09: LIVE N6 cap 10 -> 3. Backtest n6_cap (BingX live 1h + Binance 2y, 0.20% slip): N6 trades come in
# correlated clusters (up to 82 open at once uncapped); at cap 10 max drawdown was $138-184 at $3 risk vs
# +$1.2-1.9/wk profit, at cap 3 $58-62. On a ~$20 live account one alt bounce hits every open short at once.
# Risk control only; the signal rules are unchanged and paper keeps trading N6 at cap 10.
NX["n6"]["max_concurrent"] = 3


def np_equity():
    return NP_START + sum(x["pnl"] for x in NP["closed"]) + (sum(c[2] for c in PAPER_FIX["carry"].values()) if PAPER_FIX else 0.0)


def np_save():
    try:
        with NP_LOCK:
            state_put("np_books", {"open": NP["open"], "pending": NP["pending"],
                                   "closed": NP["closed"][-2000:], "start_ts": NP["start_ts"]})
    except Exception as ex:
        print(f"[NPAPER SAVE] {ex}")


try:
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "paper_restore_20261224.json")) as _fh:
        PAPER_FIX = json.load(_fh)
except Exception as _e:
    PAPER_FIX = None
    print(f"[PAPER FIX] file not read: {_e}")


def np_restore_1224():
    """2026-12-24 08:09 UTC: the paper books were wiped by a Supabase timeout at start-up. Trades rebuilt from the bot's logs."""
    if not PAPER_FIX or "np_books" in _state_unread or any(x.get("src") == "render log" for x in NP["closed"]):
        return
    with NP_LOCK:
        NP["closed"][:0] = [dict(x) for x in PAPER_FIX["np_closed"]]
        NP["start_ts"] = PAPER_FIX["start_ts"]
        for o in PAPER_FIX["np_open"]:
            sym, eng = o["sym"], o["eng"]
            cur = NP["open"].get(sym)
            if cur and cur["eng"] != eng:
                continue
            if cur is None and any(x["sym"] == sym and x["eng"] == eng and x["close_ts"] > 1798099600 for x in NP["closed"]):
                continue
            R = abs(o["entry"] - o["sl"])
            n6 = eng == "N6"
            NP["open"][sym] = {"eng": eng, "sym": sym, "side": o["side"], "entry": o["entry"], "sl": o["sl"], "sl0": o["sl"], "tp": o["tp"],
                               "qty": o["risk"] / R, "qty0": o["risk"] / R, "lev": _nx_lev({"lev": 10}, sym, R / o["entry"]), "R": R, "risk": o["risk"],
                               "open_ts": o["t"], "exit_due": {"NT": o["t"] + 86400, "N6": o["t"] + 10 * 86400, "N7": 1798095600 + 97 * 3600}[eng],
                               "live": "restored", "tp2": o["entry"] - 4 * R if n6 else None, "part": False if n6 else None,
                               "peak": 0.01879 if sym == "JOE-USDT" else o["entry"], "armed": False, "realized": 0.0, "chk": 1798099600}
        t = NP["open"].get("AT-USDT")           # its first half was booked at 0.75R on 12-23 (4h low 0.04208 < TP 0.04215)
        if t and t.get("live") == "restored":
            q = t["qty0"] / 2
            t.update({"part": True, "qty": q, "sl": t["entry"], "realized": (t["entry"] - t["tp"]) * q - NP_COST * t["entry"] * q, "tp": t["tp2"]})
    print(f"[PAPER FIX] N-PAPER restored: open {len(NP['open'])}, closed {len(NP['closed'])} + {sum(c[0] for c in PAPER_FIX['carry'].values())} older, equity ${np_equity():.2f}")
    np_save()


def nv_restore_1224():
    if not PAPER_FIX or "nv_books" in _state_unread or any(x.get("src") == "render log" for x in NV["closed"]):
        return
    with NV_LOCK:
        NV["closed"][:0] = [dict(x) for x in PAPER_FIX["nv_closed"]]
        NV["start_ts"] = 1797811200            # 2026-12-21 00:00 UTC (NVPAPER went live 12-20; exact time lost)
        for q in PAPER_FIX["nv_pending"]:
            if q["sym"] not in NV["pending"] and q["sym"] not in NV["open"] and q["expire"] > time.time():
                NV["pending"][q["sym"]] = {k: v_ for k, v_ in q.items() if k != "sym"}
    print(f"[PAPER FIX] NVPAPER restored: pending {len(NV['pending'])}, closed {len(NV['closed'])}")
    nv_save()


def np_load():
    try:
        b = state_get("np_books", {}) or {}
        with NP_LOCK:
            NP["open"] = dict(b.get("open") or {})
            NP["pending"] = dict(b.get("pending") or {})
            NP["closed"] = list(b.get("closed") or [])
            NP["start_ts"] = b.get("start_ts") or time.time()
        print(f"[NPAPER] loaded: open {len(NP['open'])}, pending {len(NP['pending'])}, closed {len(NP['closed'])}, "
              f"equity ${np_equity():.2f}")
    except Exception as ex:
        print(f"[NPAPER LOAD] {ex}")


def _book_reload(key, B, lock, tag):
    """Supabase was down at start-up: read the saved paper book now and merge what happened since."""
    b = state_get(key, None, tries=1)
    if key in _state_unread:
        return
    b = b or {}
    with lock:
        for k, v_ in list(B.items()):
            old = b.get(k)
            if k == "closed":
                B[k] = list(old or []) + list(v_)
            elif isinstance(v_, dict):
                B[k] = {**v_, **dict(old or {})}
            elif k == "start_ts" and old:
                B[k] = old
    print(f"[{tag}] saved book read late and merged: open {len(B['open'])}, closed {len(B['closed'])}")


def _np_margin_used():
    tot = 0.0
    for t in list(NP["open"].values()):
        tot += t["qty"] * t["entry"] / max(1, t["lev"])
    return tot


def _np_admit(e, sym, side, entry, sl, risk):
    """Paper capacity: engine on, one paper trade per coin, engine cap, $200-equity margin ceiling."""
    if sym in NP["open"] or sym in NP["pending"]:
        return None, "coin already in a paper trade"
    n_eng = sum(1 for t in NP["open"].values() if t["eng"] == e["name"]) + \
            sum(1 for t in NP["pending"].values() if t["eng"] == e["name"])
    if n_eng >= NP_CAPS.get(e["name"], e["max_concurrent"]):
        return None, "paper engine cap full"
    R = abs(entry - sl)
    if R <= 0:
        return None, "bad stop"
    qty = risk / R
    lev = _nx_lev(e, sym, R / entry)
    need = qty * entry / lev
    if _np_margin_used() + need > min(NP_START, np_equity()):
        return None, f"paper account full (${_np_margin_used():.0f} in use)"
    return {"qty": qty, "lev": lev, "R": R}, None


# 2026-12-20 (Faisal: "puraton N1 bondho koro"): old N1 paper (TP 0.4R) takes no new paper trades; the fixed N1v2 runs in
# the NV paper book. Already-open old-N1 paper trades close on their own stop / TP / time exits. Old N1 left out of the summary.
NP_STOPPED = {"N6": "2026-12-24, 48 closes -$45.63; replaced by N6B (range breakdown)",
              "NS5": "2026-12-29 Faisal: live only, its paper place NP1 stays free for a new strategy"}      # 2026-12-24: N1 paper back on with the v3 rules (old 0.4R trades stay out of its score)
NP_N1V3_TS = 1798082700     # 2026-12-24 03:25 UTC
print(f"[NPAPER] old paper engines stopped: {NP_STOPPED}")
_np_orig_market_open = _nx_market_open


def _nx_market_open(e, sym, side, sl, tp, risk, extra=None, tp_qty_frac=1.0):
    res = _np_orig_market_open(e, sym, side, sl, tp, risk, extra, tp_qty_frac)
    try:
        if res in ("no price", "bad stop") or not e.get("on"):
            return res
        if e["name"] in N_REMOVED:
            return res
        if e["name"] in NP_STOPPED:
            print(f"[NPAPER] {e['name']} {sym} {side} skipped: old {e['name']} paper stopped ({NP_STOPPED[e['name']]})")
            return res
        px = get_current_price(sym)
        if not px or (1 if side == "LONG" else -1) * (px - sl) <= 0:
            return res
        base = float(e["risk"])                       # full spec risk, NOT the 3% live cap
        with NP_LOCK:
            a, why_ = _np_admit(e, sym, side, px, sl, base)
            if not a:
                print(f"[NPAPER] {e['name']} {sym} {side} skipped: {why_}")
                return res
            x = dict(extra or {})
            t = {"eng": e["name"], "sym": sym, "side": side, "entry": px, "sl": sl, "sl0": sl, "tp": tp,
                 "qty": a["qty"], "qty0": a["qty"], "lev": a["lev"], "R": a["R"], "risk": base,
                 "open_ts": time.time(), "exit_due": x.get("exit_due"), "live": res,
                 "tp2": x.get("tp2"), "part": False if e["name"] == "N6" else None,
                 "peak": px, "armed": False, "realized": 0.0}
            NP["open"][sym] = t
        print(f"[NPAPER] OPEN {e['name']} {sym} {side} @ {px} SL {sl} TP {tp} risk ${base:.0f} "
              f"(live: {res}) | paper equity ${np_equity():.2f}")
        np_save()
    except Exception as ex:
        print(f"[NPAPER HOOK {sym}] {ex}")
    return res


_np_orig_n5_scan = nx_n5_scan


def nx_n5_scan(bar4_ts):
    before = set(NX["n5"]["pending"].keys())
    out = _np_orig_n5_scan(bar4_ts)
    try:
        e = NX["n5"]
        for sym, p in list(e["pending"].items()):
            if sym in before or sym in NP["pending"] or sym in NP["open"]:
                continue
            with NP_LOCK:
                NP["pending"][sym] = {"eng": "N5", "sym": sym, "side": p["side"], "entry": p["entry"], "sl": p["sl"],
                                      "tp": p["tp"], "expire": p["expire"], "placed": time.time()}
            print(f"[NPAPER] N5 setup {sym} {p['side']} limit {p['entry']} SL {p['sl']} TP {p['tp']}")
        np_save()
    except Exception as ex:
        print(f"[NPAPER N5 HOOK] {ex}")
    return out


def _np_range(sym, since, born):
    """Price range since the last check. In the first 16 min after a trade/limit is born only the live
    price is used, so a 15m bar's earlier wick (before entry) cannot fake a stop, target or fill."""
    if time.time() - born < 960:
        px = get_current_price(sym)
        return (px, px, px) if px else (None, None, None)
    return _paper_range(sym, since)


def _np_close(sym, t, px, why_, frac=1.0):
    d = 1 if t["side"] == "LONG" else -1
    q = t["qty"] * frac
    slip = NP_SLIP if why_ in ("stop", "stop-be") else 0.0
    pnl = d * (px - t["entry"]) * q - (NP_COST + slip) * t["entry"] * q
    if frac < 1.0:
        t["qty"] -= q
        t["realized"] += pnl
        return pnl
    total = t["realized"] + pnl
    rec = {"eng": t["eng"], "sym": sym, "side": t["side"], "entry": t["entry"], "exit": px, "why": why_,
           "pnl": round(total, 2), "r": round(total / t["risk"], 2), "open_ts": t["open_ts"],
           "close_ts": time.time(), "live": t.get("live")}
    with NP_LOCK:
        NP["closed"].append(rec)
        NP["open"].pop(sym, None)
    em = "✅" if total > 0 else "❌"
    msg = (f"📝 N-PAPER {em} {t['eng']} {sym} {t['side']} · {why_} · {rec['r']:+.2f}R · "
           f"{'+' if total >= 0 else '-'}${abs(total):.2f} · equity ${np_equity():.2f}")
    print(f"[NPAPER] CLOSE {t['eng']} {sym} {why_} pnl {total:+.2f} equity {np_equity():.2f} (live was: {t.get('live')})")
    try:
        send_paper(msg)
    except Exception:
        pass
    return total


def np_tick():
    now = time.time()
    br = NXB.get("value")
    # N5 paper limits: fill only while the switch is on (Fear & Greed > 22), like live
    for sym, p in list(NP["pending"].items()):
        try:
            if True:      # 2026-12-24: old N5 POC paper limits dropped (N5 v4 enters at market)
                with NP_LOCK:
                    NP["pending"].pop(sym, None)
                continue
            if not n5_switch_on(br):
                p["chk"] = now
                continue
            lo, hi, last = _np_range(sym, p.get("chk", p["placed"]), p["placed"])
            p["chk"] = now
            if lo is None:
                continue
            hit = (p["side"] == "LONG" and lo <= p["entry"]) or (p["side"] == "SHORT" and hi >= p["entry"])
            if not hit:
                continue
            e = NX["n5"]
            fill = p["entry"]
            if p["side"] == "LONG" and last is not None and last < fill:
                fill = last if hi < p["entry"] else fill
            if p["side"] == "SHORT" and last is not None and last > fill:
                fill = last if lo > p["entry"] else fill
            with NP_LOCK:
                NP["pending"].pop(sym, None)
                a, why_ = _np_admit(e, sym, p["side"], fill, p["sl"], float(e["risk"]))
                if not a:
                    print(f"[NPAPER] N5 {sym} fill skipped: {why_}")
                    continue
                NP["open"][sym] = {"eng": "N5", "sym": sym, "side": p["side"], "entry": fill, "sl": p["sl"],
                                   "sl0": p["sl"], "tp": p["tp"], "qty": a["qty"], "qty0": a["qty"], "lev": a["lev"],
                                   "R": a["R"], "risk": float(e["risk"]), "open_ts": now, "exit_due": now + 10 * 86400,
                                   "live": "n5 limit", "tp2": None, "part": None, "peak": fill, "armed": False,
                                   "realized": 0.0, "chk": now}
            print(f"[NPAPER] OPEN N5 {sym} {p['side']} @ {fill} SL {p['sl']} TP {p['tp']} | equity ${np_equity():.2f}")
        except Exception as ex:
            print(f"[NPAPER PEND {sym}] {ex}")
    for sym, t in list(NP["open"].items()):
        try:
            lo, hi, last = _np_range(sym, t.get("chk", t["open_ts"]), t["open_ts"])
            t["chk"] = now
            if lo is None or last is None:
                continue
            L = t["side"] == "LONG"
            # stop first (conservative when stop and target share a bar)
            if (L and lo <= t["sl"]) or ((not L) and hi >= t["sl"]):
                _np_close(sym, t, t["sl"], "stop-be" if t.get("part") else "stop")
                continue
            if t["eng"] == "N6" and t.get("part") is False and t.get("tp"):
                if (L and hi >= t["tp"]) or ((not L) and lo <= t["tp"]):
                    _np_close(sym, t, t["tp"], "tp1", frac=0.5)
                    t.update({"part": True, "sl": t["entry"], "tp": t.get("tp2")})
                    continue
            elif t.get("tp") and ((L and hi >= t["tp"]) or ((not L) and lo <= t["tp"])):
                _np_close(sym, t, t["tp"], "tp")
                continue
            if t["eng"] == "N7":
                t["peak"] = max(t.get("peak", t["entry"]), hi)
                if not t.get("armed") and t["peak"] >= t["entry"] * 1.05:
                    t["armed"] = True
                if t.get("armed"):
                    tsl = t["peak"] * (1 - 0.015)
                    if tsl > t["sl"]:
                        t["sl"] = tsl
                    if last <= t["sl"]:
                        _np_close(sym, t, last, "trail")
                        continue
            if t.get("exit_due") and now >= t["exit_due"]:
                _np_close(sym, t, last, "time")
                continue
        except Exception as ex:
            print(f"[NPAPER OPEN {sym}] {ex}")
    np_save()


def np_summary():
    C = NP["closed"]
    days = max(1e-9, (time.time() - NP["start_ts"]) / 86400.0)
    out = [f"N-PAPER ($200, full spec size) since {datetime.fromtimestamp(NP['start_ts'], timezone.utc).strftime('%m-%d %H:%M')} UTC "
           f"({days:.1f} days): equity ${np_equity():.2f}"]
    for name in ("N1", "N2", "N3", "N5", "N6", "N6B", "N7"):
        if (name in NP_STOPPED or name in N_REMOVED) and not any(t["eng"] == name for t in NP["open"].values()):
            continue
        rows = [x for x in C if x["eng"] == name and (name != "N1" or x["open_ts"] >= NP_N1V3_TS)]
        c0 = (PAPER_FIX or {}).get("carry", {}).get(name, [0, 0, 0.0])      # closed before the log window
        n = len(rows) + c0[0]
        if not n:
            out.append(f"  {name}: 0 closed | open {sum(1 for t in NP['open'].values() if t['eng'] == name)}")
            continue
        w = sum(1 for x in rows if x["pnl"] > 0) + c0[1]
        p = sum(x["pnl"] for x in rows) + c0[2]
        out.append(f"  {name}: {n} closed | win {100.0 * w / n:.0f}% | {'+' if p >= 0 else '-'}${abs(p):.2f} | "
                   f"{(f'{n / days * 7:.1f} trades/wk' if days >= 1 else 'trades/wk after day 1')} | open {sum(1 for t in NP['open'].values() if t['eng'] == name)}")
    missed = [x for x in C if x.get("live") not in ("opened",)]
    if missed:
        mp = sum(x["pnl"] for x in missed)
        out.append(f"  trades the LIVE account did not take: {len(missed)}, paper PnL {'+' if mp >= 0 else '-'}${abs(mp):.2f}")
    out.append(f"  open now: " + (", ".join(f"{t['eng']} {s} {t['side']}" for s, t in NP["open"].items()) or "none") +
               (f" | N5 limits waiting {len(NP['pending'])}" if NP["pending"] else ""))
    return "\n".join(out)


_np_last_report = {"day": None}


def np_loop():
    time.sleep(60)
    np_load()
    while True:
        try:
            if "np_books" in _state_unread:
                _book_reload("np_books", NP, NP_LOCK, "NPAPER")
            np_restore_1224()
            if not api_backoff_active():
                np_tick()
            d = datetime.now(timezone.utc).strftime("%Y%m%d")
            if datetime.now(timezone.utc).hour == 19 and _np_last_report["day"] != d:   # ~08:00 NZ
                _np_last_report["day"] = d
                send_tg(np_summary())
                print("[NPAPER] daily summary\n" + np_summary())
        except Exception as ex:
            print(f"[NPAPER LOOP] {ex}")
        time.sleep(60)



# ---- 2026-12-09 N-PAPER part 2: N2 (zone sweep long) and N3 (thin spike short) ----------------
# Paper takes every N2/N3 signal that passed the strategy filters, including those the live account
# refused for capacity (margin, cap, coin busy, rejected, too small). Not taken: engine OFF, bot late,
# N2 crash filter (strategy rules). Sizes at full spec: N2 $6 risk (stop 5 ATR, TP 3R, 12h),
# N3 $30 notional 2x (stop +30%, TP pre-spike close, 48h).
_NP_CAPACITY_WORDS = ("margin", "cap full", "already", "busy", "coin already used", "rejected", "qty", "minimum")


def _np_open_generic(e, sym, side, px, sl, tp, risk, exit_due, live):
    if not PAPER_X["on"]:
        return
    try:
        with NP_LOCK:
            a, why_ = _np_admit(e, sym, side, px, sl, risk)
            if not a:
                print(f"[NPAPER] {e['name']} {sym} {side} skipped: {why_}")
                return
            NP["open"][sym] = {"eng": e["name"], "sym": sym, "side": side, "entry": px, "sl": sl, "sl0": sl, "tp": tp,
                               "qty": a["qty"], "qty0": a["qty"], "lev": a["lev"], "R": a["R"], "risk": risk,
                               "open_ts": time.time(), "exit_due": exit_due, "live": live, "tp2": None, "part": None,
                               "peak": px, "armed": False, "realized": 0.0}
        print(f"[NPAPER] OPEN {e['name']} {sym} {side} @ {px} SL {sl} TP {tp} risk ${risk:.2f} (live: {live}) "
              f"| paper equity ${np_equity():.2f}")
        np_save()
    except Exception as ex:
        print(f"[NPAPER {e.get('name')} {sym}] {ex}")


# ---- 2026-12-14 N-TEST (miner short) - PAPER ONLY --------------------------------------------------
# Rule (miner, BingX 1h): SHORT when 12h return < -4.401% AND 24h return minus the cross-coin mean > +4.561%
# AND funding < 0.0004%. Entry next 1h open, stop 3 x ATR24, TP 6 x ATR24, max 24h, cap 4, $20 notional,
# plus the BTC guard (exit when a BTC 1h candle closes >= +2%). Backtest with guard, cap 4, $/wk at $20:
# Binance 2021 +0.75, 2022 +0.18, 2023 +1.45, 2024 -0.78, 2025 +4.56, 2026 +8.62; BingX Nov25-Dec26 +2.19 (59% win).
# Paper only until its paper record passes the live bar.
NT_NOTIONAL = 20.0


def _np_et():
    return {"name": "NT", "max_concurrent": 4, "lev": 10}


def ns5_strong(hour_ts):
    """share of coins ($200k+ in 24h) whose last 1h close is over their 1h EMA50, as in vm/ns5_fix.py. None = unknown."""
    n = up = 0
    for d in list(NXC.values()):
        if len(d["t"]) < 50 or d["t"][-1] != hour_ts or sum(d["qv"][-24:]) < 2e5:
            continue
        c = d["c"][-600:]
        e = c[0]
        for x in c[1:]:
            e += (x - e) * 2.0 / 51
        n += 1
        up += c[-1] > e
    return up / n if n >= 50 else None


def _ns5_rows(url, params, headers=None):
    r = requests.get(url, params=params, headers=headers, timeout=12)
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code} {r.text[:60]}")
    return r.json()


def ns5_bx_funding(sym, hour_ts):
    """(last settled rate up to the bar open, sum paid last 8h, sum paid last 72h) from BingX history. None = unreadable."""
    try:
        d = _ns5_rows(BASE_URL + "/openApi/swap/v2/quote/fundingRate", {"symbol": sym, "limit": 100}).get("data") or []
        # settlement hour of each row, relative to the bar's open hour (0 = at bar open, 1 = now)
        rows = sorted(((int(x["fundingTime"]) + 60000 - hour_ts) // 3600000, float(x["fundingRate"])) for x in d)
        old = [r for h, r in rows if -9 <= h <= 0]
        if not old:
            return None
        f8 = sum(r for h, r in rows if -7 < h <= 1)
        f72 = sum(r for h, r in rows if -71 < h <= 1)
        return old[-1], f8, f72
    except Exception as ex:
        print(f"[NS5 {sym}] BingX funding: {ex}")
        return None


def ns5_bn_funding(sym, hour_ts):
    """Binance last settled rate up to the bar open, via the Supabase function. None = coin not on Binance or unreachable."""
    if not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return None
    url = SUPABASE_URL + "/functions/v1/" + NS5_BN_FN
    for reg in S1_REGIONS:
        try:
            j = _ns5_rows(url, {"symbol": sym.replace("-", "")},
                          {"apikey": SUPABASE_SERVICE_KEY, "Authorization": "Bearer " + SUPABASE_SERVICE_KEY, "x-region": reg})
            if not isinstance(j, list):
                raise RuntimeError(str(j)[:60])
            rows = sorted(((int(x["fundingTime"]) + 60000 - hour_ts) // 3600000, float(x["fundingRate"])) for x in j)
            old = [r for h, r in rows if -9 <= h <= 0]
            return old[-1] if old else None
        except Exception as ex:
            print(f"[NS5 {sym}] Binance funding via {reg}: {ex}")
    return None


def nx_ntest_scan(hour_ts):
    """NS5 v3, 2027-01-01 (EXP036). See the NS5 block near the end of the file."""
    try:
        r24 = {}
        for sym, d in NXC.items():
            if len(d["t"]) >= 30 and d["t"][-1] == hour_ts and d["c"][-25] > 0 and sum(d["qv"][-24:]) >= 2e5:
                r24[sym] = d["c"][-1] / d["c"][-25] - 1
        when = f"{datetime.fromtimestamp(hour_ts / 1000, timezone.utc):%m-%d %H:%M}"
        if len(r24) < 50:
            print(f"[NS5] hour {when} only {len(r24)} coins, no scan")
            return
        if not _NS5.get("bn_checked"):          # once after a start: is the Binance funding route alive?
            _NS5["bn_checked"] = True
            v = ns5_bn_funding("BTC-USDT", hour_ts)
            print(f"[NS5 ROUTE] Binance funding {'OK, BTC ' + format(v, '.6f') if v is not None else 'NOT reachable'}")
            if v is None:
                send_tg("⚠️ NS5: Binance funding পড়া যাচ্ছে না (bn-funding)। আপাতত শুধু BingX funding দিয়ে চলবে।")
        up = ns5_strong(hour_ts)
        note = f"alts over EMA50 {'n/a' if up is None else f'{up * 100:.0f}%'} (needs > {NS5_ALTS_MIN * 100:.0f}%)"
        NX["ns5"]["last_note"] = f"{when} UTC: {note}"
        if up is None or up <= NS5_ALTS_MIN:
            print(f"[NS5] hour {when} scanned {len(r24)}, closed: {note}")
            why_funnel("NS5", hour_ts, [("coins", len(r24))], "NO SCAN - " + note)
            return
        mean24 = sum(r24.values()) / len(r24)
        n = opened = 0
        for sym in sorted(r24):
            d = NXC[sym]
            c = d["c"]
            r12 = c[-1] / c[-13] - 1
            rel = r24[sym] - mean24
            if not (-0.18 < r12 < -0.05 and 0.04 < rel <= 0.40 and c[-1] > c[-2]):
                continue
            if sym.replace("-USDT", "").startswith(NS5_NOT_CRYPTO[:2]) or sym.replace("-USDT", "") in NS5_NOT_CRYPTO:
                continue
            trs = [max(d["h"][i] - d["l"][i], abs(d["h"][i] - c[i - 1]), abs(d["l"][i] - c[i - 1])) for i in range(-24, 0)]
            atr = sum(trs) / 24.0
            if not (0.002 < atr / c[-1] <= 0.10):
                continue
            bx = ns5_bx_funding(sym, hour_ts)
            if bx is None:
                continue
            last, f8, f72 = bx
            if not (f8 > -0.006 and f72 > -0.10):
                continue
            bn = ns5_bn_funding(sym, hour_ts)
            gap = None if bn is None else last - bn
            low = last < 0.000004 and not (gap is not None and gap <= -0.0003)
            if not (low or (gap is not None and gap > 0.0002)):
                continue
            px = get_current_price(sym)
            if not px or atr <= 0:
                continue
            n += 1
            opened += ns5_try(sym, px, px + NS5_SL_ATR * atr, max(px - NS5_TP_ATR * atr, px * 0.05), hour_ts) == "opened"
        print(f"[NS5] hour {when} scanned {len(r24)}, {note}, signals {n}, opened {opened}")
        why_funnel("NS5", hour_ts, [("coins", len(r24)), ("signals", n), ("opened", opened)], note)
    except Exception as ex:
        print(f"[NS5 SCAN] {ex}")


def _np_e2():
    return {"name": "N2", "max_concurrent": int(N2Z.get("max_concurrent", 16)), "lev": int(N2Z.get("max_lev", 20))}


def _np_e3():
    return {"name": "N3", "max_concurrent": int(N3.get("max_concurrent", 10)), "lev": int(N3.get("lev", 2))}


def _np_n2(sym, side, atr, bar_ts, live):
    if "N2" in N_REMOVED:
        return
    px = get_current_price(sym)
    if not px or atr <= 0:
        return
    d = 1 if side == "LONG" else -1
    R = N2Z["sl_atr"] * atr
    risk = float(_NX_BASE.get("n2z_risk") or N2Z["risk"])
    _np_open_generic(_np_e2(), sym, side, px, px - d * R, px + d * N2Z["tp_r"] * R, risk,
                     (int(bar_ts) + (N2Z["hold_bars"] + 1) * N2Z_BAR) / 1000.0, live)


def _np_n3(sym, pre, bar_ts, live, q24=None):
    px = get_current_price(sym)
    if not px:
        return
    notional = float(_NX_BASE.get("n3_notional") or N3["notional"]) * n3_size_x(q24)
    sl = px * (1 + N3["stop_pct"])
    tp = pre if px > pre else px * 0.97
    _np_open_generic(_np_e3(), sym, "SHORT", px, sl, tp, notional * N3["stop_pct"],
                     (int(bar_ts) + (N3["hold_h"] + 1) * N3_BAR) / 1000.0, live)


_NP_CTX = {"n2": None, "n3": None}
_np_orig_n2z_open = n2z_open


def n2z_open(sym, sig, bar_ts):
    _NP_CTX["n2"] = (sym, sig, bar_ts)
    res = _np_orig_n2z_open(sym, sig, bar_ts)
    _NP_CTX["n2"] = None
    try:
        if res != "no price" and N_CTRL.get("n2"):
            _np_n2(sym, sig[0], sig[1], bar_ts, res)
    except Exception as ex:
        print(f"[NPAPER N2 HOOK] {ex}")
    return res


_np_orig_n2z_msg = _n2z_msg_signal


def _n2z_msg_signal(sym, side, entry, sl, tp, qty, ap, r24, why_):
    _np_orig_n2z_msg(sym, side, entry, sl, tp, qty, ap, r24, why_)
    try:
        # refusals from n2z_scan (not from inside n2z_open, which the n2z_open hook already papers)
        if _NP_CTX["n2"] is None and N_CTRL.get("n2") and any(w in str(why_) for w in _NP_CAPACITY_WORDS):
            R = abs(entry - sl)
            atr = R / N2Z["sl_atr"] if N2Z["sl_atr"] else 0
            bar_ts = int(time.time() * 1000) // N2Z_BAR * N2Z_BAR - N2Z_BAR
            _np_n2(sym, side, atr, bar_ts, f"refused: {why_}")
    except Exception as ex:
        print(f"[NPAPER N2 MSG HOOK] {ex}")


_np_orig_n3_open = n3_open


def n3_open(sym, sig, bar_ts):
    _NP_CTX["n3"] = (sym, sig, bar_ts)
    res = _np_orig_n3_open(sym, sig, bar_ts)
    _NP_CTX["n3"] = None
    try:
        if res != "no price" and N3.get("on"):
            _np_n3(sym, sig[4], bar_ts, res, sig[2])
    except Exception as ex:
        print(f"[NPAPER N3 HOOK] {ex}")
    return res


_NP_N3_PRE = {}
_np_orig_n3_signal = n3_signal


def n3_signal(bars, bar_ts):
    s = _np_orig_n3_signal(bars, bar_ts)
    try:
        if s:
            _NP_N3_PRE[(round(s[0], 6), round(s[1], 6))] = s[3]      # (r4, r1) -> pre-spike close
    except Exception:
        pass
    return s


_np_orig_n3_msg = _n3_msg_signal


def _n3_msg_signal(sym, px, r4, r1, why_):
    _np_orig_n3_msg(sym, px, r4, r1, why_)
    try:
        if _NP_CTX["n3"] is None and N3.get("on") and any(w in str(why_) for w in _NP_CAPACITY_WORDS):
            pre = _NP_N3_PRE.get((round(r4, 6), round(r1, 6))) or px / (1 + max(r1, 0.12))
            bar_ts = int(time.time() * 1000) // N3_BAR * N3_BAR - N3_BAR
            _np_n3(sym, pre, bar_ts, f"refused: {why_}")
    except Exception as ex:
        print(f"[NPAPER N3 MSG HOOK] {ex}")



# ---- 2026-12-09 event pause for N2 / N3 live entries and N5 resting limits (paper unaffected) ----
_ev_orig_n2_live = _np_orig_n2z_open


def _np_orig_n2z_open(sym, sig, bar_ts):
    _ev = nx_event_pause()
    if _ev:
        globals()["why"]("N2", sym, f"signal not opened: event pause ({_ev})")
        return "event pause"
    return _ev_orig_n2_live(sym, sig, bar_ts)


_ev_orig_n3_live = _np_orig_n3_open

# 2026-12-24 LIVE N3 BTC gate (Faisal: "n3 live koro"): no new N3 short while BTC is down more than 2% over 24h.
# chart-connector vm/n3_confirm.py, exact live N3 as baseline, $30 notional, $/wk before -> after: BingX live 1y +8.36 -> +9.41,
# Binance 2025-26 +4.85 -> +5.03, 2023-24 +1.04 -> +1.03, 2020-21 +0.35 -> +0.83, 2022 +0.62 -> +0.75; max drawdown lower in all
# five. PAPER keeps taking every N3 spike, so the gate is measured live (paper rows say "live: BTC gate").
N3_BTC24_MIN = -0.02
_N3_B24 = {"bar": None, "v": None}


def n3_btc24(bar_ts):
    """BTC return over the 24 hours that end with the bar bar_ts. None (gate open) if BingX gives no clean bars."""
    if _N3_B24["bar"] == bar_ts and _N3_B24["v"] is not None:
        return _N3_B24["v"]
    v = None
    try:
        c = {x[0]: x[4] for x in _nx_bars("BTC-USDT", "1h", 40, NX_H1)}
        if c.get(bar_ts) and c.get(bar_ts - 24 * NX_H1):
            v = c[bar_ts] / c[bar_ts - 24 * NX_H1] - 1
    except Exception as ex:
        print(f"[N3 BTC GATE] {ex}")
    _N3_B24.update(bar=bar_ts, v=v)
    return v


def _np_orig_n3_open(sym, sig, bar_ts):
    _ev = nx_event_pause()
    if _ev:
        globals()["why"]("N3", sym, f"spike not opened: event pause ({_ev})")
        return "event pause"
    b24 = n3_btc24(bar_ts)
    if b24 is not None and b24 < N3_BTC24_MIN:
        return f"BTC gate: BTC 24h {b24 * 100:+.1f}% below {N3_BTC24_MIN * 100:.0f}%"
    return _ev_orig_n3_live(sym, sig, bar_ts)


_ev_orig_n5_pending = nx_n5_pending


def nx_n5_pending():
    _ev = nx_event_pause()
    if not _ev:
        return _ev_orig_n5_pending()
    # Run the normal manager with N5 seen as OFF: it still detects fills (and places their stop/TP),
    # pulls every resting limit, and places none. Then restore the switch.
    e = NX["n5"]
    was_on = e["on"]
    try:
        e["on"] = False
        _ev_orig_n5_pending()
    finally:
        e["on"] = was_on
        nx_save()

_np_prev_status = nx_status_lines


def nx_status_lines():
    s = _np_prev_status()
    try:
        return s + "\n" + np_summary()
    except Exception as ex:
        return s + f"\nN-PAPER: unavailable ({ex})"


_np_prev_cmd = _n_handle_cmd


def _n_handle_cmd(text):
    if text.strip().lower() in ("/np", "/npaper", "/paper_n"):
        send_tg(np_summary())
        return True
    return _np_prev_cmd(text)



_nm_prev_cmd = _n_handle_cmd


def _n_handle_cmd(text):
    """New names typed in Telegram: /ns1... = old /n3..., /n2... = old /n5..."""
    t = text.strip().lower()
    if t in ("/n1_start", "/n1_stop", "/n7_start", "/n7_stop"):
        send_tg(t[1:3].upper().replace("N1", "The old N-one") + " engine was removed on 2026-12-25; nothing to switch.")
        return True
    if t == "/ns1" or t.startswith("/ns1_"):
        t = "/n3" + t[4:]
    elif t == "/n2" or t.startswith("/n2_"):
        t = "/n5" + t[3:]
    elif t.startswith("/ns3_"):
        t = "/n6b" + t[4:]
    return _nm_prev_cmd(t)


# ============================================================================
# 2026-12-20  NV = PAPER-ONLY fixed versions N1v2, N6v3, N7v2 (Faisal 12-20: "tui nije control niye paper a bosha").
# Own virtual book (state key nv_books), own log tag [NVPAPER], closes go to the Niti Paper channel.
# No live orders, no keys, live engines and the old N-PAPER book are untouched.
# Specs = exactly the backtested configs (NSER notes 12-20):
#  N1v2  btc30 = BTC 1h close / close 720 bars ago - 1.
#        SHORT (btc30 < 0.10): 24h quote vol >= $1M, last settled funding <= -0.03%, 24h return +5..+60%,
#        ATR14/close >= 1%, close below 99% of its 6/12/24h range, red signal bar, 4h return < 0.
#        Resting SELL LIMIT at signal-bar high +1% for 24 bars; stop entry +3%, TP entry -9.9% (3.3R), max 480h.
#        LONG (btc30 >= 0.10): funding <= -0.03%, 24h return +10..+60%, close > highest high of previous 24 bars;
#        market entry; stop = lowest low of last 6 bars (0.5%..25%); TP 3R; max 168h.
#        One trade per coin, 8 bars cooldown after exit, cap 5, $2 risk.
#  N6v3  SHORT (btc30 < 0.10 and BTC 24h <= +2%): bot's N6 signal (breadth > 70%, capitulation pause off,
#        EMA40 touch + red close, >= 0.372 ATR below EMA40, RK 2h Sell, stop high + 3 ATR) and coin close/EMA960 - 1 > -0.20,
#        ATR14/close < 3%. LONG (btc30 >= 0.10): N6 universe, RK 2h Buy, prev close > EMA40, low touches EMA40,
#        green close above EMA40 with >= 0.37 ATR distance, close/EMA960 - 1 < 0.20, ATR < 3%, stop = low - 3 ATR (<= 25%).
#        Both legs: TP 5R, once +2.5R in favour stop moves to lock +2R, max 720h, max 8 open per leg,
#        max 2 new per leg per 24h, no new entry on a leg for 12h after a loss on that leg, 8 bars per-coin cooldown, $1.90 risk.
#  N7v2  N7 signal unchanged (bottom 2% of 24h range, ATR/2 >= 1.2%, 24h $vol >= $1M, next close above dip-bar high,
#        stop 8 x ATR/2, alt median 72h >= -10%), new exits: no early trail; once price reaches +4R the stop
#        trails at peak - 1.5R; max 480h; no new entry when btc30 < -0.10. Cap 10, $3 risk.
#  N5v2  (added 12-20) N5 signal unchanged (bot's live N5 scan: 4h box 40 bars, manipulation + expansion, breadth 70%,
#        capitulation pause for shorts, limit at box POC valid 80 x 4h, fills only while N5 switch is on = yesterday's
#        Fear & Greed > 22). New risk: stop = POC -/+ 1 x 4h ATR (Wilder 14) instead of 1 ATR beyond the manipulation
#        extreme; skip the setup if that stop is < 2.5% from POC; TP 4R; max 20 days. Cap 10 (open + limits), $2 risk.
#        Cause found 12-20: old stop ~15% wide (median), wins mostly 10-day time exits ~0.9R.
#        Backtest F&G>22, cap 10: BingX live 1h Dec25-Dec26 4.1/wk 31% +0.43R (halves +0.23/+0.63), avg win 3.7R;
#        Binance 15m 2021-2026 +0.23/+0.45/+0.32/+0.25/+0.20/+0.12 R per trade.
# Costs as N-PAPER: 0.07% round trip + 0.05% slip on stops.
# ============================================================================
NV = {"open": {}, "pending": {}, "closed": [], "cool": {}, "n7watch": {}, "n7cool": {}, "legs": {},
      "start_ts": time.time()}
NV_LOCK = _threading.RLock()
NV_CFG = {
    "N1v2": {"risk": 2.0, "cap": 5},
    "N6v3": {"risk": 1.90, "cap_leg": 8, "per24": 2, "pause_h": 12},
    "N7v2": {"risk": 3.0, "cap": 10},
    "N5v2": {"risk": 2.0, "cap": 10, "atr_k": 1.0, "min_stop": 0.025, "tp_r": 4.0, "hold_h": 480},
}
_NV_BTC = {"hour": None, "b30": None, "b24": None}
_NV_RK = {}


def nv_save():
    try:
        with NV_LOCK:
            st = {k: NV.get(k, {}) for k in ("open", "pending", "cool", "n7watch", "n7cool", "legs", "start_ts", "n2s", "n2s_last")}
            st["closed"] = NV["closed"][-2000:]
            state_put("nv_books", st)
    except Exception as ex:
        print(f"[NVPAPER SAVE] {ex}")


def nv_load():
    try:
        b = state_get("nv_books", {}) or {}
        with NV_LOCK:
            for k in ("open", "pending", "cool", "n7watch", "n7cool", "legs", "n2s", "n2s_last"):
                NV[k] = dict(b.get(k) or {})
            NV["closed"] = list(b.get("closed") or [])
            NV["start_ts"] = b.get("start_ts") or time.time()
        print(f"[NVPAPER] loaded: open {len(NV['open'])}, pending {len(NV['pending'])}, closed {len(NV['closed'])}")
    except Exception as ex:
        print(f"[NVPAPER LOAD] {ex}")


def _nv_btc(hour_ts):
    """btc30 / btc24 on closed BTC 1h bars up to hour_ts (cached per hour)."""
    if _NV_BTC["hour"] == hour_ts:
        return _NV_BTC["b30"], _NV_BTC["b24"]
    b30 = b24 = None
    try:
        bars = _nx_bars("BTC-USDT", "1h", 800, NX_H1)
        bars = [x for x in bars if x[0] <= hour_ts]
        if len(bars) >= 721 and bars[-1][0] == hour_ts:
            c = [x[4] for x in bars]
            b30 = c[-1] / c[-721] - 1
            b24 = c[-1] / c[-25] - 1
    except Exception as ex:
        print(f"[NVPAPER BTC] {ex}")
    _NV_BTC.update(hour=hour_ts, b30=b30, b24=b24)
    return b30, b24


def _nv_rk(sym, hour_ts):
    """RK 2h state via the cached wrapper below (the old N6 scan and N6v3 share one API call per coin per hour)."""
    hit = (sym, hour_ts) in _NV_RK
    st = _nx_rk_state(sym)
    if not hit:
        time.sleep(N_REQ_PAUSE)
    return st


_nv_orig_rk = _nx_rk_state


def _nx_rk_state(sym):
    hour_ts = int(time.time() * 1000) // NX_H1 * NX_H1 - NX_H1
    k = (sym, hour_ts)
    if k in _NV_RK:
        return _NV_RK[k]
    st = _nv_orig_rk(sym)
    _NV_RK[k] = st
    for kk in [x for x in _NV_RK if x[1] < hour_ts - 2 * NX_H1]:
        _NV_RK.pop(kk, None)
    return st


def _nv_busy(sym):
    return sym in NV["open"] or sym in NV["pending"] or NV["cool"].get(sym, 0) > time.time()


def _nv_open(eng, leg, sym, side, entry, sl, tp, hold_h, extra=None, live="NV paper only"):
    if not PAPER_X["on"]:
        return False
    R = abs(entry - sl)
    if R <= 0 or not entry:
        return False
    risk = NV_CFG[eng]["risk"]
    t = {"eng": eng, "leg": leg, "sym": sym, "side": side, "entry": entry, "sl": sl, "sl0": sl, "tp": tp,
         "qty": risk / R, "R": R, "risk": risk, "open_ts": time.time(), "exit_due": time.time() + hold_h * 3600,
         "peak": entry, "trough": entry, "locked": False, "live": live}
    t.update(extra or {})
    with NV_LOCK:
        NV["open"][sym] = t
        if eng == "N6v3":
            NV["legs"].setdefault(leg, {"entries": [], "loss_ts": 0})["entries"].append(time.time())
    print(f"[NVPAPER] OPEN {eng} {sym} {side} @ {entry:.6g} SL {sl:.6g} TP {tp if tp is None else f'{tp:.6g}'} "
          f"risk ${risk:.2f} hold {hold_h}h")
    nv_save()
    return True


def _nv_close(sym, t, px, why_):
    d = 1 if t["side"] == "LONG" else -1
    slip = NP_SLIP if why_ in ("stop", "lock", "trail") else 0.0
    pnl = d * (px - t["entry"]) * t["qty"] - (NP_COST + slip) * t["entry"] * t["qty"]
    rec = {"eng": t["eng"], "leg": t.get("leg"), "sym": sym, "side": t["side"], "entry": t["entry"], "exit": px,
           "why": why_, "pnl": round(pnl, 2), "r": round(pnl / t["risk"], 2), "open_ts": t["open_ts"], "close_ts": time.time()}
    with NV_LOCK:
        NV["closed"].append(rec)
        NV["open"].pop(sym, None)
        if t["eng"] != "N7v2":                       # N1v2 / N6v3: 8 bars cooldown after exit (N7 uses its 24h dip cooldown)
            NV["cool"][sym] = time.time() + 8 * 3600
        if t["eng"] == "N6v3" and pnl < 0:
            NV["legs"].setdefault(t.get("leg"), {"entries": [], "loss_ts": 0})["loss_ts"] = time.time()
    msg = (f"📝 N-PAPER v2 {'✅' if pnl > 0 else '❌'} {t['eng']} {sym} {t['side']} · {why_} · {rec['r']:+.2f}R · "
           f"{'+' if pnl >= 0 else '-'}${abs(pnl):.2f}")
    print(f"[NVPAPER] CLOSE {t['eng']} {sym} {t['side']} {why_} {rec['r']:+.2f}R pnl {pnl:+.2f}")
    try:
        send_paper(msg)
    except Exception:
        pass


# ---------------------------------------------------------------- scans (run right after the N-set scans each hour)
def nv_n1_scan(hour_ts, b30):
    if b30 is None:
        print("[NVPAPER] N1v2: BTC 30d return unknown, no scan")
        return
    cap = NV_CFG["N1v2"]["cap"]
    n_open = sum(1 for t in NV["open"].values() if t["eng"] == "N1v2") + sum(1 for p in NV["pending"].values() if p["eng"] == "N1v2")
    short_mode = b30 < 0.10
    k = {"coins": 0, "base": 0, "funding": 0, "signal": 0, "placed": 0}
    for sym, d in list(NXC.items()):
        try:
            if not d["t"] or d["t"][-1] != hour_ts or len(d["c"]) < 60:
                continue
            k["coins"] += 1
            if _nv_busy(sym):
                continue
            C, H, L, O = d["c"], d["h"], d["l"], d["o"]
            i = len(C) - 1
            if sum(d["qv"][-24:]) < 1e6:
                continue
            r24 = C[i] / C[i - 24] - 1
            if short_mode:
                if not (0.05 <= r24 <= 0.60):
                    continue
                if _atr_wilder_first(H, L, C)[i] / C[i] < 0.01:
                    continue
                ok = True
                for W in (6, 12, 24):
                    hh, ll = max(H[i - W + 1:i + 1]), min(L[i - W + 1:i + 1])
                    if not hh > ll or C[i] >= ll + 0.99 * (hh - ll):
                        ok = False
                        break
                if not ok or not C[i] < O[i] or not C[i] / C[i - 4] - 1 < 0:
                    continue
            else:
                if not (0.10 <= r24 <= 0.60) or not C[i] > max(H[i - 24:i]):
                    continue
            k["base"] += 1
            fr = _nx_last_funding(sym)
            time.sleep(N_REQ_PAUSE)
            if fr is None or fr > -0.0003:
                continue
            k["funding"] += 1
            k["signal"] += 1
            if n_open >= cap:
                print(f"[NVPAPER] N1v2 {sym} signal skipped: cap {cap} full")
                continue
            if short_mode:
                lim = H[i] * 1.01
                with NV_LOCK:
                    NV["pending"][sym] = {"eng": "N1v2", "leg": "S", "sym": sym, "side": "SHORT", "limit": lim,
                                          "placed": time.time(), "expire": time.time() + 24 * 3600}
                print(f"[NVPAPER] N1v2 {sym} SHORT limit {lim:.6g} (signal high +1%) valid 24h")
                n_open += 1
                k["placed"] += 1
            else:
                px = get_current_price(sym) or C[i]
                sl = min(L[i - 5:i + 1])
                dist = (px - sl) / px
                if not (0.005 <= dist <= 0.25):
                    continue
                if _nv_open("N1v2", "L", sym, "LONG", px, sl, px + 3.0 * (px - sl), 168):
                    n_open += 1
                    k["placed"] += 1
        except Exception as ex:
            print(f"[NVPAPER N1v2 {sym}] {ex}")
    print(f"[NVPAPER] N1v2 {datetime.fromtimestamp(hour_ts / 1000, timezone.utc):%m-%d %H:%M} bar: mode "
          f"{'SHORT' if short_mode else 'LONG'} (BTC 30d {b30 * 100:+.1f}%) {k}")


def nv_n6_scan(hour_ts, b30, b24):
    if b30 is None:
        print("[NVPAPER] N6v3: BTC 30d return unknown, no scan")
        return
    cfg = NV_CFG["N6v3"]
    now = time.time()
    leg = "S" if b30 < 0.10 else "L"
    st = NV["legs"].setdefault(leg, {"entries": [], "loss_ts": 0})
    st["entries"] = [x for x in st["entries"] if x > now - 86400]
    note = ""
    if leg == "S":
        br = NXB["hist"].get(hour_ts)
        cap_on, _cn = nx_capitulation(hour_ts)
        if b24 is None or b24 > 0.02:
            note = f"no shorts: BTC 24h {('n/a' if b24 is None else f'{b24 * 100:+.1f}%')} > +2%"
        elif br is None or br <= 0.70:
            note = f"no shorts: breadth {'n/a' if br is None else f'{br * 100:.0f}%'} <= 70%"
        elif cap_on:
            note = "no shorts: capitulation pause"
    if not note and now < st["loss_ts"] + cfg["pause_h"] * 3600:
        note = f"leg {leg} paused 12h after a loss"
    if note:
        print(f"[NVPAPER] N6v3 {datetime.fromtimestamp(hour_ts / 1000, timezone.utc):%m-%d %H:%M} bar: {note}")
        return
    n = 0
    for sym in nx_n6_universe(hour_ts):
        try:
            open_leg = sum(1 for t in NV["open"].values() if t["eng"] == "N6v3" and t.get("leg") == leg)
            if open_leg >= cfg["cap_leg"] or len(st["entries"]) >= cfg["per24"]:
                break
            d = NXC.get(sym)
            if not d or d["t"][-1] != hour_ts or len(d["c"]) < 300 or _nv_busy(sym):
                continue
            O, H, L, C = d["o"], d["h"], d["l"], d["c"]
            i = len(C) - 1
            e40 = _nx_ema(C, 40)
            atr = _nx_rma(_nx_tr(H, L, C), 14)[i]
            if atr <= 0 or atr / C[i] >= 0.03:
                continue
            ext = C[i] / _nx_ema(C, 960)[i] - 1
            if leg == "S":
                if not (C[i - 1] < e40[i - 1] and H[i] >= e40[i] and C[i] < e40[i] and C[i] < O[i]):
                    continue
                if (e40[i] - C[i]) / atr < 0.372 or ext <= -0.20:
                    continue
                if _nv_rk(sym, hour_ts) != -1:
                    continue
                sl = H[i] + 3.0 * atr
                px = get_current_price(sym) or C[i]
                if sl - px <= 0:
                    continue
                tp = px - 5.0 * (sl - px)
                side = "SHORT"
            else:
                if not (C[i - 1] > e40[i - 1] and L[i] <= e40[i] and C[i] > e40[i] and C[i] > O[i]):
                    continue
                if (C[i] - e40[i]) / atr < 0.37 or ext >= 0.20:
                    continue
                if _nv_rk(sym, hour_ts) != 1:
                    continue
                sl = L[i] - 3.0 * atr
                px = get_current_price(sym) or C[i]
                if px - sl <= 0 or (px - sl) / px > 0.25:
                    continue
                tp = px + 5.0 * (px - sl)
                side = "LONG"
            if _nv_open("N6v3", leg, sym, side, px, sl, tp, 720):
                n += 1
        except Exception as ex:
            print(f"[NVPAPER N6v3 {sym}] {ex}")
    print(f"[NVPAPER] N6v3 {datetime.fromtimestamp(hour_ts / 1000, timezone.utc):%m-%d %H:%M} bar: leg {leg} "
          f"(BTC 30d {b30 * 100:+.1f}%, 24h {('n/a' if b24 is None else f'{b24 * 100:+.1f}%')}), opened {n}")


def nv_n7_scan(hour_ts, b30):
    cap = NV_CFG["N7v2"]["cap"]
    med72 = nx_alt_med72(hour_ts)
    n = 0
    for sym, w in list(NV["n7watch"].items()):
        NV["n7watch"].pop(sym, None)
        d = NXC.get(sym)
        try:
            if not d or d["t"][-1] != hour_ts or d["t"][-2] != w["bar"]:
                continue
            C, H, L = d["c"], d["h"], d["l"]
            j = len(C) - 1
            if not C[j] > w["hi"]:
                continue
            atr = 0.5 * _atr_wilder_first(H, L, C)[j]
            sl = C[j] - 8.0 * atr
            if sl <= 0 or not (0.005 <= (C[j] - sl) / C[j] <= 0.5):
                continue
            if med72 is not None and med72 < N7_MED72_MIN:
                continue
            if b30 is None or b30 < -0.10:
                print(f"[NVPAPER] N7v2 {sym} signal skipped: BTC 30d {('n/a' if b30 is None else f'{b30 * 100:+.1f}%')} < -10%")
                continue
            if _nv_busy(sym) or sum(1 for t in NV["open"].values() if t["eng"] == "N7v2") >= cap:
                continue
            px = get_current_price(sym) or C[j]
            if px - sl <= 0:
                continue
            if _nv_open("N7v2", "L", sym, "LONG", px, sl, None, 480):
                n += 1
        except Exception as ex:
            print(f"[NVPAPER N7v2 {sym}] {ex}")
    for sym, d in list(NXC.items()):
        try:
            if not d["t"] or d["t"][-1] != hour_ts or len(d["c"]) < 60:
                continue
            if NV["n7cool"].get(sym, 0) > hour_ts:
                continue
            C, H, L = d["c"], d["h"], d["l"]
            i = len(C) - 1
            if sum(d["qv"][-24:]) < 1e6:
                continue
            hh, ll = max(H[i - 23:i + 1]), min(L[i - 23:i + 1])
            if not hh > ll or (C[i] - ll) / (hh - ll) > 0.02:
                continue
            if 0.5 * _atr_wilder_first(H, L, C)[i] / C[i] < 0.012:
                continue
            NV["n7cool"][sym] = hour_ts + 24 * NX_H1
            NV["n7watch"][sym] = {"bar": hour_ts, "hi": H[i]}
        except Exception as ex:
            print(f"[NVPAPER N7v2 SCAN {sym}] {ex}")
    NV["n7cool"] = {s: v_ for s, v_ in NV["n7cool"].items() if v_ > hour_ts}
    print(f"[NVPAPER] N7v2 {datetime.fromtimestamp(hour_ts / 1000, timezone.utc):%m-%d %H:%M} bar: opened {n}, "
          f"dips waiting {len(NV['n7watch'])}")



# ============================================================================ N2s paper (NSER 2026-12-23)
# N2 SHORT engine, separate engine, PAPER ONLY (own dict NV["n2s"], closes go to NV["closed"] as eng "N2s").
# Backtested config (EXP002, short-only book): BingX live 1h Dec25-Dec26 440 tr 10.6/wk 25% +0.40R ($8.5/wk at $2 risk),
# Binance 2022 +0.12R, 2025-26 +0.27R, pooled 1428 trades +0.26R, wins >= 2R 97.5%, avg 3.6 open, peak margin $122,
# side flip -0.25R, random shorts -0.07R, cost x2 +0.23R.
# Engine on only while BTC is under a FALLING 200-day average (30-day slope of the average < 0).
# Signal on a closed 1h bar, coin = BingX USDT perp with 7-day avg daily $ volume >= $1M and ATR14/close >= 0.8%:
#   * within the last 13 bars a close broke below the lowest low of the 168 bars before it (that low = level);
#     this bar's high >= level x 0.995, close < level, close < previous close (failed retest)
#   * alt breadth (share of those coins with close > own 1h EMA720, >= 20 coins) <= 30%, BTC 30d < -5%
#   * no short for 7 days after BTC fell >= 20% in 7 days (capitulation pause)
#   * coin's last funding >= -0.01% unless BTC 30d < -8%
#   * when BTC 30d < -10%: BTC must be >= 12.5% under its 200-day average and BTC 180d < +15%
#   * one signal per coin per 24h, cap 10 open
# Entry at the signal close (live price), stop entry + 1.5 x ATR14(1h). Exit: once the best price reaches +4.5R the stop
# trails at max(+3R, best - 1R); after 5 days the stop moves to entry and +3R is taken if the trail is not on; no time
# limit (backtest path 180 days). Cost 0.2% + 0.05% stop slip, $2 risk.
NV.setdefault("n2s", {}); NV.setdefault("n2s_last", {})
NV_CFG["N2s"] = {"risk": 2.0, "cap": 10, "k": 1.5, "trail_on": 4.5, "floor": 3.0, "hold_d": 5, "take": 3.0,
                 "cost": 0.002, "slip": 0.0005}
_N2S_BTC = {"day": None, "v": None}


def _n2s_btc():
    """BTC daily: (close/200d SMA - 1, 30-day slope of the SMA, 180d return, 7d returns of the last 8 days)."""
    day = int(time.time() // 86400)
    if _N2S_BTC["day"] == day and _N2S_BTC["v"] is not None:
        return _N2S_BTC["v"]
    v = None
    try:
        cs = _closed_only(get_candles("BTC-USDT", limit=400, interval="1d") or [], 86400000)
        c = [cl(x) for x in sorted(cs, key=_bar_ms)]
        if len(c) >= 232:
            sma = [sum(c[k - 200:k]) / 200.0 for k in range(len(c) - 31, len(c) + 1)]
            v = {"d200": c[-1] / sma[-1] - 1.0, "slope": sma[-1] / sma[0] - 1.0, "r180": c[-1] / c[-181] - 1.0,
                 "under": c[-1] < sma[-1], "sma": sma[-1]}
    except Exception as ex:
        print(f"[NVPAPER N2s BTC] {ex}")
    _N2S_BTC.update(day=day, v=v)
    return v


def _n2s_ok_coin(d, i):
    q = sum(d["qv"][max(0, i - 167):i + 1]) / 7.0
    if q < 1e6 or len(d["c"]) < 760:
        return None
    atr = _nx_rma(_nx_tr(d["h"], d["l"], d["c"]), 14)[i]
    if atr <= 0 or atr / d["c"][i] < 0.008:
        return None
    return atr


N2S_ON = False   # 12-24: Faisal's hard gate, win >= 50% realised; N2s backtest win 25% -> off paper (no new entries)


def nv_n2s_scan(hour_ts, b30):
    cfg = NV_CFG["N2s"]
    if not N2S_ON:
        return
    hh = datetime.fromtimestamp(hour_ts / 1000, timezone.utc).strftime("%m-%d %H:%M")
    bt = _n2s_btc()
    if b30 is None or bt is None:
        print(f"[NVPAPER] N2s {hh} bar: BTC data missing, no scan"); return
    if not (bt["under"] and bt["slope"] < 0):
        print(f"[NVPAPER] N2s {hh} bar: engine off (BTC {bt['d200'] * 100:+.1f}% vs 200d avg, avg slope 30d {bt['slope'] * 100:+.2f}%)"); return
    if b30 >= -0.05:
        print(f"[NVPAPER] N2s {hh} bar: no shorts, BTC 30d {b30 * 100:+.1f}% >= -5%"); return
    if b30 < -0.10 and not (bt["d200"] <= -0.125 and bt["r180"] < 0.15):
        print(f"[NVPAPER] N2s {hh} bar: deep fall but BTC only {bt['d200'] * 100:+.1f}% under its 200d avg, no shorts"); return
    try:
        bb = _nx_bars("BTC-USDT", "1h", 400, NX_H1)
        bc = [x[4] for x in bb if x[0] <= hour_ts]
        if len(bc) >= 337 and min(bc[k] / bc[k - 168] - 1.0 for k in range(len(bc) - 168, len(bc))) <= -0.20:
            print(f"[NVPAPER] N2s {hh} bar: capitulation pause (BTC fell >= 20% in 7 days within the last 7 days)"); return
    except Exception as ex:
        print(f"[NVPAPER N2s BTC1h] {ex}"); return
    # breadth: share of eligible coins with close > own EMA720
    up = cnt = 0; elig = {}
    for sym, d in NXC.items():
        try:
            if not d["t"] or d["t"][-1] != hour_ts:
                continue
            i = len(d["c"]) - 1
            atr = _n2s_ok_coin(d, i)
            if atr is None:
                continue
            e720 = _nx_ema(d["c"], 720)[i]
            cnt += 1; up += d["c"][i] > e720; elig[sym] = atr
        except Exception:
            pass
    br = up / cnt if cnt >= 20 else None
    if br is None or br > 0.30:
        print(f"[NVPAPER] N2s {hh} bar: no shorts, alt breadth {'n/a' if br is None else f'{br * 100:.0f}%'} > 30% ({cnt} coins)"); return
    n = 0; sig = 0
    for sym, atr in elig.items():
        try:
            if len(NV["n2s"]) >= cfg["cap"]:
                break
            if sym in NV["n2s"] or NV["n2s_last"].get(sym, 0) > time.time() - 86400:
                continue
            d = NXC[sym]; H, L, C = d["h"], d["l"], d["c"]; i = len(C) - 1
            lvl = None
            for b in range(i - 1, i - 14, -1):          # latest break bar in [i-13, i-1]
                lo = min(L[b - 168:b])
                if C[b] < lo:
                    lvl = lo; break
            if lvl is None or not (H[i] >= lvl * 0.995 and C[i] < lvl and C[i] < C[i - 1]):
                continue
            sig += 1
            fr = _nx_last_funding(sym)
            if b30 >= -0.08 and (fr is None or fr < -0.0001):
                print(f"[NVPAPER] N2s {sym} signal skipped: funding {fr} < -0.01%"); continue
            px = get_current_price(sym) or C[i]
            sl = px + cfg["k"] * atr
            R = sl - px
            if R <= 0:
                continue
            NV["n2s"][sym] = {"eng": "N2s", "sym": sym, "side": "SHORT", "entry": px, "sl": sl, "sl0": sl, "R": R,
                              "qty": cfg["risk"] / R, "risk": cfg["risk"], "open_ts": time.time(), "best": px,
                              "trailing": False, "held": False, "level": lvl}
            NV["n2s_last"][sym] = time.time(); n += 1
            print(f"[NVPAPER] OPEN N2s {sym} SHORT @ {px:.6g} SL {sl:.6g} (1.5 ATR) retest of {lvl:.6g}, breadth {br * 100:.0f}%")
        except Exception as ex:
            print(f"[NVPAPER N2s {sym}] {ex}")
    for k_ in [k_ for k_, v_ in NV["n2s_last"].items() if v_ < time.time() - 2 * 86400]:
        NV["n2s_last"].pop(k_, None)
    print(f"[NVPAPER] N2s {hh} bar: BTC 30d {b30 * 100:+.1f}%, {bt['d200'] * 100:+.1f}% vs 200d avg, breadth {br * 100:.0f}% of {cnt}, "
          f"signals {sig}, opened {n}, open {len(NV['n2s'])}")


def _n2s_close(sym, t, px, why_):
    cfg = NV_CFG["N2s"]
    slip = cfg["slip"] if why_ in ("stop", "trail", "entry") else 0.0
    pnl = (t["entry"] - px) * t["qty"] - (cfg["cost"] + slip) * t["entry"] * t["qty"]
    rec = {"eng": "N2s", "leg": "S", "sym": sym, "side": "SHORT", "entry": t["entry"], "exit": px, "why": why_,
           "pnl": round(pnl, 2), "r": round(pnl / t["risk"], 2), "open_ts": t["open_ts"], "close_ts": time.time()}
    with NV_LOCK:
        NV["closed"].append(rec); NV["n2s"].pop(sym, None)
    print(f"[NVPAPER] CLOSE N2s {sym} SHORT {why_} {rec['r']:+.2f}R pnl {pnl:+.2f}")
    try:
        send_paper(f"📝 N-PAPER v2 {'✅' if pnl > 0 else '❌'} N2s {sym} SHORT · {why_} · {rec['r']:+.2f}R · "
                   f"{'+' if pnl >= 0 else '-'}${abs(pnl):.2f}")
    except Exception:
        pass


def nv_n2s_tick():
    cfg = NV_CFG["N2s"]; now = time.time()
    for sym, t in list(NV["n2s"].items()):
        try:
            lo, hi, last = _np_range(sym, t.get("chk", t["open_ts"]), t["open_ts"])
            t["chk"] = now
            if lo is None or last is None:
                continue
            E, R = t["entry"], t["R"]
            if hi >= t["sl"]:                        # stop / trail / entry stop (fills at the worse of level and last)
                why_ = "trail" if t["trailing"] else ("entry" if t["held"] else "stop")
                _n2s_close(sym, t, max(t["sl"], last) if last > t["sl"] else t["sl"], why_); continue
            if t["held"] and not t["trailing"] and lo <= E - cfg["take"] * R:
                _n2s_close(sym, t, E - cfg["take"] * R, "take3R"); continue
            t["best"] = min(t["best"], lo)
            pk = (E - t["best"]) / R
            if pk >= cfg["trail_on"]:
                t["trailing"] = True
                t["sl"] = min(t["sl"], E - max(cfg["floor"], pk - 1.0) * R)
            if not t["held"] and now >= t["open_ts"] + cfg["hold_d"] * 86400:
                t["held"] = True
                t["sl"] = min(t["sl"], E)
                if last >= t["sl"]:                  # already above the moved stop: out at the last price
                    _n2s_close(sym, t, last, "entry"); continue
        except Exception as ex:
            print(f"[NVPAPER N2s OPEN {sym}] {ex}")


def nv_scan(hour_ts):
    if not PAPER_X["on"]:
        return
    b30, b24 = _nv_btc(hour_ts)
    for fn, args in ((nv_n1_scan, (hour_ts, b30)), (nv_n6_scan, (hour_ts, b30, b24)), (nv_n7_scan, (hour_ts, b30)),
                     (nv_n2s_scan, (hour_ts, b30))):
        try:
            fn(*args)
        except Exception as ex:
            print(f"[NVPAPER SCAN {fn.__name__}] {ex}")
    nv_save()


_nv_prev_ntest = nx_ntest_scan


def nx_ntest_scan(hour_ts):
    try:
        _nv_prev_ntest(hour_ts)
    finally:
        try:
            nv_scan(hour_ts)
        except Exception as ex:
            print(f"[NVPAPER SCAN] {ex}")


# ---- 2026-12-24 N6B = the new N6 idea, PAPER ONLY (no live order path) -----------------------------
# SHORT when a coin closes (1h) under its 7-day box for the first time: box = high/low of the 160 bars before, height <= 25%,
# no close over a box top in the last 160 bars (those are N5's setups), coin 7-day volume >= $39M/day, BTC 30d return < 0.
# Stop = one box height above the entry, TP = one box height below, max 168 h, one per coin, cap 10, $3 risk.
# chart-connector vm/n_edge.py N6B100, $10 risk, trades/wk, win, $/wk: BingX live 1y 1.5 65% +3.2; Binance 2025-26 5.3 55% +5.1;
# 2023-24 3.7 51% +2.8; 2020-21 1.9 62% +3.7; 2022 6.5 57% +9.9. Beats a random coin shorted in the same hours in all five.
N6B = {"name": "N6B", "on": True, "risk": 3.0, "lev": 10, "max_concurrent": 10, "open": {}, "cool": {}}
N6B_Q7 = 3.93e7


def n6b_signal(d, hour_ts):
    """box height (fraction) if the last closed 1h bar is a first close under the 160 h box, else None."""
    H, L, C, T = d["h"], d["l"], d["c"], d["t"]
    i = len(C) - 1
    if i < 330 or T[-1] != hour_ts or T[i - 321] != hour_ts - 321 * NX_H1:
        return None
    lo, lo1, hi = min(L[i - 160:i]), min(L[i - 161:i - 1]), max(H[i - 160:i])
    if lo <= 0 or not (C[i] < lo and C[i - 1] >= lo1):
        return None
    ht = hi / lo - 1
    if ht > 0.25 or sum(d["qv"][i - 168:i]) / 7.0 < N6B_Q7 or sum(d["qv"][-24:]) < 1e6:
        return None
    for k in range(i - 159, i + 1):
        if C[k] > max(H[k - 160:k]):
            return None
    return max(ht, 0.01)


def n6b_scan(hour_ts):
    b30, _b24 = _nv_btc(hour_ts)
    k = dict.fromkeys(("coins", "box broken down", "opened live", "opened on paper"), 0)
    if b30 is None or b30 >= 0:
        why_funnel("N6B", hour_ts, [("coins", len(NXC))], f"NO SCAN - BTC 30d {'n/a' if b30 is None else f'{b30 * 100:+.1f}%'} (needs < 0)")
        return
    for sym, d in list(NXC.items()):
        k["coins"] += 1
        try:
            ht = n6b_signal(d, hour_ts)
            if ht is None or N6B["cool"].get(sym, 0) > hour_ts:
                continue
            k["box broken down"] += 1
            N6B["cool"][sym] = hour_ts + 8 * NX_H1
            px = get_current_price(sym)
            if not px:
                continue
            c = d["c"][-1]
            before = sym in NP["open"]
            # 2026-12-25 LIVE (Faisal: "shob live hobe"); the wrapped order function also books the same trade on paper
            r_ = _nx_market_open(NX["n6b"], sym, "SHORT", c * (1 + ht), c * (1 - ht), NX["n6b"]["risk"],
                                 {"exit_due": time.time() + 168 * 3600, "bar_ts": hour_ts})
            k["opened live"] += 1 if r_ == "opened" else 0
            k["opened on paper"] += 1 if (sym in NP["open"] and not before) else 0
        except Exception as ex:
            print(f"[N6B SCAN {sym}] {ex}")
    why_funnel("N6B", hour_ts, list(k.items()), f"BTC 30d {b30 * 100:+.1f}%")


# ---- 2026-12-24 N1B = the new N1 idea, PAPER ONLY (no live order path) -----------------------------
# REMOVED FROM PAPER the same day (Faisal): R:R 1:0.9 is under his 1:2 bar. Never scanned; kept only as a record.
# SHORT when a coin that sat still for 2 days (high/low of the 48 bars before <= 6%) closes (1h) under that box for the first
# time and is more than 9% under its 1h EMA800. Stop = one box height above, TP = one box height below, max 168 h,
# one per coin, 8 h cooldown, cap 10, $1.5 risk (at $3 the $200 test account had drawdowns up to $208).
# chart-connector vm/n_range_ok.py, $10 risk, trades/wk, win, $/wk: BingX live 1y 22.1 55% +13.5; Binance 2025-26 18.0 57% +15.5;
# 2023-24 10.4 55% +4.5; 2020-21 2.0 67% +5.7; 2022 10.2 59% +14.6. Beats a random coin shorted in the same hours in all five.
N1B = {"name": "N1B", "on": False, "risk": 1.5, "lev": 10, "max_concurrent": 10, "open": {}, "cool": {}}


def n1b_signal(d, hour_ts):
    """(box height, distance from EMA800) if the last closed 1h bar is a first close under a quiet 48 h box, else None."""
    H, L, C, T = d["h"], d["l"], d["c"], d["t"]
    i = len(C) - 1
    if i < 330 or T[-1] != hour_ts or T[i - 49] != hour_ts - 49 * NX_H1 or not d["ema"]:
        return None
    lo, lo1, hi = min(L[i - 48:i]), min(L[i - 49:i - 1]), max(H[i - 48:i])
    if lo <= 0 or not (C[i] < lo and C[i - 1] >= lo1) or hi / lo - 1 > 0.06 or sum(d["qv"][-24:]) < 1e6:
        return None
    return max(hi / lo - 1, 0.01), C[i] / d["ema"] - 1


def n1b_scan(hour_ts):
    k = dict.fromkeys(("coins", "quiet box broken down", "over 9% under EMA800", "opened on paper"), 0)
    for sym, d in list(NXC.items()):
        k["coins"] += 1
        try:
            s_ = n1b_signal(d, hour_ts)
            if s_ is None or N1B["cool"].get(sym, 0) > hour_ts:
                continue
            k["quiet box broken down"] += 1
            N1B["cool"][sym] = hour_ts + 8 * NX_H1
            ht, ext = s_
            if ext >= -0.09:
                continue
            k["over 9% under EMA800"] += 1
            px = get_current_price(sym)
            if not px:
                continue
            c = d["c"][-1]
            before = sym in NP["open"]
            _np_open_generic(N1B, sym, "SHORT", px, c * (1 + ht), c * (1 - ht), N1B["risk"], time.time() + 168 * 3600, "N1B paper only")
            k["opened on paper"] += 1 if (sym in NP["open"] and not before) else 0
        except Exception as ex:
            print(f"[N1B SCAN {sym}] {ex}")
    why_funnel("N1B", hour_ts, list(k.items()), "paper only")


_n6b_prev_ntest = nx_ntest_scan


def nx_ntest_scan(hour_ts):
    _n6b_prev_ntest(hour_ts)                                   # 2027-01-02: the old NS3 scan (n6b_scan) is replaced by n23_scan


_nv_prev_n5 = nx_n5_scan


def nx_n5_scan(bar4_ts):
    """N5v2 paper rides on the live N5 scan: every NEW live N5 setup becomes an N5v2 paper limit at the same POC
    with the new stop / target."""
    before = set(NX["n5"]["pending"].keys())
    out = _nv_prev_n5(bar4_ts)
    try:
        cfg = NV_CFG["N5v2"]
        for sym, p in list(NX["n5"]["pending"].items()):
            if sym in before or _nv_busy(sym):
                continue
            n_ = sum(1 for t in NV["open"].values() if t["eng"] == "N5v2") + \
                 sum(1 for q in NV["pending"].values() if q.get("eng") == "N5v2")
            if n_ >= cfg["cap"]:
                print(f"[NVPAPER] N5v2 {sym} skipped: cap {cfg['cap']}")
                continue
            bars = _nx_bars(sym, "4h", 220, NX_H4)
            if not bars or bars[-1][0] != bar4_ts:
                print(f"[NVPAPER] N5v2 {sym} skipped: 4h bars not ready")
                continue
            atr4 = _atr_wilder_first([b[2] for b in bars], [b[3] for b in bars], [b[4] for b in bars])[-1]
            d = 1 if p["side"] == "LONG" else -1
            poc = float(p["entry"])
            sl = poc - d * cfg["atr_k"] * atr4
            if atr4 <= 0 or cfg["atr_k"] * atr4 / poc < cfg["min_stop"]:
                print(f"[NVPAPER] N5v2 {sym} skipped: stop {cfg['atr_k'] * atr4 / poc * 100:.2f}% < {cfg['min_stop'] * 100:.1f}%")
                continue
            tp = poc + d * cfg["tp_r"] * cfg["atr_k"] * atr4
            with NV_LOCK:
                NV["pending"][sym] = {"eng": "N5v2", "side": p["side"], "limit": poc, "sl": sl, "tp": tp,
                                      "placed": time.time(), "expire": float(p["expire"])}
            print(f"[NVPAPER] N5v2 setup {sym} {p['side']} limit {poc:.6g} SL {sl:.6g} TP {tp:.6g} "
                  f"(stop {cfg['atr_k'] * atr4 / poc * 100:.1f}%)")
        nv_save()
    except Exception as ex:
        print(f"[NVPAPER N5v2 HOOK] {ex}")
    return out


# ---------------------------------------------------------------- fills and exits (every minute)
def nv_tick():
    now = time.time()
    for sym, p in list(NV["pending"].items()):
        try:
            if now >= p["expire"]:
                with NV_LOCK:
                    NV["pending"].pop(sym, None)
                print(f"[NVPAPER] {p.get('eng', 'N1v2')} {sym} limit expired unfilled")
                continue
            if not PAPER_X["on"]:
                p["chk"] = now
                continue
            if p.get("eng") == "N5v2" and not n5_switch_on(NXB.get("value")):
                p["chk"] = now                      # like live N5: the limit only rests while Fear & Greed > 22
                continue
            lo, hi, last = _np_range(sym, p.get("chk", p["placed"]), p["placed"])
            p["chk"] = now
            if p.get("eng") == "N5v2":
                Lg = p["side"] == "LONG"
                if lo is None or (Lg and lo > p["limit"]) or ((not Lg) and hi < p["limit"]):
                    continue
                with NV_LOCK:
                    NV["pending"].pop(sym, None)
                _nv_open("N5v2", p["side"][0], sym, p["side"], p["limit"], p["sl"], p["tp"],
                         NV_CFG["N5v2"]["hold_h"], live="NV limit fill at POC")
                continue
            if hi is None or hi < p["limit"]:
                continue
            fill = max(p["limit"], last) if last is not None and lo is not None and lo > p["limit"] else p["limit"]
            with NV_LOCK:
                NV["pending"].pop(sym, None)
            _nv_open("N1v2", "S", sym, "SHORT", fill, fill * 1.03, fill * (1 - 0.099), 480, live="NV limit fill")
        except Exception as ex:
            print(f"[NVPAPER PEND {sym}] {ex}")
    for sym, t in list(NV["open"].items()):
        try:
            lo, hi, last = _np_range(sym, t.get("chk", t["open_ts"]), t["open_ts"])
            t["chk"] = now
            if lo is None or last is None:
                continue
            Lg = t["side"] == "LONG"
            if (Lg and lo <= t["sl"]) or ((not Lg) and hi >= t["sl"]):
                why_ = "lock" if t.get("locked") else ("trail" if t.get("trailing") else "stop")
                _nv_close(sym, t, t["sl"], why_)
                continue
            if t.get("tp") is not None and ((Lg and hi >= t["tp"]) or ((not Lg) and lo <= t["tp"])):
                _nv_close(sym, t, t["tp"], "tp")
                continue
            R = t["R"]
            if t["eng"] == "N6v3" and not t.get("locked"):
                if Lg and hi >= t["entry"] + 2.5 * R:
                    t["sl"] = max(t["sl"], t["entry"] + 2.0 * R); t["locked"] = True
                elif (not Lg) and lo <= t["entry"] - 2.5 * R:
                    t["sl"] = min(t["sl"], t["entry"] - 2.0 * R); t["locked"] = True
            if t["eng"] == "N7v2":
                t["peak"] = max(t.get("peak", t["entry"]), hi)
                if t["peak"] >= t["entry"] + 4.0 * R:
                    t["trailing"] = True
                    t["sl"] = max(t["sl"], t["peak"] - 1.5 * R)
                    if last <= t["sl"]:
                        _nv_close(sym, t, last, "trail")
                        continue
            if now >= t["exit_due"]:
                _nv_close(sym, t, last, "time")
                continue
        except Exception as ex:
            print(f"[NVPAPER OPEN {sym}] {ex}")
    nv_save()


def nv_summary():
    C = NV["closed"]
    days = max(1e-9, (time.time() - NV["start_ts"]) / 86400.0)
    out = [f"N-PAPER v2 (fixed N1v2 / N6v3 / N7v2 / N5v2, paper only) since "
           f"{datetime.fromtimestamp(NV['start_ts'], timezone.utc).strftime('%m-%d %H:%M')} UTC ({days:.1f} days):"]
    for name in ("N1v2", "N6v3", "N7v2", "N5v2", "N2s"):
        rows = [x for x in C if x["eng"] == name]
        op = len(NV.get("n2s", {})) if name == "N2s" else sum(1 for t in NV["open"].values() if t["eng"] == name)
        pend = sum(1 for p in NV["pending"].values() if p.get("eng", "N1v2") == name)
        if not rows:
            out.append(f"  {name}: 0 closed | open {op}" + (f" | limits waiting {pend}" if pend else ""))
            continue
        w = sum(1 for x in rows if x["pnl"] > 0)
        p = sum(x["pnl"] for x in rows)
        rr = sum(x["r"] for x in rows) / len(rows)
        out.append(f"  {name}: {len(rows)} closed | win {100.0 * w / len(rows):.0f}% | {rr:+.2f}R/trade | "
                   f"{'+' if p >= 0 else '-'}${abs(p):.2f} | {len(rows) / days * 7:.1f} trades/wk | open {op}"
                   + (f" | limits waiting {pend}" if pend else ""))
    return "\n".join(out)


_nv_last_report = {"day": None}


def nv_loop():
    time.sleep(75)
    nv_load()
    print("[NVPAPER] started: N1v2 / N6v3 / N7v2 paper only")
    while True:
        try:
            if "nv_books" in _state_unread:
                _book_reload("nv_books", NV, NV_LOCK, "NVPAPER")
            nv_restore_1224()
            if not api_backoff_active():
                nv_tick()
                try:
                    nv_n2s_tick()
                except Exception as ex:
                    print(f"[NVPAPER N2s TICK] {ex}")
            d_ = datetime.now(timezone.utc).strftime("%Y%m%d")
            if datetime.now(timezone.utc).hour == 19 and _nv_last_report["day"] != d_:
                _nv_last_report["day"] = d_
                send_tg(nv_summary())
                print("[NVPAPER] daily summary\n" + nv_summary())
        except Exception as ex:
            print(f"[NVPAPER LOOP] {ex}")
        time.sleep(60)


# ============================================================================
# 2026-12-26  NS4 = the B10 engine on the Oracle VM (service omee-b10-live, chart-connector vm/b10_live.py). Faisal: the old NS4 (weak-coin
# short only) is deleted, B10 takes its place and is live. B10 sends the orders itself on THIS BingX account: coin shorts with their own stop
# and target, plus one shared BTC-USDT LONG as hedge WITHOUT a stop. This bot sends no NS4 order. It has to know those positions, so that it
# never adopts them, never puts a stop on the hedge, never closes them on its own time stop and never trades the same coin.
# How it knows them: B10 opens in CROSSED margin, every order of this bot is ISOLATED (set_isolated_margin). A crossed coin SHORT or a crossed
# BTC LONG that no engine here has in its book = NS4.
NX["n6b"] = {"tag": "nx6b", "name": "N6B", "on": AUTO_RESUME_ON_START, "risk": 3.0, "risk_pct": 0.015, "reserve": 17.0, "lev": 10,
             "max_concurrent": 10, "open": {}, "last_note": ""}
NS4_BTC = "BTC-USDT"
NS4_TAG = "nxs4"
NS4V = {"pos": {}, "ok_ts": 0.0, "book": {}, "loaded": False, "stop_chk": 0.0, "warned": {}}
_ns4_prev_all_open = all_open_symbols


def ns4_is_vm(p, own):
    """p = a row of get_open_positions(); own = coins in this bot's books."""
    if p.get("cross") is not True or p["symbol"] in own:
        return False
    ps = str(p["pos_side"]).upper()
    return (ps == "LONG") if p["symbol"] == NS4_BTC else (ps == "SHORT")


def all_open_symbols():
    return set(_ns4_prev_all_open()) | set(NS4V["pos"])


_ns4_prev_margin_used = nx_margin_used


def nx_margin_used():
    return _ns4_prev_margin_used() + sum(float(p.get("margin") or 0) for p in list(NS4V["pos"].values()))


def ns4_tick():
    """Reads the NS4 positions; tells Faisal when one opens or closes and journals the closed ones (coin leg + its part of the BTC hedge)."""
    rows = get_open_positions(strict=True)
    if rows is None:
        return
    own = set(_ns4_prev_all_open())
    now = time.time()
    NS4V["pos"] = {p["symbol"]: p for p in rows if ns4_is_vm(p, own)}
    NS4V["ok_ts"] = now
    for s_ in NS4V["pos"]:
        _ISO_DONE.discard(s_)               # B10 made this coin CROSSED: switch it back to isolated before our own next trade on it
    book, ch = NS4V["book"], False
    for sym, p in NS4V["pos"].items():
        if sym == NS4_BTC:
            continue
        t = book.get(sym)
        if t:
            ch = ch or t.get("gone", 0) > 0 or abs(t["qty"] - p["amt"]) > 1e-9
            t.update({"qty": p["amt"], "gone": 0})
            continue
        bx = get_current_price(NS4_BTC) or 0
        book[sym] = {"qty": p["amt"], "entry": p["avg"], "btc": bx, "open_ts": now, "gone": 0}
        ch = True
        print(f"[NS4 VM] OPEN {sym} SHORT {p['amt']} @ {p['avg']}")
        send_tg(f"🔔 NS4 (VM) {sym} SHORT @ {px_round(sym, p['avg'])}, ${p['amt'] * p['avg']:.1f} + BTC LONG hedge")
    for sym in list(book):
        if sym in NS4V["pos"]:
            continue
        t = book[sym]
        t["gone"] = t.get("gone", 0) + 1
        ch = True
        if t["gone"] < 2:
            continue
        px, bx = get_current_price(sym) or t["entry"], get_current_price(NS4_BTC) or t["btc"]
        usd = t["qty"] * t["entry"]
        pnl = get_income_pnl(sym, t["open_ts"] * 1000 - 120000)
        est = pnl is None
        if est:
            pnl = (t["entry"] - px) * t["qty"] - 0.0011 * usd
        h = usd * (bx / t["btc"] - 1) - 0.0011 * usd if t.get("btc") and bx else 0.0
        tot = pnl + h
        with NX_LOCK:
            N_CLOSED.append({"tag": NS4_TAG, "symbol": sym, "side": "SHORT", "pnl": round(tot, 2), "btc_pnl": round(h, 2),
                             "r": round(tot / max(usd, 1e-9), 4), "open_ts": t["open_ts"], "close_ts": now})
            closed = N_CLOSED[-2000:]
        state_put("n_closed", closed)
        book.pop(sym, None)
        m = (f"{'✅' if tot > 0 else '❌'} NS4 (VM) {sym} SHORT closed {'+' if tot >= 0 else '-'}${abs(tot):.2f} "
             f"(coin {pnl:+.2f}{' estimated' if est else ''}, BTC hedge {h:+.2f} estimated)")
        print("[NS4 VM] " + m)
        send_tg(m)
        send_journal(m + "\nNiti Journal")
    if ch:
        state_put("ns4_vm_book", book)
    if now - NS4V["stop_chk"] >= 600:
        NS4V["stop_chk"] = now
        for sym, t in list(book.items()):
            if now - t["open_ts"] > 600 and not t.get("gone") and get_open_orders_for(sym)[0] is None and now - NS4V["warned"].get(sym, 0) > 21600:
                NS4V["warned"][sym] = now
                send_tg(f"⚠️ NS4 (VM) {sym} SHORT has no stop on BingX that this bot can see. B10 on the VM should put it back.")


NS4_FLAG = "NEO-USDC"                      # no engine trades USDC pairs


def ns4_flag_sync():
    """Tells B10 on the VM whether it may open new trades. The two programs share only the BingX account, so the message is the LONG leverage
    setting of a pair nobody trades: 3x = no new entries, 5x = go. B10 reads it before every entry. It is only a setting, no order."""
    want = NS4_SW["on"]
    if _SW["saved"] is None or "switches" in _state_unread:
        return                              # the saved on/off choice is not read yet: keep what B10 has
    try:
        h_ = {"X-BX-APIKEY": API_KEY}
        u_ = BASE_URL + "/openApi/swap/v2/trade/leverage"
        lev = 5 if want else 3
        got = (requests.get(u_, params=build_signed_params({"symbol": NS4_FLAG}), headers=h_, timeout=10).json().get("data") or {}).get("longLeverage")
        if got is None:
            return
        if int(got) != lev:
            NS4_SW["sent"] = None
            x = requests.post(u_, params=build_signed_params({"symbol": NS4_FLAG, "side": "LONG", "leverage": lev}), headers=h_, timeout=10).json()
            if x.get("code") != 0:
                print(f"[NS4 VM] flag not set: {x}")
                return
        if NS4_SW["sent"] != want:
            print(f"[NS4 VM] B10 told: {'ON' if want else 'OFF'}")
        NS4_SW["sent"] = want
    except Exception as ex:
        print(f"[NS4 VM] flag: {ex}")


def ns4_line():
    P_ = [p for s_, p in NS4V["pos"].items() if s_ != NS4_BTC]
    b = NS4V["pos"].get(NS4_BTC)
    when = datetime.fromtimestamp(NS4V["ok_ts"], timezone.utc).strftime("%H:%M UTC") if NS4V["ok_ts"] else "not yet"
    n, wr, pl = _agg_closed(_n_rows(0, NS4_TAG))
    return (f"NS4 (B10 on the VM, 3 bull-market shorts + BTC hedge, {'ON' if NS4_SW['on'] else 'OFF'}{'' if NS4_SW['sent'] == NS4_SW['on'] else ' (VM not told yet)'}, only while BTC is over its 30-day mean): open {len(P_)}"
            + (": " + ", ".join(f"{p['symbol']} {p.get('upl', 0):+.2f}$" for p in P_) if P_ else "")
            + (f" | BTC hedge {b['amt']} {b.get('upl', 0):+.2f}$" if b else "")
            + f" | {n} closed, win {wr:.0f}%, {'+' if pl >= 0 else '-'}${abs(pl):.2f} | read {when}")


def ns4_loop():
    time.sleep(40)
    try:
        print(f"[NX] live equity ${nx_cap():.2f}, margin in use ${nx_margin_used():.2f}, risk per trade: "
              + ", ".join(f"{NX[x]['name']} ${nx_risk(NX[x]['risk'], NX[x].get('risk_pct')):.2f}" for x in ("n5", "n6b")))
    except Exception as ex:
        print(f"[NX] equity: {ex}")
    while True:
        try:
            if not NS4V["loaded"]:
                NS4V["book"].update(state_get("ns4_vm_book", {}, tries=3) or {})
                NS4V["loaded"] = True
                print(f"[NS4 VM] watching B10: {len(NS4V['book'])} in the book")
            if not api_backoff_active():
                ns4_tick()
                if NS4_SW["sent"] != NS4_SW["on"] or time.time() - NS4V.get("flag_ts", 0) > 900:
                    NS4V["flag_ts"] = time.time()
                    ns4_flag_sync()
        except Exception as ex:
            print(f"[NS4 VM LOOP] {ex}")
        time.sleep(30)


_ns4_prev_status = nx_status_lines


def nx_status_lines():
    return _ns4_prev_status() + "\n" + ns4_line()


_ns4_prev_report = n_report_lines


def n_report_lines(since_ts):
    out = _ns4_prev_report(since_ts)
    try:
        n, wr, p = _agg_closed(_n_rows(since_ts, NS4_TAG))
        out.append(f"NS4: {n} trades | win {wr:.0f}% | {'+' if p >= 0 else '-'}${abs(p):.2f} | open {len([s_ for s_ in NS4V['pos'] if s_ != NS4_BTC])}")
    except Exception as ex:
        print(f"[NS4 REPORT] {ex}")
    return out


_ns4_prev_cmd = _n_handle_cmd


def _n_handle_cmd(text):
    t = text.strip().lower()
    if t in ("/ns4", "/ns4_status"):
        send_tg(ns4_line())
        return True
    if t in ("/ns4_start", "/ns4_stop"):
        NS4_SW["on"] = t.endswith("start")
        ns4_flag_sync()
        send_tg(ns4_line())
        return True
    return _ns4_prev_cmd(text)


# ============================================================================
# 2026-12-29  NS5 = the paper engine NT / NP1, now LIVE (Faisal: "ns5 kore np1 k live koro. 3 dollar risk rakho"). Its paper copy is off.
# Signal, stop, target, 24 h exit and BTC guard are the ones paper ran (nx_ntest_scan): 12h return < -4.401%, 24h return minus the coin mean
# > +4.561%, funding < 0.0004%; stop 3 x ATR24, TP 6 x ATR24, max 24 h, 4 trades at most. Size: $3 at the stop (paper had $20 notional, about $2.3).
# Paper 12-20..12-28: 35 closed, 63% win, +$24.04 (one trade +$8.55). BingX backtest 59% win, +$3.89/wk at $20 notional; Binance 2024 negative.
# Own brake: once the realised NS5 result reaches -$20 no new NS5 trade is opened (open ones run on). Raise NS5_MAX_LOSS to go on.
# 2027-01-01 v3 (Faisal, EXP036): v2's average win was smaller than its average loss and it entered while the coin was still falling.
# Now: 12h fall 5-18%, 24h over the coin mean 4-40%, last 1h candle green, ATR24 <= 10%, funding paid by shorts not over 0.6% in 8h / 10% in 72h,
# BingX funding < 0.0004% unless 0.02% above Binance, never 0.03% or more below Binance; > 30% of alts over 1h EMA50. Stop 1.5 ATR, TP 6 ATR,
# 96 h, BTC guard, cap 8, $2. BingX live candles 12-2025..12-2026 with real funding and live-like slippage: 9.9/wk, win 52%, win:loss 1:1.49,
# $+6/wk at $2, worst fall $39 (v2 same test: 11.6/wk, 56%, 1:0.91). 15-20 Dec 2026 (unseen): 2 wins of 10.
NS5_ALTS_MIN = 0.30
NS5_HOLD_H = 96
NS5_MAX_LOSS = -20.0
NS5_SL_ATR, NS5_TP_ATR = 1.5, 6.0
NS5_BN_FN = "bn-funding"           # Supabase edge function (Binance funding history; Binance blocks Render)
NS5_NOT_CRYPTO = ("XAU", "XAG", "PAXG", "XAUT", "XPT", "XPD", "TRUMPSOL", "BZ", "CL", "NATGAS", "COPPER", "USDC", "FDUSD",
                  "TUSD", "BUSD", "USDE", "USD1", "EUR", "BTCDOM")
NX["ns5"] = {"tag": "nxs5", "name": "NS5", "on": AUTO_RESUME_ON_START, "risk": 2.0, "risk_pct": 0.015, "reserve": 17.0, "lev": 10,
             "max_concurrent": 8, "open": {}, "last_note": ""}
_NS5 = {"halt_msg": False, "naked_msg": {}}


def ns5_block():
    """Reason why NS5 may not open now, else None (quiet checks: the same signal comes back every hour, no Telegram for these)."""
    e = NX["ns5"]
    if not e["on"]:
        return "NS5 is OFF"
    if "n_closed" in _state_unread or "nx_books" in _state_unread:
        return "saved results not read yet"
    n, _wr, p = _agg_closed(_n_rows(0, "nxs5"))
    if p <= NS5_MAX_LOSS:
        if not _NS5["halt_msg"]:
            _NS5["halt_msg"] = True
            send_tg(f"⛔ NS5 থেমেছে: মোট -${abs(p):.2f} ({n} ট্রেড), সীমা -${abs(NS5_MAX_LOSS):.0f}। নতুন ট্রেড নেবে না, খোলা ট্রেড নিজের stop/TP-তে চলবে।")
        return f"loss brake: {p:+.2f}"
    if len(e["open"]) >= e["max_concurrent"]:
        return f"cap full ({len(e['open'])}/{e['max_concurrent']})"
    return None


def ns5_try(sym, px, sl, tp, hour_ts):
    e = NX["ns5"]
    if sym in e["open"]:
        return "already open"
    b = ns5_block()
    if b:
        why("NS5", sym, f"signal not opened: {b}")
        print(f"[NS5] {sym} signal not opened: {b}")
        return b
    x = {"exit_due": time.time() + NS5_HOLD_H * 3600, "bar_ts": hour_ts}
    _load_price_prec()
    mq = float(symbol_min_qty.get(sym, 0) or 0)
    if mq * (sl - px) > 1.2 * e["risk"]:            # nx_min_qty may raise the size up to 12% of the account; NS5 stays at its own risk
        why("NS5", sym, f"signal not opened: BingX minimum order would risk ${mq * (sl - px):.2f}")
        return "min order too big"
    before = _positions_map()
    if before is None or any(s_ == sym for s_, _p in before):
        why("NS5", sym, "signal not opened: coin already held or positions unreadable")
        return "held"
    try:
        res = _nx_market_open(e, sym, "SHORT", sl, tp, e["risk"], x)
    except Exception as ex:                 # e.g. a timeout after the entry was sent: the position may exist
        print(f"[NS5 {sym}] open error: {ex}")
        res = "no stop" if sym not in e["open"] else "opened"
    print(f"[NS5] {sym} SHORT signal px {px} SL {sl} TP {tp} -> {res}")
    if res == "no stop":                    # filled, stop refused, a market close was sent but its result is unknown
        ns5_naked(sym, px, sl, tp, x)
    return res


def ns5_naked(sym, px, sl, tp, x):
    """BingX can fill the entry and then refuse every further API order on the coin (code 109400). Never trust the emergency close: look at the
    position; while it is there keep it in the book WITHOUT a stop id, so ns5_guard retries stop / close every 20 s."""
    time.sleep(2)
    pos = _positions_map()
    q = (pos or {}).get((sym, "SHORT"), 0)
    if pos is not None and q <= 0:
        return
    qty = q or 0
    with NX_LOCK:
        NX["ns5"]["open"][sym] = {"symbol": sym, "side": "SHORT", "qty": qty, "entry": px, "sl": sl, "tp": tp, "sl_id": None, "tp_id": None,
                                  "tp_tries": 0, "lev": 5, "open_ts": time.time(), "gone": 0, "R": abs(sl - px), "naked": True, **x}
    nx_save()
    send_tg(f"🚨 NS5 {sym} SHORT এখনো খোলা, stop নেই। BingX অর্ডার আটকে রেখেছে। প্রতি ২০ সেকেন্ডে stop বসানো বা বন্ধ করার চেষ্টা চলছে।")


def ns5_guard():
    e = NX["ns5"]
    for sym, t in list(e["open"].items()):
        if not t.get("naked"):
            continue
        try:
            pos = _positions_map()
            if pos is None:
                continue
            q = pos.get((sym, "SHORT"), 0)
            if q <= 0:
                t["naked"] = False                  # closed: nx_manage books it as gone
                continue
            t["qty"] = q
            px = get_current_price(sym) or t["entry"]
            if px < t["sl"]:
                sid = place_sl_guarded(sym, "BUY", "SHORT", px_round(sym, t["sl"]), q)
                if sid:
                    t.update({"sl_id": sid, "naked": False})
                    nx_save()
                    send_tg(f"✅ NS5 {sym}: stop বসেছে @ {px_round(sym, t['sl'])}")
                    continue
            place_market_order(sym, "BUY", q, "SHORT")
        except Exception as ex:
            print(f"[NS5 GUARD {sym}] {ex}")


_ns5_prev_manage = nx_manage


def nx_manage():
    ns5_guard()
    _ns5_prev_manage()


# ============================================================================
# 2026-12-29 (Faisal, EXP030): no position without a stop in NS1 (n3), N2 (n5) and NS3 (n6b). Entries, exits and sizes unchanged.
# (1) entry filled but the stop refused / a timeout after the entry: look at the real position; while it is there keep it in the book without
#     a stop id and retry stop, else market close, every 20-30 s. (2) an exit is booked, and its stop cancelled, only after BingX shows the
#     position really closed; else the stop stays and the close is retried. NS5 keeps its own ns5_guard for (1) and shares (2).
# ============================================================================
SG_KEYS = ("n5", "n6b")


def _sg_before():
    for _ in range(3):
        m = _positions_map()
        if m is not None:
            return m
        time.sleep(0.5)
    return None


def _sg_book(name, sym, side, before, sure, book):
    """After a refused stop (sure=True) or an exception (sure=False). book(entry, qty) puts the trade in the engine's own book."""
    if (before or {}).get((sym, side), 0) > 0 or (before is None and not sure):
        send_tg(f"🚨 {name} {sym} {side}: এন্ট্রি অর্ডারের ফল জানা যায়নি, BingX-এ দেখে নিন।")
        return
    time.sleep(2)
    pos = _sg_before()
    q = (pos or {}).get((sym, side), 0)
    if q <= 0 and (pos is not None or not sure):
        return                                       # really closed / never opened
    entry = 0.0
    try:
        entry = next((float(p.get("avg") or 0) for p in get_open_positions()
                      if p["symbol"] == sym and str(p["pos_side"]).upper() == side), 0.0)
    except Exception as ex:
        print(f"[STOP GUARD {sym}] avg price: {ex}")
    book(entry, q)
    send_tg(f"🚨 {name} {sym} {side} এখনো খোলা, stop নেই। stop বসানো বা বন্ধ করার চেষ্টা বারবার চলছে।")


_sg_prev_nx_open = _nx_market_open


def _nx_market_open(e, sym, side, sl, tp, risk, extra=None, tp_qty_frac=1.0):
    if e.get("tag") not in SG_TAGS or not e.get("on"):
        return _sg_prev_nx_open(e, sym, side, sl, tp, risk, extra, tp_qty_frac)
    before = _sg_before()
    try:
        res = _sg_prev_nx_open(e, sym, side, sl, tp, risk, extra, tp_qty_frac)
        sure = True
    except Exception as ex:
        print(f"[STOP GUARD {e['name']} {sym}] open error: {ex}")
        res, sure = "error", False
    if (res == "no stop" or not sure) and sym not in e["open"]:
        def book(entry, q):
            px = entry or get_current_price(sym) or sl
            with NX_LOCK:
                e["open"][sym] = {"symbol": sym, "side": side, "qty": q, "entry": px, "sl": sl, "tp": tp, "sl_id": None, "tp_id": None,
                                  "tp_tries": 0, "lev": _nx_lev(e, sym, abs(sl - px) / px), "open_ts": time.time(), "gone": 0,
                                  "R": abs(sl - px), "sg_entry": True, **(extra or {})}
            nx_save()
        _sg_book(e["name"], sym, side, before, sure, book)
    return res


SG_TAGS = tuple(NX[k].get("tag") for k in SG_KEYS)
_sg_prev_n3_open = n3_open


def n3_open(sym, sig, bar_ts):
    if not N3.get("on"):
        return _sg_prev_n3_open(sym, sig, bar_ts)
    before = _sg_before()
    try:
        res = _sg_prev_n3_open(sym, sig, bar_ts)
        sure = True
    except Exception as ex:
        print(f"[STOP GUARD N3 {sym}] open error: {ex}")
        res, sure = "error", False
    if (res == "no stop" or not sure) and sym not in N3["open"]:
        r4, r1, _q24, bnote, pre = sig

        def book(entry, q):
            px = entry or get_current_price(sym) or pre
            with N3_LOCK:
                N3["open"][sym] = {"symbol": sym, "side": "SHORT", "qty": q, "entry": px, "sl": px * (1 + N3["stop_pct"]), "sl_id": None,
                                   "tp": pre if px > pre else px * 0.97, "tp_id": None, "tp_tries": 0, "lev": N3["lev"],
                                   "open_ts": time.time(), "bar_ts": int(bar_ts),
                                   "exit_due": (int(bar_ts) + (N3["hold_h"] + 1) * N3_BAR) / 1000.0,
                                   "r4": r4, "r1": r1, "bnote": bnote, "gone": 0, "sg_entry": True}
            n3_save()
        _sg_book("N3", sym, "SHORT", before, sure, book)
    return res


def _sg_guard(name, book, save):
    """Every trade in the book without a stop id: retry the stop. Refused: market close (at once after a failed entry, after 3 rounds else)."""
    todo = [(s, t) for s, t in list(book.items()) if not t.get("sl_id")]
    if not todo:
        return
    pos = _positions_map()
    if pos is None:
        return
    for sym, t in todo:
        try:
            side = t["side"]
            q = pos.get((sym, side), 0)
            if q <= 0:
                continue                             # the manage loop books it as gone
            d = 1 if side == "LONG" else -1
            cs = "SELL" if d == 1 else "BUY"
            t["qty"] = q
            px = get_current_price(sym) or t["entry"]
            beyond = d * (px - t["sl"]) <= 0
            if not beyond:
                sid = get_open_orders_for(sym)[0] or place_sl_guarded(sym, cs, side, px_round(sym, t["sl"]), q)
                if sid:
                    t.update({"sl_id": sid, "tp_tries": 0, "sg_n": 0})
                    save()
                    send_tg(f"✅ {name} {sym}: stop বসেছে @ {px_round(sym, t['sl'])}")
                    continue
            t["sg_n"] = t.get("sg_n", 0) + 1
            if beyond or t.get("sg_entry") or t["sg_n"] >= 3:
                print(f"[STOP GUARD {name} {sym}] stop refused, market close {q}: {place_market_order(sym, cs, q, side)}")
        except Exception as ex:
            print(f"[STOP GUARD {name} {sym}] {ex}")


_sg_prev_nx_manage = nx_manage
_sg_prev_n3_manage = n3_manage


def nx_manage():
    for k in SG_KEYS:
        _sg_guard(NX[k]["name"], NX[k]["open"], nx_save)
    _sg_prev_nx_manage()


def n3_manage():
    _sg_guard("N3", N3["open"], n3_save)
    _sg_prev_n3_manage()


def _sg_closed(name, sym, t, reason, pos, save):
    """Close at market and check it. True = the position is gone and the trade can be booked."""
    side = t["side"]
    pos = pos or _positions_map()
    if pos is not None:
        left = pos.get((sym, side), 0)
        if left <= 0:
            return True
        qty = min(t["qty"], left) if name == "N3" and t["qty"] > 0 else left
        try:
            place_market_order(sym, "SELL" if side == "LONG" else "BUY", qty, side)
        except Exception as ex:
            print(f"[STOP GUARD {name} {sym}] close error: {ex}")
        for _ in range(3):
            time.sleep(1)
            now_ = _positions_map()
            if now_ is not None and now_.get((sym, side), 0) <= left - 0.5 * qty:
                return True
    t["exit_due"] = min(t.get("exit_due") or time.time(), time.time())     # retried on the next round
    if not t.get("sg_exit"):
        t["sg_exit"] = reason
        save()
        send_tg(f"🚨 {name} {sym} {side}: বন্ধ করার অর্ডার কাজ করেনি। stop আগের জায়গায় আছে, আবার চেষ্টা চলছে।")
    return False


_sg_prev_nx_finalize = nx_finalize
_sg_prev_n3_finalize = n3_finalize


def nx_finalize(e, sym, t, reason, pos=None):
    if reason != "gone" and not _sg_closed(e["name"], sym, t, reason, pos, nx_save):
        return
    _sg_prev_nx_finalize(e, sym, t, t.get("sg_exit") or reason, {(sym, t["side"]): 0})


def n3_finalize(sym, t, reason, pos=None):
    if reason != "gone" and not _sg_closed("N3", sym, t, reason, pos, n3_save):
        return
    _sg_prev_n3_finalize(sym, t, t.get("sg_exit") or reason, {(sym, "SHORT"): 0})


# ============================================================================
# 2027-01-02 (Faisal, EXP037: "n3 & n2 code lilhe live kore dau")  New N2 (engine n5) and new NS3 (engine n6b). $2 at the stop each.
# Both are scanned every hour, before the other engines. Rule pages: nseries-check/n2-live-spec.md and ns3-live-spec.md.
# N2: 4h bars rebuilt every hour from the 1h bars (counted back from the bar that just closed), box 30 bars, trap and break as before, coin volume
#     >= $200k a day, over-EMA50 share < 20% or > 80%, under-EMA800 share < 45% (long) / 55-92% (short), at least 2 coins and 1.5% of the liquid
#     coins break the same way in the same hour, one signal per coin and side in 24 h, BTC (or ETH) moving the same way over 4 h and 24 h, longs only
#     with BTC over +5% in 72 h. Stop 0.4 x the old distance, target 5 x the stop, 240 h, 8 open per side.
# NS3: SHORT when a top-220 coin closes under its 168 h box (box <= 20%) while it paid funding over 72 h and BTC is under -1% over 4 h and 24 h and
#     not over +3% in 7 days. Stop 0.6 box, target 2 boxes, 336 h, 8 h pause per coin, 20 open, all closed when BTC is over +3% in 7 days.
# New shorts of both stop while yesterday's BTC close is more than 28% under its 200-day mean, or while BTC is restless and the coins are washed out.
# Shared: N2 first, then NS3, coin names in order, at most 5 new per hour and side. Missing data = no new trade that hour.
# Trades opened by the old rules keep their own stop, target and time; they count in the limits.
# ============================================================================
from bisect import bisect_left as _bisect_left

N23_VER = 2                      # marks trades opened by these rules
N23_PER_HOUR = 5                 # new trades per hour and side, both engines together
N23_LATE_MIN = 15                # an hour that is scanned later than this only updates the pauses, no orders
N23_MIN_BUMP = 1.5               # BingX minimum order may raise the risk to 1.5 x $2, not more
N23_BTC_H = 4900                 # hours of BTC kept (200 days + today)
N23_RQ, N23_WASH, N23_D200 = 1.25, 0.40, -0.28
N2_MIN_QV, N2_BOX, N2_BARS, N2_LOOK = 2e5, 30, 220, 200
N2_SL_X, N2_TP_X, N2_HOLD_H, N2_SIDE_CAP, N2_COOL_H = 0.4, 5.0, 240, 8, 24
NS3_TOP, NS3_BOX, NS3_BOX_MAX = 220, 168, 0.20
NS3_SL_X, NS3_TP_X, NS3_HOLD_H, NS3_CAP, NS3_COOL_H = 0.6, 2.0, 336, 20, 8
NS3_BTC7_OFF = 0.03
NX["n5"].update({"risk": 2.0, "max_concurrent": 2 * N2_SIDE_CAP, "cool": {}, "watch": {}})
NX["n6b"].update({"risk": 2.0, "max_concurrent": NS3_CAP, "cool": {}})
_N23 = {"btc": {}, "uni": {}, "fund": {}, "seed": {}}


def _n23_when(h_):
    return datetime.fromtimestamp((h_ + NX_H1) / 1000, timezone.utc).strftime('%m-%d %H:%M')


def _n23_pct(x, dec=1):
    return "n/a" if x is None else f"{x * 100:+.{dec}f}%"


# ---- BTC / ETH
def n23_btc_load(hour_ts):
    """BTC 1h closes up to the bar that opened at hour_ts, 200+ days kept in memory."""
    b = _N23["btc"]
    try:
        if b and hour_ts > max(b):
            gap = (hour_ts - max(b)) // NX_H1
            rows = _nx_bars("BTC-USDT", "1h", min(1440, gap + 3), NX_H1)
            if rows and rows[0][0] > max(b) + NX_H1:
                b.clear()                                     # a hole: load everything again below
            for x in rows:
                b[x[0]] = x[4]
        if not b or (max(b) - min(b)) // NX_H1 < N23_BTC_H:
            end = min(b) - 1 if b else None
            for _ in range(6):
                rows = _nx_bars("BTC-USDT", "1h", 1000, NX_H1, end_time=end)
                rows = [x for x in rows if x[0] not in b]
                if not rows:
                    break
                for x in rows:
                    b[x[0]] = x[4]
                if (max(b) - min(b)) // NX_H1 >= N23_BTC_H:
                    break
                end = min(b) - 1
                time.sleep(N_REQ_PAUSE)
        for t in [t for t in b if t < hour_ts - (N23_BTC_H + 1400) * NX_H1]:
            b.pop(t, None)
    except Exception as ex:
        print(f"[N2/NS3 BTC] {ex}")
    return hour_ts in b


def n23_btc_state(h_):
    """BTC 4h / 24h / 72h / 7d moves, distance of yesterday's close from the 200-day mean and restlessness at the close of bar h_.
    Returns (dict, None) or (None, why it is not usable)."""
    b = _N23["btc"]
    if h_ not in b:
        return None, "BTC candle of this hour missing"
    need, c, last, miss = 2160 + 336, [], None, 0
    for t in range(h_ - (need - 1) * NX_H1, h_ + 1, NX_H1):
        x = b.get(t)
        if x is None:
            miss += 1
            x = last
        if x is None or miss > 24:
            return None, "BTC 1h history incomplete"
        c.append(x)
        last = x
    r = [math.log(c[i] / c[i - 1]) for i in range(1, len(c))]
    sd, s1, s2 = [], 0.0, 0.0
    for i, x in enumerate(r):
        s1 += x
        s2 += x * x
        if i >= 336:
            s1 -= r[i - 336]
            s2 -= r[i - 336] ** 2
        if i >= 335:
            sd.append(math.sqrt(max(s2 - s1 * s1 / 336.0, 0.0) / 335.0))
    med = _stats.median(sd)
    day = h_ // 86400000
    dc = []
    for d in range(day - 200, day):
        x = next((b[d * 86400000 + k * NX_H1] for k in range(23, -1, -1) if d * 86400000 + k * NX_H1 in b), None)
        if x is not None:
            dc.append((d, x))
    if len(dc) < 195 or dc[-1][0] != day - 1:
        return None, "BTC 200-day history incomplete"
    return {"b4": c[-1] / c[-5] - 1, "b24": c[-1] / c[-25] - 1, "b72": c[-1] / c[-73] - 1, "b168": c[-1] / c[-169] - 1,
            "rq": sd[-1] / med if med > 0 else 9.9, "d200": dc[-1][1] / (sum(x for _d, x in dc) / len(dc)) - 1}, None


def n23_eth(h_):
    d = NXC.get("ETH-USDT")
    i, j, k = [None if d is None else _n23_idx(d, x) for x in (h_, h_ - 4 * NX_H1, h_ - 24 * NX_H1)]
    if None in (i, j, k):
        return None
    c = d["c"]
    return c[i] / c[j] - 1, c[i] / c[k] - 1


# ---- coins at one hour (works for past hours too, so a restart can rebuild the pauses from the candles)
def _n23_idx(d, h_):
    """position of the bar that opened at h_, None if the coin has none"""
    T = d["t"]
    if not T or h_ > T[-1] or h_ < T[0]:
        return None
    k = len(T) - 1 - int((T[-1] - h_) // NX_H1)
    if 0 <= k and T[k] == h_:
        return k
    k = _bisect_left(T, h_)
    return k if k < len(T) and T[k] == h_ else None


def _n23_coins(h_):
    """[(coin, its bars, position)] of the crypto coins with a bar at h_ and $200k+ in the last 24 h"""
    out = []
    for sym, d in list(NXC.items()):
        if sym.replace("-USDT", "") in NS5_NOT_CRYPTO or _coin_base(sym) == "BTC":
            continue
        i = _n23_idx(d, h_)
        if i is not None and sum(d["qv"][_bisect_left(d["t"], h_ - 23 * NX_H1):i + 1]) >= 2e5:
            out.append((sym, d, i))
    return sorted(out, key=lambda x: x[0])


def _n23_seed_use(sym, d):
    """(EMA800 correction at the first cached bar, number of older bars). BingX gives 1,000 candles a call, so an EMA800 that starts at the first of
    them is still 8% off; the tests used the whole history. The older candles come from n23_seed_step."""
    if "fix" not in d and len(d["t"]) == d["n"] and d["t"]:
        s = _N23["seed"].get(sym)
        old = [x for x in s[0] if x[0] < d["t"][0]] if s else []
        if old and d["t"][0] - old[-1][0] <= 24 * NX_H1:
            d["fix"] = (1 - 2.0 / 801) * (old[-1][1] - d["c"][0])
            d["older"] = s[1] - (len(s[0]) - len(old))
        elif s and not s[0] and (len(d["t"]) < 990 or s[2] >= 12):
            d["fix"], d["older"] = 0.0, 0                     # a new coin: nothing older exists
        if "fix" in d:
            _N23["seed"].pop(sym, None)
    return d.get("fix", 0.0), d.get("older", 0)


def n23_seed_step():
    """Loads up to 2,000 older 1h candles for every coin that has none yet (background, once per coin after a start). Returns how many were loaded."""
    want = {}
    if NXC:
        for sym, d in list(NXC.items()):
            if "fix" not in d and d["t"] and len(d["t"]) == d["n"]:
                _n23_seed_use(sym, d)
                if "fix" not in d:
                    want[sym] = d["t"][0] - 1
    else:                                                     # before the first hour: the cache will start about 1,000 h back
        end = (int(time.time() * 1000) // NX_H1 - 900) * NX_H1
        for sym, t in _ticker_map().items():
            if _clean_symbol(sym) and _coin_base(sym) != "BTC" and float(t.get("quoteVolume", 0) or 0) >= 2e5 and sym not in _N23["seed"]:
                want[sym] = end
    n = 0
    for sym in sorted(want):
        while api_backoff_active() or time.time() % 3600 < 240:    # the first 4 minutes of the hour belong to the scans
            time.sleep(20)
        try:
            p1 = _nx_bars(sym, "1h", 1000, NX_H1, end_time=want[sym])
            time.sleep(N_REQ_PAUSE)
            p0 = _nx_bars(sym, "1h", 1000, NX_H1, end_time=p1[0][0] - 1) if len(p1) >= 990 else []
            time.sleep(N_REQ_PAUSE)
            rows = [x for x in p0 + p1 if x[0] <= want[sym]]
            em = _nx_ema([x[4] for x in rows], 800)
            _N23["seed"][sym] = ([(x[0], y) for x, y in zip(rows, em)][-200:], len(rows), (_N23["seed"].get(sym) or (0, 0, 0))[2] + 1)
            n += 1
        except Exception as ex:
            print(f"[N2 SEED {sym}] {ex}")
    return n


def n23_seed_loop():
    time.sleep(60)
    while True:
        try:
            n = n23_seed_step()
            if n:
                print(f"[N2/NS3] older candles loaded for {n} coins (EMA800 as in the tests)")
        except Exception as ex:
            print(f"[N2 SEED] {ex}")
        time.sleep(300)


def n23_breadth(h_):
    """(share under EMA800, share over EMA50, liquid coins) for N2; shares are None under 20 coins"""
    liq, below, above = [], 0, 0
    a = 2.0 / 801
    for sym, d, i in _n23_coins(h_):
        last = len(d["t"]) - 1
        fix, older = _n23_seed_use(sym, d)
        seen = d["n"] - (last - i) + older                    # 1h bars this coin has up to this hour
        if seen < 200 or sum(d["qv"][_bisect_left(d["t"], h_ - 168 * NX_H1):i]) / 7.0 < N2_MIN_QV:
            continue
        liq.append((sym, d, i))
        c = d["c"]
        if seen >= 800:
            e = d["ema"]
            for k in range(last, i, -1):                     # walk the stored EMA back to this bar
                e = (e - a * c[k]) / (1 - a)
            below += c[i] < e + fix * (1 - a) ** (d["n"] - 1 - (last - i))
        cs = c[max(0, i - 599):i + 1]
        e50 = cs[0]
        for x in cs[1:]:
            e50 += (x - e50) * 2.0 / 51
        above += c[i] > e50
    n = len(liq)
    return (below / n, above / n, liq) if n >= 20 else (None, None, liq)


def n23_universe(h_):
    """(share of the 220 most traded coins that close under their own 168 h low, [(coin, close, box height)] of those coins)"""
    if h_ in _N23["uni"]:
        return _N23["uni"][h_]
    rows = []
    for sym, d, i in _n23_coins(h_):
        j = _bisect_left(d["t"], h_ - NS3_BOX * NX_H1)
        q = sum(d["qv"][j:i])
        if q > 0:
            rows.append((-q, sym, d, i, j))
    rows = sorted(rows, key=lambda x: x[:2])[:NS3_TOP]
    low = []
    for _q, sym, d, i, j in rows:
        if i - j == NS3_BOX:
            lo = min(d["l"][j:i])
            if lo > 0 and d["c"][i] < lo:
                low.append((sym, d["c"][i], max(d["h"][j:i]) / lo - 1))
    res = (len(low) / len(rows) if len(rows) >= 50 else None, sorted(low))
    _N23["uni"][h_] = res
    for t in [t for t in _N23["uni"] if t < h_ - 80 * NX_H1]:
        _N23["uni"].pop(t, None)
    return res


def n23_wash(h_):
    """highest washed-out share of the last 24 hours, None if an hour is unknown"""
    x = [n23_universe(h_ - k * NX_H1)[0] for k in range(23, -1, -1)]
    return None if None in x else max(x)


def n23_short_block(st, wash):
    """reason why both engines take no new short now, else None"""
    if st["d200"] < N23_D200:
        return f"BTC {_n23_pct(st['d200'])} from its 200-day mean (limit {N23_D200 * 100:.0f}%)"
    if st["rq"] > N23_RQ:
        if wash is None:
            return "washed-out share unknown while BTC is restless"
        if wash >= N23_WASH:
            return f"BTC restless ({st['rq']:.2f}x) and {wash * 100:.0f}% of the coins washed out"
    return None


# ---- N2
def _n23_bars4(d, i, h_):
    """highs, lows, closes of the last 220 4h bars that end with the 1h bar h_; None where candles are missing"""
    T, H, L, C = d["t"], d["h"], d["l"], d["c"]
    n = 4 * N2_BARS
    if i >= n - 1 and T[i - n + 1] == h_ - (n - 1) * NX_H1:
        a = i - n + 1
        return ([max(H[k:k + 4]) for k in range(a, i + 1, 4)], [min(L[k:k + 4]) for k in range(a, i + 1, 4)], C[a + 3:i + 1:4], True)
    hh, ll, cc = [None] * N2_BARS, [None] * N2_BARS, [None] * N2_BARS
    for k in range(i, -1, -1):
        back = int((h_ - T[k]) // NX_H1)
        if back >= n:
            break
        g = N2_BARS - 1 - back // 4
        hh[g] = H[k] if hh[g] is None else max(hh[g], H[k])
        ll[g] = L[k] if ll[g] is None else min(ll[g], L[k])
        if back % 4 == 0:
            cc[g] = C[k]
    a = next((g for g in range(N2_BARS) if hh[g] is not None), N2_BARS)
    hh, ll, cc = hh[a:], ll[a:], cc[a:]
    return hh, ll, cc, None not in hh and None not in cc


def n23_trap(hh, ll, cc, full=True):
    """N2 setup whose break is the LAST 4h bar: (side, old stop distance / close, box height / close) or None."""
    n, N = len(cc), N2_BOX
    if n < N + 3 or cc[-1] is None:
        return None
    i = max(N + 1, n - 1 - N2_LOOK)
    while i < n - 1:
        if not full and (cc[i] is None or cc[i - 1] is None or None in hh[i - N:i]):
            i += 1
            continue
        top, bot = max(hh[i - N:i]), min(ll[i - N:i])
        side = (1 if cc[i] < bot else -1 if cc[i] > top else 0) if bot <= cc[i - 1] <= top else 0
        e_ = None
        if side:
            for j in range(i + 1, min(i + N + 1, n)):
                if cc[j] is not None and ((side == 1 and cc[j] > top) or (side == -1 and cc[j] < bot)):
                    e_ = j
                    break
        if e_ is None:
            i += 1
            continue
        if e_ == n - 1:
            atr = None
            for k in range(n):
                if hh[k] is None:
                    continue
                pc = cc[k - 1] if k else None
                tr = hh[k] - ll[k] if pc is None else max(hh[k] - ll[k], abs(hh[k] - pc), abs(ll[k] - pc))
                atr = tr if atr is None else (atr * 13 + tr) / 14.0
            ext = min(x for x in ll[i:] if x is not None) if side == 1 else max(x for x in hh[i:] if x is not None)
            c = cc[-1]
            return side, (c - (ext - side * atr)) * side / c, (top - bot) / c
        i = e_ + 1
    return None


def n23_n2_hour(h_, steps=None):
    """N2 signals of hour h_ that pass breadth, crowd and the 24 h pause: [(coin, side, old stop distance, close)]. Updates pause and memory."""
    e = NX["n5"]
    k = steps if steps is not None else {}
    br, ab, liq = n23_breadth(h_)
    k.update({"liquid coins": len(liq), "br": br, "ab": ab, "breaks": 0, "crowd ok": 0, "size ok": 0, "24h pause ok": 0})
    side = next((s for s in (1, -1) if nx_n5_gate(s, br, ab)), 0)
    if not side:
        return []
    ev = []
    for sym, d, i in liq:
        s = n23_trap(*_n23_bars4(d, i, h_))
        if s and s[0] == side and s[1] > 0:
            ev.append((sym, s[1], s[2], d["c"][i]))
    k["breaks"] = len(ev)
    if len(ev) < 2 or len(ev) < 0.015 * len(liq):
        return []
    k["crowd ok"] = len(ev)
    cool, mem, out = dict(e["cool"]), dict((e["watch"] or {}).get("ev") or {}), []
    for sym, r0, box, c in ev:
        if box > N5_BOX_MAX or 1.0 / r0 > N5_NOTIONAL_X:
            continue
        k["size ok"] += 1
        key = f"{sym}|{side}"
        mem[key] = [x for x in mem.get(key, []) if h_ - 12 * NX_H1 <= x[0] < h_] + [[h_, r0]]
        last = cool.get(key)
        if last is not None and last != h_ and h_ - last <= N2_COOL_H * NX_H1:
            continue
        cool[key] = h_
        k["24h pause ok"] += 1
        out.append((sym, side, _stats.median([x[1] for x in mem[key]]), c))
    with NX_LOCK:
        e["cool"] = {s: t for s, t in cool.items() if t > h_ - 48 * NX_H1}
        e["watch"] = {**(e["watch"] or {}), "ev": {s: x for s, x in mem.items() if x and x[-1][0] > h_ - 13 * NX_H1}}
    return out


def n23_n2_filter(side, st, eth, block):
    """reason why an N2 signal is not traded, else None"""
    push = (side * st["b4"] > 0.005 and side * st["b24"] > 0.01) or (eth is not None and side * eth[0] > 0.0075 and side * eth[1] > 0.015)
    if eth is None:
        return "ETH candles missing"
    if not push:
        return (f"no push: BTC {_n23_pct(st['b4'])} / {_n23_pct(st['b24'])}, ETH {_n23_pct(eth[0])} / {_n23_pct(eth[1])} over 4h / 24h")
    if side == 1:
        return None if st["b72"] > 0.05 else f"long needs BTC over +5% in 72 h (now {_n23_pct(st['b72'])})"
    return block


# ---- NS3
def n23_funding72(sym, h_):
    """Sum of the funding settled in the 72 hours up to the open of the signal bar h_. None = unreadable."""
    hit = _N23["fund"].get(sym)
    if not hit or hit[0] < h_ + NX_H1:
        for n_ in range(2):
            try:
                d = _ns5_rows(BASE_URL + "/openApi/swap/v2/quote/fundingRate", {"symbol": sym, "limit": 100}).get("data") or []
                hit = (time.time() * 1000, [(int(x["fundingTime"]) + 60000, float(x["fundingRate"])) for x in d])
                if d:
                    break
            except Exception as ex:
                print(f"[NS3 {sym}] funding: {ex}")
                hit = None
            time.sleep(0.5)
        if not hit:
            return None
        _N23["fund"][sym] = hit
    rows = sorted(((t - h_) // NX_H1, r) for t, r in hit[1])
    if not any(-9 <= x <= 0 for x, _r in rows) or (len(rows) >= 100 and rows[0][0] > -71):
        return None
    return sum(r for x, r in rows if -71 <= x <= 0)


def n23_ns3_market(st, block):
    """reason why NS3 opens nothing now, else None"""
    if not (st["b4"] < -0.01 and st["b24"] < -0.01):
        return f"BTC {_n23_pct(st['b4'])} / {_n23_pct(st['b24'])} over 4h / 24h (both need under -1%)"
    if st["b168"] > NS3_BTC7_OFF:
        return f"BTC {_n23_pct(st['b168'])} in 7 days (limit +3%)"
    return block


def n23_ns3_hour(h_, steps=None):
    """NS3 signals of hour h_ that pass everything and the 8 h pause: [(coin, close, box height)]. Call only when the market rules are met."""
    e = NX["n6b"]
    k = steps if steps is not None else {}
    share, low = n23_universe(h_)
    if share is None:
        low = []                                              # under 50 coins with candles: no signal
        why("N6B", "ALL", "no scan: too few coins with candles this hour")
    k.update({"closed under the 168h box": len(low), "box <= 20%": 0, "funding ok": 0, "8h pause ok": 0})
    cool, out = dict(e["cool"]), []
    for sym, c, ht in low:
        if ht > NS3_BOX_MAX:
            continue
        k["box <= 20%"] += 1
        f = n23_funding72(sym, h_)
        if f is None:
            why("N6B", sym, "signal skipped: funding history unreadable")
            continue
        if not f > 0:
            continue
        k["funding ok"] += 1
        last = cool.get(sym)
        if last is not None and last != h_ and h_ - last < NS3_COOL_H * NX_H1:
            continue
        cool[sym] = h_
        k["8h pause ok"] += 1
        out.append((sym, c, max(ht, 0.01)))
    with NX_LOCK:
        e["cool"] = {s: t for s, t in cool.items() if t > h_ - 48 * NX_H1}
    return out


# ---- orders
def _n23_try(e, sym, d, sl, tp, plan, hold_h, hour_ts):
    """One order. plan = planned stop distance in price. Returns 'opened' or the reason it was not."""
    tr = NX["n5"]["watch"].get("try") or {}
    if tr.get("h") != hour_ts:
        tr = {"h": hour_ts, "k": [], "n": {"1": 0, "-1": 0}}
    key = f"{e['name']}|{sym}"
    if key in tr["k"]:
        return "already handled this hour"
    side = "LONG" if d == 1 else "SHORT"
    if not e["on"]:
        return f"{e['name']} is OFF"
    if tr["n"][str(d)] >= N23_PER_HOUR:
        return f"{N23_PER_HOUR} new {side}s this hour already"
    if e["name"] == "N5" and sum(1 for t in e["open"].values() if t["side"] == side) >= N2_SIDE_CAP:
        return f"{N2_SIDE_CAP} {side}s open already"
    if e["name"] == "N6B" and len(e["open"]) >= NS3_CAP:
        return f"{NS3_CAP} open already"
    if sym in all_open_symbols():
        return "coin already in a trade"
    px = get_current_price(sym)
    if not px:
        return "no current price from BingX"
    dist = d * (px - sl)
    if dist <= 0:
        return "price already beyond the stop"
    risk = e["risk"] * min(1.0, dist / plan)              # never more than $2 at the stop, never a bigger position than planned
    _load_price_prec()
    mq = float(symbol_min_qty.get(sym, 0) or 0)
    if mq * max(dist, plan) > N23_MIN_BUMP * e["risk"]:
        return f"BingX minimum order would risk ${mq * max(dist, plan):.2f}"
    need = max(nx_risk(risk, e.get("risk_pct")) / dist, mq) * px / _nx_lev(e, sym, dist / px)
    room = nx_cap() - float(e.get("reserve", 0)) - nx_margin_used()
    free = get_available_margin()
    if need > room or (free is not None and free < need * 1.15):      # same checks as _nx_gate, but without a Telegram line per signal
        return f"account full (needs ${need:.1f} margin, room ${room:.1f}, free {'n/a' if free is None else f'${free:.1f}'})"
    pos = _positions_map()
    if pos is None:
        return "positions unreadable"
    if any(s_ == sym for s_, _p in pos):
        return "coin already held on BingX"
    tr = {"h": hour_ts, "k": tr["k"] + [key], "n": dict(tr["n"])}
    with NX_LOCK:
        NX["n5"]["watch"] = {**NX["n5"]["watch"], "try": tr}
    res = _nx_market_open(e, sym, side, sl, tp, risk, {"exit_due": (hour_ts + NX_H1) / 1000.0 + hold_h * 3600, "bar_ts": hour_ts, "ver": N23_VER})
    if res in ("opened", "no stop", "error") or sym in e["open"]:      # an entry that was sent uses a place, also when its stop was refused
        tr["n"][str(d)] += 1
        nx_save()
    return res


def n23_btc7_exit(st):
    """NS3: BTC over +3% in 7 days closes every trade of the new rules (live and its paper copy). Old trades are left alone."""
    if st["b168"] <= NS3_BTC7_OFF:
        return
    e = NX["n6b"]
    pos = None
    for sym, t in list(e["open"].items()):
        if t.get("ver") == N23_VER:
            pos = pos if pos is not None else (_positions_map() or {})
            nx_finalize(e, sym, t, f"BTC ৭ দিনে {st['b168'] * 100:+.1f}%, NS3 বন্ধ", pos)
    for sym, t in list(NP["open"].items()):
        if t.get("eng") == "N6B" and (t.get("exit_due") or 0) - t["open_ts"] > 200 * 3600:
            px = get_current_price(sym)
            if px:
                _np_close(sym, t, px, "btc-7d")
                np_save()


def n23_catch_up(hour_ts):
    """After a start: rebuild the pauses of the hours nobody scanned (36 h for N2, 16 h for NS3) from the candles."""
    last = (NX["n5"]["watch"] or {}).get("h") or 0
    for h_ in range(max(last + NX_H1, hour_ts - 36 * NX_H1), hour_ts, NX_H1):
        n23_n2_hour(h_)
        st, _w = n23_btc_state(h_)
        if h_ >= hour_ts - 16 * NX_H1 and st and n23_ns3_market(st, n23_short_block(st, n23_wash(h_))) is None:
            n23_ns3_hour(h_)
        with NX_LOCK:
            NX["n5"]["watch"] = {**NX["n5"]["watch"], "h": h_}


def n23_scan(hour_ts):
    """Hourly scan of N2 and NS3, called by nx_loop right after the BTC guard."""
    e2, e3 = NX["n5"], NX["n6b"]
    when, t0 = _n23_when(hour_ts), time.time()
    n23_btc_load(hour_ts)
    st, bad = n23_btc_state(hour_ts)
    if st:
        n23_btc7_exit(st)
    try:
        n23_catch_up(hour_ts)
    except Exception as ex:
        print(f"[N2/NS3 CATCH UP] {ex}")
    wash = n23_wash(hour_ts)
    block = n23_short_block(st, wash) if st else bad
    late = (time.time() * 1000 - hour_ts - NX_H1) / 60000.0
    stop = f"scan {late:.0f} min after the hour" if late > N23_LATE_MIN else None
    if st:
        mk = (f"BTC 4h {_n23_pct(st['b4'])} 24h {_n23_pct(st['b24'])} 72h {_n23_pct(st['b72'])} 7d {_n23_pct(st['b168'])}, 200-day {_n23_pct(st['d200'])}, "
              f"restless {st['rq']:.2f}x, washed out {'n/a' if wash is None else f'{wash * 100:.0f}%'}")
    else:
        mk = bad
    print(f"[N2/NS3] hour {when} UTC: {mk} | new shorts {'BLOCKED: ' + str(block) if block else 'allowed'}" + (f" | no orders: {stop}" if stop else ""))
    # N2
    k, n_open, note = {}, 0, ""
    try:
        sig = n23_n2_hour(hour_ts, k)
        eth = n23_eth(hour_ts)
        br, ab = k["br"], k["ab"]
        note = (f"under EMA800 {'n/a' if br is None else f'{br * 100:.0f}%'}, over EMA50 {'n/a' if ab is None else f'{ab * 100:.0f}%'} "
                f"of {k['liquid coins']} liquid alts")
        if not (nx_n5_gate(1, br, ab) or nx_n5_gate(-1, br, ab)):
            note += ", gate closed"
        for sym, d, r0, c in sig:
            r = N2_SL_X * r0
            px = get_current_price(sym) if not stop else 0
            res = stop or bad or n23_n2_filter(d, st, eth, block)
            if not res and not px:
                res = "no current price from BingX"
            if not res and abs(px / c - 1) > 0.25 * r0:
                res = "price moved more than a quarter of the old stop since the signal"
            if not res:
                res = _n23_try(e2, sym, d, px * (1 - d * r), max(px * (1 + d * r * N2_TP_X), px * 0.05), px * r, N2_HOLD_H, hour_ts)
            n_open += res == "opened"
            print(f"[N5] {when} {sym} {'LONG' if d == 1 else 'SHORT'} close {c} stop {r * 100:.2f}% target {r * N2_TP_X * 100:.2f}% -> {res}")
            if res != "opened":
                why("N5", sym, f"signal not opened: {res}")
    except Exception as ex:
        print(f"[N2 SCAN] {ex}")
        note += f" ERROR {ex}"
    why_funnel("N5", hour_ts, [(a, b_) for a, b_ in k.items() if a not in ("br", "ab")] + [("opened", n_open)], note)
    e2["last_note"] = f"{when} UTC: {note}, {n_open} opened"
    # NS3
    k, n_open = {}, 0
    note = bad or n23_ns3_market(st, block) or ""
    try:
        if not note:
            for sym, c, ht in n23_ns3_hour(hour_ts, k):
                sl, tp = c * (1 + NS3_SL_X * ht), c * max(1 - NS3_TP_X * ht, 0.05)
                res = stop or _n23_try(e3, sym, -1, sl, tp, sl - c, NS3_HOLD_H, hour_ts)
                n_open += res == "opened"
                print(f"[N6B] {when} {sym} SHORT close {c} box {ht * 100:.1f}% stop {sl:.8g} target {tp:.8g} -> {res}")
                if res != "opened":
                    why("N6B", sym, f"signal not opened: {res}")
    except Exception as ex:
        print(f"[NS3 SCAN] {ex}")
        note += f" ERROR {ex}"
    why_funnel("N6B", hour_ts, list(k.items()) + [("opened", n_open)], ("NO SCAN - " + note) if note else "market rules met")
    e3["last_note"] = f"{when} UTC: {note or 'market rules met'}, {n_open} opened"
    with NX_LOCK:
        e2["watch"] = {**e2["watch"], "h": hour_ts}
    nx_save()
    print(f"[N2/NS3] hour {when} UTC done in {time.time() - t0:.0f}s, open N2 {len(e2['open'])} (new rules {sum(1 for t in e2['open'].values() if t.get('ver') == N23_VER)}), "
          f"NS3 {len(e3['open'])} (new rules {sum(1 for t in e3['open'].values() if t.get('ver') == N23_VER)})")


print(f"[N2/NS3] new rules 2027-01-02: ${NX['n5']['risk']:.0f} / ${NX['n6b']['risk']:.0f} at the stop, N2 box {N2_BOX} stop x{N2_SL_X} target {N2_TP_X:.0f} {N2_HOLD_H}h {N2_SIDE_CAP} a side, "
      f"NS3 box {NS3_BOX}h <= {NS3_BOX_MAX * 100:.0f}% stop {NS3_SL_X} target {NS3_TP_X:.0f} {NS3_HOLD_H}h {NS3_CAP} open, {N23_PER_HOUR} new an hour a side")


if __name__ == "__main__":
    try:
        _signal.signal(_signal.SIGTERM, _on_sigterm)
    except Exception as _e:
        print(f"[SHUTDOWN] SIGTERM handler not set: {_e}")
    # 2026-10-11: restore N1/N2 + paper state BEFORE anything adopts or cancels orders
    try:
        n_load()
    except Exception as e:
        print(f"[STARTUP N LOAD] {e}")
    try:
        n2x_load()
    except Exception as e:
        print(f"[STARTUP N2 LOAD] {e}")
    try:
        n2z_load()
    except Exception as e:
        print(f"[STARTUP N2Z LOAD] {e}")
    try:
        n3_load()
    except Exception as e:
        print(f"[STARTUP N3 LOAD] {e}")
    try:
        n4_load()
    except Exception as e:
        print(f"[STARTUP N4 LOAD] {e}")
    try:
        nx_load()
    except Exception as e:
        print(f"[STARTUP NX LOAD] {e}")
    why_load()
    try:
        paper_load()
    except Exception as e:
        print(f"[STARTUP PAPER LOAD] {e}")
    try:
        switch_boot()                   # 2026-12-25: /stop survives a restart
    except Exception as e:
        print(f"[SWITCH BOOT] {e}")
    _threading.Thread(target=startup_channels_report, daemon=True).start()
    _threading.Thread(target=slotmap_startup_report, daemon=True).start()
    _threading.Thread(target=breadth_refresh_loop, daemon=True).start()   # 2026-10-07 long-gate deadlock fix
    _threading.Thread(target=s1_route_loop, daemon=True).start()          # 2026-10-07 Binance ratio via Supabase
    # Re-adopt anything already open on BingX BEFORE the engines start (N1/N2 coins are
    # skipped - they are already in their own books).
    try:
        get_futures_symbols()
        adopt_positions_on_start()
    except Exception as e:
        print(f"[STARTUP ADOPT ERROR] {e}")
    try:
        cleanup_orphan_entry_orders()
    except Exception as e:
        print(f"[STARTUP ORPHAN CLEANUP] {e}")
    try:
        n_startup_verify()
        n2x_startup_verify()
        n2z_startup_verify()
    except Exception as e:
        print(f"[STARTUP N VERIFY] {e}")
    try:
        n3_startup_verify()
    except Exception as e:
        print(f"[STARTUP N3 VERIFY] {e}")
    try:
        n4_startup_verify()
    except Exception as e:
        print(f"[STARTUP N4 VERIFY] {e}")
    try:
        nx_startup_verify()
    except Exception as e:
        print(f"[STARTUP NX VERIFY] {e}")

    Thread(target=rev2_loop,                daemon=True).start()
    Thread(target=trailing_loop,            daemon=True).start()   # also runs the daily/weekly reports
    Thread(target=switch_loop,              daemon=True).start()
    Thread(target=handle_telegram_commands, daemon=True).start()
    Thread(target=oi_collector_loop,        daemon=True).start()
    Thread(target=t3_scalp_loop,            daemon=True).start()
    Thread(target=rev_loop,                 daemon=True).start()
    Thread(target=rev4_loop,                daemon=True).start()
    Thread(target=rev5_loop,                daemon=True).start()
    Thread(target=rev3_loop,                daemon=True).start()
    Thread(target=ema_alert_loop,           daemon=True).start()
    Thread(target=rev7l_loop,               daemon=True).start()
    Thread(target=rev7s_loop,               daemon=True).start()
    Thread(target=rev3l_loop,               daemon=True).start()
    Thread(target=rev4l_loop,               daemon=True).start()
    Thread(target=rev5l_loop,               daemon=True).start()
    Thread(target=rev6l_loop,               daemon=True).start()
    Thread(target=rev6_loop,                daemon=True).start()
    for _sp in SHORT_SPARES:
        Thread(target=short_spare_loop, args=(_sp,), daemon=True).start()
    Thread(target=l_loop,                   daemon=True).start()
    # 2026-10-11 N-series build
    Thread(target=n_scan_loop,              daemon=True).start()   # N1 12h / N2 1d signal scans
    Thread(target=n_manage_loop,            daemon=True).start()   # N1/N2 fills, 50% at 1R, trailing, time stop
    Thread(target=n2x_loop,                 daemon=True).start()   # old N2: closes out existing shorts only
    Thread(target=n2z_loop,                 daemon=True).start()   # N2 = Zone Sweep (Pine 1 logic), 15m
    Thread(target=n3_loop,                  daemon=True).start()   # N3 = thin-coin fake-spike short, 1h
    Thread(target=n4_loop,                  daemon=True).start()   # N4 = funding-farmer short after settlement
    Thread(target=nx_loop,                  daemon=True).start()   # 2026-12-06 N1 (new), N5, N6, N7 + breadth
    Thread(target=n23_seed_loop,            daemon=True).start()   # 2027-01-02 older candles for the EMA800 share of N2
    Thread(target=paper_loop,               daemon=True).start()   # T-series paper fills / exits
    Thread(target=state_retry_loop,         daemon=True).start()   # 2026-12-24 failed state saves are sent again
    Thread(target=ns4_loop,                 daemon=True).start()   # 2026-12-26 watches NS4 = B10 on the VM
    Thread(target=np_loop,                  daemon=True).start()   # 2026-12-09 N-set $200 paper account
    Thread(target=nv_loop,                  daemon=True).start()   # 2026-12-20 N1v2 / N6v3 / N7v2 paper only
    Thread(target=fu_loop,                  daemon=True).start()   # Follow Up break alerts
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
