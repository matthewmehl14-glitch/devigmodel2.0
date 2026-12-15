"""
common.py - shared config, math, devigging, Kelly sizing, HTTP / CSV / Discord helpers
for the NBA + NHL player prop +EV scanner and auto-grader (Devig Machine 2.0).

Every tunable lives in the CONFIG section below.
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import math
import os
import re
import tempfile
import time
import unicodedata
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import requests

# =============================================================================
# CONFIG
# =============================================================================

# ---- Secrets (GitHub Secrets -> env) ----
ODDS_API_KEY = os.getenv("ODDS_API_KEY", "").strip()
DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "").strip()

# ---- Files / time ----
LOG_PATH = os.getenv("PLAYS_LOG_PATH", "plays_log.csv")
LIVE_PATH = os.getenv("LIVE_PLAYS_PATH", "live_plays.json")   # what is playable RIGHT NOW (feeds the website)
CT = ZoneInfo("America/Chicago")

# ---- Edge filters ----
MIN_EV_PCT = 0.03            # 3% minimum +EV
MAX_EV_PCT = 0.15            # 15% cap (anything higher is almost always bad/stale data)

# ---- Sharp-book rules ----
MIN_SHARP_BOOKS = 2          # need >= 2 sharp books posting the exact same line
DK_ALLOW_SINGLE_ANCHOR = False   # False: DraftKings plays need FanDuel AND Pinnacle (leave-one-out).
                                 # True : allow a single anchor (FD or Pinnacle alone) for DK plays.
MAX_SHARP_DISAGREEMENT = None    # e.g. 0.06 = skip if sharp books' devigged probs differ by > 6 pts. None = off.
MAX_SHARP_OVERROUND = 1.25   # reject a sharp two-way line whose implied probs sum > this (bad data)
MAX_ODDS_AGE_MIN = 45        # drop any book/market whose last_update is older than this (0 = off)

# ---- Staking: quarter-Kelly, 1u = 1% of bankroll ----
KELLY_FRACTION = 0.25
UNIT_SIZE = 15.00                    # dollars per 1u  ($1,500 bankroll)
MAX_PER_PLAY_UNITS = 1.50            # $22.50
MAX_PER_PLAYER_GAME_UNITS = 2.00     # $30.00 across all plays on one player in one game
MIN_STAKE_UNITS = 0.10               # skip if Kelly says less than this

# ---- Scanner operations ----
SCAN_LOOKAHEAD_HOURS = 14        # only price games that tip off within this many hours
MIN_MINUTES_BEFORE_START = 5     # skip games starting in less than this many minutes
SCAN_START_HOUR_CT = 9           # scanner only runs 09:00 <= hour < 23:00 Central (saves API credits)
SCAN_END_HOUR_CT = 23            # set 0 / 24 for 24-hour scanning; env FORCE_RUN=1 bypasses
MIN_CREDITS_REMAINING = 300      # stop scanning if Odds API credits left would fall below this
MAX_CREDITS_PER_RUN = 150        # hard cap on credits spent by a single scanner run
STALE_CARRY_MAX_MIN = 120        # if a game could not be re-scanned, keep its last live plays (flagged stale) this long

# ---- Grader operations ----
VOID_AFTER_DAYS = 3              # play older than this with no matching/started game -> VOID

# ---- Odds API ----
ODDS_API_BASE = "https://api.the-odds-api.com/v4"
# Books are requested by key (any region). Pinnacle lives in 'eu', Novig in 'us_ex'.
# 'bookmakers' takes priority over 'regions'; every 10 books = 1 region of quota.
ODDS_REGIONS = "us,us2,us_ex,eu"

SPORTS: Dict[str, Dict[str, Any]] = {
    "NBA": {
        "odds_key": "basketball_nba",
        "espn_path": "basketball/nba",
        "emoji": "\U0001F3C0",
        "weights": {"fanduel": 0.50, "pinnacle": 0.30, "draftkings": 0.20},
        "markets": {
            "player_points": "Points",
            "player_rebounds": "Rebounds",
            "player_assists": "Assists",
            "player_points_rebounds_assists": "PRA",
        },
    },
    "NHL": {
        "odds_key": "icehockey_nhl",
        "espn_path": "hockey/nhl",
        "emoji": "\U0001F3D2",
        "weights": {"fanduel": 0.45, "pinnacle": 0.35, "draftkings": 0.20},
        "markets": {
            "player_shots_on_goal": "SOG",
            "player_points": "Points",
            "player_goals": "Goals",
        },
    },
}

TARGET_BOOKS: Dict[str, str] = {
    "williamhill_us": "Caesars",
    "betmgm": "BetMGM",
    "novig": "Novig",
    "draftkings": "DraftKings",
}
SHARP_LABELS: Dict[str, str] = {"fanduel": "FanDuel", "pinnacle": "Pinnacle", "draftkings": "DraftKings"}
BOOK_LABELS: Dict[str, str] = {**SHARP_LABELS, **TARGET_BOOKS}

# ---- Exchange fees ----
# Novig, pre-game straight bets, taker side: fee per contract = coeff * P * (1 - P), charged ON TOP of the
# displayed price P (in dollars: 38% = $0.38). Makers (resting limit orders) pay $0. The live / in-game
# coefficient is 0.06, but this scanner only prices pre-game lines.
# Source: support.novig.com "Fees on Novig" and docs.novig.com/fees. Set a book's coefficient to 0 to turn it off.
BOOK_FEE_COEFF: Dict[str, float] = {"novig": 0.03}
PERCENT_ODDS_BOOKS = {"novig"}   # books quoted as percentages: show "+163 (38%)" instead of just "+163"
FETCH_BOOKS: List[str] = sorted(set(SHARP_LABELS) | set(TARGET_BOOKS))

LOG_COLUMNS = [
    "timestamp_utc", "game_date", "sport", "game_id", "matchup", "player", "market", "line",
    "side", "target_book", "target_odds", "fair_prob", "fair_odds", "ev_pct", "stake_units",
    "stake_dollars", "status", "actual_stat", "pnl_units", "pnl_dollars",
]

# =============================================================================
# Logging / env helpers
# =============================================================================


def log(msg: str) -> None:
    ts = dt.datetime.now(dt.timezone.utc).strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def env_flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes", "y", "on")


# =============================================================================
# Time helpers
# =============================================================================


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso_z(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s: Any) -> Optional[dt.datetime]:
    if not s or not isinstance(s, str):
        return None
    try:
        t = dt.datetime.fromisoformat(s.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    return t


def ct_date_str(t: dt.datetime) -> str:
    return t.astimezone(CT).strftime("%Y-%m-%d")


# =============================================================================
# Odds math
# =============================================================================


def valid_american(a: Any) -> bool:
    try:
        a = float(a)
    except (TypeError, ValueError):
        return False
    return math.isfinite(a) and abs(a) >= 100


def american_to_decimal(a: float) -> float:
    a = float(a)
    if a >= 100:
        return 1.0 + a / 100.0
    if a <= -100:
        return 1.0 + 100.0 / abs(a)
    raise ValueError(f"invalid american odds: {a}")


def decimal_to_american(d: float) -> Optional[int]:
    if d is None or d <= 1.0:
        return None
    if d >= 2.0:
        return int(round((d - 1.0) * 100.0))
    return int(round(-100.0 / (d - 1.0)))


def implied_prob(a: float) -> float:
    return 1.0 / american_to_decimal(a)


def fmt_american(a: Any) -> str:
    try:
        return f"{int(round(float(a))):+d}"
    except (TypeError, ValueError):
        return str(a)


def book_key(book: Any) -> str:
    """'Novig' / 'novig' / 'Caesars' / 'williamhill_us' -> the Odds API bookmaker key."""
    b = str(book or "").strip().lower()
    if b in BOOK_LABELS:
        return b
    for k, label in BOOK_LABELS.items():
        if label.lower() == b:
            return k
    return b


def effective_decimal(book: Any, american: Any) -> float:
    """
    Decimal odds AFTER the book's taker fee. A contract costs P + c*P*(1-P) and pays $1, so
    effective decimal = 1 / (P + c*P*(1-P)). Books with no fee configured return the plain decimal odds.
    Stakes are the all-in cost, so profit on a win = stake * (effective_decimal - 1).
    """
    dec = american_to_decimal(american)
    c = BOOK_FEE_COEFF.get(book_key(book), 0.0)
    if c <= 0:
        return dec
    p = 1.0 / dec
    return 1.0 / (p + c * p * (1.0 - p))


def _pct_str(p100: float) -> str:
    """38.02 -> '38%', 38.4 -> '38.4%' (how Novig prints its prices)."""
    r = round(p100)
    return f"{r}%" if abs(p100 - r) < 0.06 else f"{p100:.1f}%"


def fmt_pct(american: Any) -> str:
    """Implied probability of a quoted price: +163 -> '38%'."""
    try:
        return _pct_str(implied_prob(float(american)) * 100.0)
    except (TypeError, ValueError):
        return ""


def fmt_odds(book: Any, american: Any) -> str:
    """The book's QUOTED price: '+125 (44.4%)' for percentage-quoted books (Novig); plain '+125' for the rest."""
    s = fmt_american(american)
    if book_key(book) in PERCENT_ODDS_BOOKS:
        pc = fmt_pct(american)
        if pc:
            return f"{s} ({pc})"
    return s


def fmt_net_odds(book: Any, american: Any) -> str:
    """
    What you actually get AFTER the book's taker fee, e.g. a Novig +125 (44.4%) quote -> '+121 (45.2%)'
    (the percentage is the all-in cost per $1 payout: price + fee). Same as fmt_odds when the book has no fee.
    """
    if BOOK_FEE_COEFF.get(book_key(book), 0.0) <= 0:
        return fmt_odds(book, american)
    try:
        dec = effective_decimal(book, american)
    except (TypeError, ValueError):
        return fmt_american(american)
    am = decimal_to_american(dec)
    s = fmt_american(am if am is not None else american)
    return f"{s} ({_pct_str(100.0 / dec)})" if book_key(book) in PERCENT_ODDS_BOOKS else s


def power_devig(odds_a: float, odds_b: float) -> Optional[Tuple[float, float]]:
    """
    Power devig of a two-way market. Finds k so that qa^k + qb^k = 1
    (q = raw implied probability), returns fair (pa, pb) = (qa^k, qb^k).
    Returns None for unusable lines (invalid odds, negative vig, absurd vig).
    """
    if not (valid_american(odds_a) and valid_american(odds_b)):
        return None
    qa, qb = implied_prob(odds_a), implied_prob(odds_b)
    total = qa + qb
    if total < 1.0 or total > MAX_SHARP_OVERROUND:
        return None
    if total - 1.0 < 1e-12:
        return qa / total, qb / total

    def f(k: float) -> float:
        return qa ** k + qb ** k - 1.0

    lo, hi = 1.0, 2.0
    while f(hi) > 0.0 and hi < 512.0:
        lo, hi = hi, hi * 2.0
    for _ in range(200):
        mid = (lo + hi) / 2.0
        if f(mid) > 0.0:
            lo = mid
        else:
            hi = mid
    k = (lo + hi) / 2.0
    pa, pb = qa ** k, qb ** k
    s = pa + pb
    return pa / s, pb / s


def fair_over_prob(sport: str, target_key: str, sharp_over: Dict[str, float]) -> Tuple[Optional[float], Any]:
    """
    Weighted consensus of individually-devigged sharp OVER probabilities.
    - sharp_over: {book_key: devigged P(over)} for sharp books that posted the same line, two-way.
    - DraftKings leave-one-out: when target is DraftKings, DK is excluded from the consensus.
    Returns (p_over, normalized_weights_used) or (None, reason_string).
    """
    weights = dict(SPORTS[sport]["weights"])
    loo = target_key == "draftkings"
    if loo:
        weights.pop("draftkings", None)
    avail = {b: p for b, p in sharp_over.items() if b in weights}
    need = (1 if DK_ALLOW_SINGLE_ANCHOR else 2) if loo else MIN_SHARP_BOOKS
    if len(avail) < need:
        return None, ("dk_loo_insufficient_sharp" if loo else "insufficient_sharp")
    if MAX_SHARP_DISAGREEMENT is not None and len(avail) >= 2:
        if max(avail.values()) - min(avail.values()) > MAX_SHARP_DISAGREEMENT:
            return None, "sharp_disagreement"
    total_w = sum(weights[b] for b in avail)
    norm = {b: weights[b] / total_w for b in avail}
    p = sum(norm[b] * avail[b] for b in avail)
    return p, norm


def ev_fraction(p: float, dec: float) -> float:
    return p * dec - 1.0


# =============================================================================
# Kelly sizing
# =============================================================================


def floor2(x: float) -> float:
    return math.floor(x * 100.0 + 1e-9) / 100.0


def kelly_units(p: float, dec: float) -> float:
    """Fractional-Kelly stake in units (1u = 1% of bankroll)."""
    b = dec - 1.0
    if b <= 0 or not (0.0 < p < 1.0):
        return 0.0
    f = (b * p - (1.0 - p)) / b
    if f <= 0:
        return 0.0
    return f * KELLY_FRACTION * 100.0


def size_stake(p: float, dec: float, existing_exposure_units: float) -> float:
    """Units to stake after per-play and per-player/game caps. 0.0 means skip."""
    units = min(kelly_units(p, dec), MAX_PER_PLAY_UNITS)
    headroom = MAX_PER_PLAYER_GAME_UNITS - existing_exposure_units
    units = floor2(max(0.0, min(units, headroom)))
    if units < MIN_STAKE_UNITS - 1e-9:
        return 0.0
    return units


# =============================================================================
# Name / text normalization
# =============================================================================

NAME_SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "v"}
_CHAR_MAP = str.maketrans({
    "\u0142": "l", "\u0141": "l", "\u00f8": "o", "\u00d8": "o", "\u0111": "d", "\u0110": "d",
    "\u00df": "ss", "\u00e6": "ae", "\u00c6": "ae", "\u0153": "oe", "\u0152": "oe", "\u0131": "i",
})


def _ascii(s: str) -> str:
    s = (s or "").translate(_CHAR_MAP)
    s = unicodedata.normalize("NFKD", s)
    return "".join(c for c in s if not unicodedata.combining(c))


def norm_name(name: Any) -> str:
    """'Jaren Jackson Jr.' -> 'jaren jackson'; 'P.J. Washington' -> 'pj washington'."""
    s = _ascii(str(name or "")).lower()
    s = re.sub(r"[.'\u2019`]", "", s)
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    toks = s.split()
    while len(toks) > 1 and toks[-1] in NAME_SUFFIXES:
        toks.pop()
    return " ".join(toks)


def norm_text(s: Any) -> str:
    s = _ascii(str(s or "")).lower().replace("&", " and ")
    s = re.sub(r"[.'\u2019`]", "", s)
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    return " ".join(s.split())


# =============================================================================
# HTTP (never raises)
# =============================================================================


class HttpResult:
    __slots__ = ("status", "data", "headers", "text")

    def __init__(self, status: int = 0, data: Any = None, headers: Optional[Dict[str, str]] = None, text: str = ""):
        self.status = status
        self.data = data
        self.headers = headers or {}
        self.text = text


def _retry_after(headers: Dict[str, str], default: float) -> float:
    try:
        return float(headers.get("retry-after", default))
    except (TypeError, ValueError):
        return default


def http_get(url: str, params: Optional[Dict[str, Any]] = None, headers: Optional[Dict[str, str]] = None,
             timeout: int = 25, retries: int = 3, backoff: float = 2.0, label: str = "") -> HttpResult:
    """GET with retries on network errors / 429 / 5xx. Returns HttpResult; status 0 = network failure."""
    last = HttpResult()
    for attempt in range(retries + 1):
        try:
            r = requests.get(url, params=params, headers=headers, timeout=timeout)
        except requests.RequestException as e:
            last = HttpResult(0, None, {}, type(e).__name__)
            log(f"  network error ({type(e).__name__}) {label} [attempt {attempt + 1}]")
            if attempt < retries:
                time.sleep(backoff * (attempt + 1))
            continue
        hdrs = {k.lower(): v for k, v in r.headers.items()}
        data = None
        try:
            data = r.json()
        except ValueError:
            pass
        last = HttpResult(r.status_code, data, hdrs, (r.text or "")[:500])
        if r.status_code == 200:
            return last
        if r.status_code == 429 or r.status_code >= 500:
            wait = min(_retry_after(hdrs, backoff * (attempt + 1)), 60.0)
            log(f"  HTTP {r.status_code} {label}; retry in {wait:.0f}s [attempt {attempt + 1}]")
            if attempt < retries:
                time.sleep(wait)
                continue
            return last
        return last
    return last


def odds_headers() -> Dict[str, str]:
    return {"x-api-key": ODDS_API_KEY, "Accept": "application/json"}


# =============================================================================
# CSV log helpers
# =============================================================================


def fmt_line(x: Any) -> str:
    try:
        return f"{float(x):g}"
    except (TypeError, ValueError):
        return str(x).strip()


def play_key(row: Dict[str, Any]) -> Tuple[str, str, str, str, str, str]:
    return (
        str(row.get("game_id", "")).strip(),
        norm_name(row.get("player", "")),
        str(row.get("market", "")).strip(),
        fmt_line(row.get("line", "")),
        str(row.get("side", "")).strip().lower(),
        str(row.get("target_book", "")).strip().lower(),
    )


def read_log(path: str = LOG_PATH) -> List[Dict[str, str]]:
    if not os.path.exists(path):
        return []
    rows: List[Dict[str, str]] = []
    with open(path, newline="", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            rows.append({c: (r.get(c) or "") for c in LOG_COLUMNS})
    return rows


def write_log(rows: List[Dict[str, Any]], path: str = LOG_PATH) -> None:
    """Atomic full rewrite (temp file + os.replace)."""
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix=".plays_", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=LOG_COLUMNS, extrasaction="ignore", lineterminator="\n")
            w.writeheader()
            for r in rows:
                w.writerow({c: r.get(c, "") for c in LOG_COLUMNS})
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def append_rows(new_rows: List[Dict[str, Any]], path: str = LOG_PATH) -> None:
    write_log(read_log(path) + list(new_rows), path)


def read_json(path: str) -> Any:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def write_json(obj: Any, path: str) -> None:
    """Atomic JSON write (temp file + os.replace)."""
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix=".live_", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)
            f.write("\n")
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def exposure_map(rows: List[Dict[str, str]]) -> Dict[Tuple[str, str], float]:
    """Units already staked per (game_id, player) across the whole log (VOID excluded)."""
    out: Dict[Tuple[str, str], float] = {}
    for r in rows:
        if (r.get("status") or "").strip().upper() == "VOID":
            continue
        try:
            u = float(r.get("stake_units") or 0)
        except ValueError:
            continue
        k = (str(r.get("game_id", "")).strip(), norm_name(r.get("player", "")))
        out[k] = out.get(k, 0.0) + u
    return out


# =============================================================================
# Discord
# =============================================================================


def trim(s: Any, n: int) -> str:
    s = str(s)
    return s if len(s) <= n else s[: n - 1] + "\u2026"


def _discord_send(payload: Dict[str, Any]) -> bool:
    for attempt in range(4):
        try:
            r = requests.post(DISCORD_WEBHOOK_URL, json=payload, timeout=15)
        except requests.RequestException as e:
            log(f"  discord network error ({type(e).__name__})")
            time.sleep(2 * (attempt + 1))
            continue
        if r.status_code in (200, 204):
            return True
        if r.status_code == 429:
            wait = 2.0
            try:
                wait = float(r.json().get("retry_after", 2.0))
            except (ValueError, AttributeError):
                pass
            log(f"  discord rate limited; waiting {wait:.1f}s")
            time.sleep(min(wait + 0.25, 30.0))
            continue
        if r.status_code >= 500:
            time.sleep(2 * (attempt + 1))
            continue
        log(f"  discord error {r.status_code}: {(r.text or '')[:200]}")
        return False
    return False


def post_discord(embeds: List[Dict[str, Any]], content: str = "") -> bool:
    """Send embeds (10 per message). Never raises. Returns True if everything was delivered."""
    if not DISCORD_WEBHOOK_URL:
        log("DISCORD_WEBHOOK_URL not set; skipping Discord.")
        return False
    if not embeds:
        return _discord_send({"content": trim(content, 1900)}) if content else True
    ok_all = True
    for i in range(0, len(embeds), 10):
        payload: Dict[str, Any] = {"embeds": embeds[i:i + 10]}
        if content and i == 0:
            payload["content"] = trim(content, 1900)
        ok_all = _discord_send(payload) and ok_all
        time.sleep(1.0)
    return ok_all
