#!/usr/bin/env python3
"""
scanner.py - NBA / NHL player prop +EV scanner (Devig Machine 2.0)

Flow:
  1. List upcoming events (free endpoint), keep games tipping within SCAN_LOOKAHEAD_HOURS.
  2. Per event, pull player-prop odds for FanDuel / Pinnacle / DraftKings (sharp) and
     Caesars / BetMGM / Novig / DraftKings (targets) in ONE call per event.
  3. Power-devig each sharp book's two-way line, weight them, leave DraftKings out when pricing DraftKings.
  4. Keep plays with MIN_EV_PCT <= EV <= MAX_EV_PCT, dedupe vs plays_log.csv, size with quarter-Kelly + caps.
  5. Append to plays_log.csv, send Discord embeds.

Env: ODDS_API_KEY, DISCORD_WEBHOOK_URL
Optional env: SCAN_SPORTS ("NBA,NHL"), DRY_RUN (true/false), FORCE_RUN (true/false), PLAYS_LOG_PATH
"""
from __future__ import annotations

import collections
import datetime as dt
import os
import sys
import traceback
from typing import Any, Dict, List, Optional

import common as C


class ApiFatal(Exception):
    """Invalid key / out of credits - stop calling the API this run."""


class BudgetStop(Exception):
    """Per-run credit cap or monthly credit floor reached - stop calling the API this run."""


class Budget:
    def __init__(self) -> None:
        self.remaining: Optional[int] = None
        self.spent = 0
        self.cost_warned = False

    def update(self, headers: Dict[str, str]) -> None:
        try:
            if headers.get("x-requests-remaining") is not None:
                self.remaining = int(float(headers["x-requests-remaining"]))
        except (TypeError, ValueError):
            pass

    def record_cost(self, headers: Dict[str, str]) -> int:
        try:
            last = int(float(headers.get("x-requests-last", 0)))
        except (TypeError, ValueError):
            last = 0
        self.spent += last
        return last

    def allow(self, est: int) -> Optional[str]:
        """Returns a reason string if the call should NOT be made, else None."""
        if self.spent + est > C.MAX_CREDITS_PER_RUN:
            return f"per-run credit cap reached ({self.spent}/{C.MAX_CREDITS_PER_RUN})"
        if self.remaining is not None and self.remaining - est < C.MIN_CREDITS_REMAINING:
            return f"credit floor reached ({self.remaining} left, floor {C.MIN_CREDITS_REMAINING})"
        return None


# -----------------------------------------------------------------------------
# Odds API calls
# -----------------------------------------------------------------------------


def fetch_events(sport: str, budget: Budget) -> List[Dict[str, Any]]:
    url = f"{C.ODDS_API_BASE}/sports/{C.SPORTS[sport]['odds_key']}/events"
    res = C.http_get(url, params={"dateFormat": "iso"}, headers=C.odds_headers(), label=f"{sport} events")
    budget.update(res.headers)
    if res.status == 401:
        raise ApiFatal(f"Odds API 401 on events: {res.text}")
    if res.status != 200 or not isinstance(res.data, list):
        C.log(f"{sport}: events fetch failed (HTTP {res.status}) {res.text[:150]}")
        return []
    return res.data


def _merge_odds(parts: List[Dict[str, Any]]) -> Dict[str, Any]:
    merged: Dict[str, Dict[str, Any]] = {}
    for part in parts:
        for bm in part.get("bookmakers") or []:
            key = bm.get("key")
            if key not in merged:
                merged[key] = {"key": key, "title": bm.get("title"), "last_update": bm.get("last_update"), "markets": []}
            merged[key]["markets"].extend(bm.get("markets") or [])
    return {"bookmakers": list(merged.values())}


def _event_odds_once(sport: str, event_id: str, markets: List[str], budget: Budget) -> C.HttpResult:
    url = f"{C.ODDS_API_BASE}/sports/{C.SPORTS[sport]['odds_key']}/events/{event_id}/odds"
    params = {
        "regions": C.ODDS_REGIONS,
        "bookmakers": ",".join(C.FETCH_BOOKS),
        "markets": ",".join(markets),
        "oddsFormat": "american",
        "dateFormat": "iso",
    }
    res = C.http_get(url, params=params, headers=C.odds_headers(), label=f"{sport} {event_id[:8]} odds")
    budget.update(res.headers)
    cost = budget.record_cost(res.headers)
    if res.status == 200 and cost > len(markets) and not budget.cost_warned:
        budget.cost_warned = True
        C.log(f"  WARNING: call cost {cost} credits for {len(markets)} markets - expected {len(markets)}. "
              f"Check the regions/bookmakers params.")
    if res.status == 401:
        raise ApiFatal(f"Odds API 401 (bad key or out of credits): {res.text}")
    return res


def fetch_event_odds(sport: str, event_id: str, budget: Budget) -> Optional[Dict[str, Any]]:
    markets = list(C.SPORTS[sport]["markets"].keys())
    reason = budget.allow(len(markets))
    if reason:
        raise BudgetStop(reason)
    res = _event_odds_once(sport, event_id, markets, budget)
    if res.status == 200 and isinstance(res.data, dict):
        return res.data
    if res.status == 422 and len(markets) > 1:
        # One market key may be rejected for this sport - isolate it instead of losing everything.
        C.log(f"  422 on combined markets ({res.text[:120]}); retrying one market at a time")
        parts = []
        for m in markets:
            if budget.allow(1):
                break
            r = _event_odds_once(sport, event_id, [m], budget)
            if r.status == 200 and isinstance(r.data, dict):
                parts.append(r.data)
            else:
                C.log(f"  market {m}: HTTP {r.status} - skipped")
        return _merge_odds(parts) if parts else None
    if res.status in (404, 422):
        C.log(f"  {sport} {event_id[:8]}: HTTP {res.status} (no props available)")
        return None
    C.log(f"  {sport} {event_id[:8]}: HTTP {res.status} {res.text[:150]}")
    return None


# -----------------------------------------------------------------------------
# Parsing + evaluation
# -----------------------------------------------------------------------------


def collect_quotes(sport: str, odds_data: Dict[str, Any], now: dt.datetime, stats: collections.Counter) -> Dict[Any, Any]:
    """quotes[(player_norm, market, line)] = {'player': display, 'books': {book: {'over': price, 'under': price}}}"""
    allowed_markets = C.SPORTS[sport]["markets"]
    raw: Dict[Any, Dict[str, Any]] = {}
    for bm in odds_data.get("bookmakers") or []:
        bk = bm.get("key")
        if bk not in C.FETCH_BOOKS:
            continue
        for mk in bm.get("markets") or []:
            mkey = mk.get("key")
            if mkey not in allowed_markets:
                continue
            lu = C.parse_iso(mk.get("last_update") or bm.get("last_update"))
            if C.MAX_ODDS_AGE_MIN and lu is not None and (now - lu) > dt.timedelta(minutes=C.MAX_ODDS_AGE_MIN):
                stats["stale_book_market"] += 1
                continue
            for oc in mk.get("outcomes") or []:
                side = str(oc.get("name") or "").strip().lower()
                player = oc.get("description")
                point, price = oc.get("point"), oc.get("price")
                if side not in ("over", "under") or not player or point is None or price is None:
                    stats["malformed_outcome"] += 1
                    continue
                try:
                    line = float(point)
                    price = float(price)
                except (TypeError, ValueError):
                    stats["malformed_outcome"] += 1
                    continue
                if not C.valid_american(price):
                    stats["invalid_price"] += 1
                    continue
                k = (C.norm_name(player), mkey, line)
                entry = raw.setdefault(k, {"player": str(player).strip(), "books": {}})
                entry["books"].setdefault(bk, {}).setdefault(side, []).append(price)

    quotes: Dict[Any, Any] = {}
    for k, entry in raw.items():
        books: Dict[str, Dict[str, float]] = {}
        for bk, sides in entry["books"].items():
            for side, prices in sides.items():
                if len(set(prices)) == 1:
                    books.setdefault(bk, {})[side] = prices[0]
                else:
                    stats["conflicting_duplicate_prices"] += 1   # ambiguous -> ignore that side
        quotes[k] = {"player": entry["player"], "books": books}
    return quotes


def evaluate_event(sport: str, event: Dict[str, Any], odds_data: Dict[str, Any], now: dt.datetime,
                   stats: collections.Counter) -> List[Dict[str, Any]]:
    commence = C.parse_iso(event.get("commence_time"))
    if commence is None:
        return []
    matchup = f"{event.get('away_team', '?')} @ {event.get('home_team', '?')}"
    game_date = C.ct_date_str(commence)
    weights = C.SPORTS[sport]["weights"]
    out: List[Dict[str, Any]] = []

    for (_pn, mkey, line), q in collect_quotes(sport, odds_data, now, stats).items():
        books = q["books"]

        # 1) Power-devig every sharp book's two-way line individually
        sharp_over: Dict[str, float] = {}
        for b in weights:
            sides = books.get(b)
            if not sides or "over" not in sides or "under" not in sides:
                continue
            dv = C.power_devig(sides["over"], sides["under"])
            if dv is None:
                stats["bad_sharp_line"] += 1
                continue
            sharp_over[b] = dv[0]

        # 2) Price every target book against its own (leave-one-out for DK) consensus
        for tkey, tlabel in C.TARGET_BOOKS.items():
            sides = books.get(tkey)
            if not sides:
                continue
            p_over, info = C.fair_over_prob(sport, tkey, sharp_over)
            if p_over is None:
                stats[f"skip_{info}"] += 1
                continue
            for side in ("over", "under"):
                price = sides.get(side)
                if price is None:
                    continue
                p = p_over if side == "over" else 1.0 - p_over
                dec = C.american_to_decimal(price)
                ev = C.ev_fraction(p, dec)
                if ev < C.MIN_EV_PCT:
                    stats["below_min_ev"] += 1
                    continue
                if ev > C.MAX_EV_PCT:
                    stats["above_max_ev_filtered"] += 1
                    continue
                out.append({
                    "sport": sport, "game_id": event.get("id", ""), "game_date": game_date, "matchup": matchup,
                    "commence": commence, "player": q["player"], "market": mkey, "line": line,
                    "side": side.capitalize(), "target_book": tlabel, "price": price, "p": p, "dec": dec,
                    "ev": ev, "weights_used": info,
                })
    return out


# -----------------------------------------------------------------------------
# Rows + Discord
# -----------------------------------------------------------------------------


def to_row(c: Dict[str, Any], units: float, now: dt.datetime) -> Dict[str, str]:
    fair_dec = 1.0 / c["p"]
    fair_am = C.decimal_to_american(fair_dec)
    return {
        "timestamp_utc": C.iso_z(now),
        "game_date": c["game_date"],
        "sport": c["sport"],
        "game_id": c["game_id"],
        "matchup": c["matchup"],
        "player": c["player"],
        "market": c["market"],
        "line": C.fmt_line(c["line"]),
        "side": c["side"],
        "target_book": c["target_book"],
        "target_odds": str(int(round(c["price"]))),
        "fair_prob": f"{c['p']:.4f}",
        "fair_odds": "" if fair_am is None else str(fair_am),
        "ev_pct": f"{c['ev'] * 100:.2f}",
        "stake_units": f"{units:.2f}",
        "stake_dollars": f"{units * C.UNIT_SIZE:.2f}",
        "status": "PENDING",
        "actual_stat": "",
        "pnl_units": "",
        "pnl_dollars": "",
    }


def build_embed(c: Dict[str, Any], row: Dict[str, str], credits_left: Optional[int]) -> Dict[str, Any]:
    cfg = C.SPORTS[c["sport"]]
    mlabel = cfg["markets"].get(c["market"], c["market"])
    ev_pct = c["ev"] * 100
    color = 0x2ECC71 if ev_pct >= 8 else (0x3498DB if ev_pct >= 5 else 0xF1C40F)
    w = c["weights_used"]
    sharp_txt = " + ".join(f"{C.SHARP_LABELS[b]} {w[b] * 100:.0f}%" for b in w) if isinstance(w, dict) else "-"
    footer = "Devig Machine 2.0"
    if credits_left is not None:
        footer += f" | API credits left: {credits_left}"
    start_ts = int(c["commence"].timestamp())
    return {
        "title": C.trim(f"{cfg['emoji']} {c['player']} - {c['side']} {C.fmt_line(c['line'])} {mlabel}", 250),
        "color": color,
        "fields": [
            {"name": "Book", "value": f"**{c['target_book']}** {C.fmt_american(row['target_odds'])}", "inline": True},
            {"name": "Stake", "value": f"**{row['stake_units']}u** (${row['stake_dollars']})", "inline": True},
            {"name": "EV", "value": f"**+{row['ev_pct']}%**", "inline": True},
            {"name": "Fair", "value": f"{c['p'] * 100:.1f}% ({C.fmt_american(row['fair_odds'])})", "inline": True},
            {"name": "Consensus", "value": C.trim(sharp_txt, 1000), "inline": True},
            {"name": "Game", "value": C.trim(f"{c['matchup']}\n<t:{start_ts}:f>", 1000), "inline": False},
        ],
        "footer": {"text": C.trim(footer, 200)},
        "timestamp": C.iso_z(C.utc_now()),
    }


# -----------------------------------------------------------------------------
# Main
# -----------------------------------------------------------------------------


def main() -> int:
    if not C.ODDS_API_KEY:
        print("::error::ODDS_API_KEY secret is not set")
        return 1

    dry_run = C.env_flag("DRY_RUN")
    force = C.env_flag("FORCE_RUN")
    now = C.utc_now()
    ct_hour = now.astimezone(C.CT).hour
    if not force and not (C.SCAN_START_HOUR_CT <= ct_hour < C.SCAN_END_HOUR_CT):
        C.log(f"Outside scan window ({C.SCAN_START_HOUR_CT}:00-{C.SCAN_END_HOUR_CT}:00 CT, now {ct_hour}:xx CT). "
              f"Set FORCE_RUN=true to override. Exiting without spending credits.")
        return 0

    wanted = [s.strip().upper() for s in (os.getenv("SCAN_SPORTS") or "NBA,NHL").split(",") if s.strip()]
    sports = [s for s in wanted if s in C.SPORTS] or list(C.SPORTS)

    try:
        log_rows = C.read_log()
    except Exception as e:  # corrupt log: stop rather than risk overwriting it
        print(f"::error::Could not read {C.LOG_PATH}: {e}")
        return 1

    existing = {C.play_key(r) for r in log_rows}
    exposure = C.exposure_map(log_rows)
    budget = Budget()
    stats: collections.Counter = collections.Counter()
    candidates: List[Dict[str, Any]] = []

    C.log(f"Scan start | sports={sports} dry_run={dry_run} existing_plays={len(log_rows)}")
    stop_all = False
    for sport in sports:
        if stop_all:
            break
        try:
            events = fetch_events(sport, budget)
        except ApiFatal as e:
            print(f"::error::{e}")
            break
        upcoming = []
        for ev in events:
            ct = C.parse_iso(ev.get("commence_time"))
            if ct is None or not ev.get("id"):
                continue
            mins = (ct - now).total_seconds() / 60.0
            if mins < C.MIN_MINUTES_BEFORE_START or mins > C.SCAN_LOOKAHEAD_HOURS * 60:
                continue
            upcoming.append(ev)
        C.log(f"{sport}: {len(events)} events listed, {len(upcoming)} in the next {C.SCAN_LOOKAHEAD_HOURS}h")

        for ev in upcoming:
            try:
                odds = fetch_event_odds(sport, ev["id"], budget)
            except ApiFatal as e:
                print(f"::error::{e}")
                stop_all = True
                break
            except BudgetStop as e:
                C.log(f"Stopping API calls: {e}")
                stop_all = True
                break
            except Exception as e:
                C.log(f"  {sport} {ev.get('id', '')[:8]}: fetch error {type(e).__name__}: {e}")
                continue
            if not odds:
                stats["events_without_props"] += 1
                continue
            try:
                found = evaluate_event(sport, ev, odds, now, stats)
            except Exception as e:
                C.log(f"  {sport} {ev.get('id', '')[:8]}: evaluate error {type(e).__name__}: {e}")
                traceback.print_exc()
                continue
            stats["events_scanned"] += 1
            candidates.extend(found)

    # ---- Dedupe, size, cap (best EV gets first claim on player/game exposure) ----
    candidates.sort(key=lambda c: c["ev"], reverse=True)
    new_rows: List[Dict[str, str]] = []
    new_cands: List[Dict[str, Any]] = []
    for c in candidates:
        key = C.play_key(c)
        if key in existing:
            stats["duplicate_skipped"] += 1
            continue
        ek = (str(c["game_id"]), C.norm_name(c["player"]))
        units = C.size_stake(c["p"], c["dec"], exposure.get(ek, 0.0))
        if units <= 0:
            stats["below_min_stake_or_capped"] += 1
            continue
        row = to_row(c, units, now)
        existing.add(key)
        exposure[ek] = exposure.get(ek, 0.0) + units
        new_rows.append(row)
        new_cands.append(c)

    C.log("---- scan summary ----")
    for k in sorted(stats):
        C.log(f"  {k}: {stats[k]}")
    C.log(f"  credits spent this run: {budget.spent} | remaining: {budget.remaining}")
    C.log(f"  NEW +EV PLAYS: {len(new_rows)}")

    for c, r in zip(new_cands, new_rows):
        C.log(f"  {c['sport']} | {r['player']} {r['side']} {r['line']} {c['market']} @ {r['target_book']} "
              f"{C.fmt_american(r['target_odds'])} | fair {r['fair_prob']} | EV {r['ev_pct']}% | "
              f"{r['stake_units']}u (${r['stake_dollars']})")

    if not new_rows:
        return 0
    if dry_run:
        C.log("DRY_RUN=true -> not writing CSV, not sending Discord.")
        return 0

    try:
        C.append_rows(new_rows)
        C.log(f"Appended {len(new_rows)} rows to {C.LOG_PATH}")
    except Exception as e:
        print(f"::error::Failed to write {C.LOG_PATH}: {e}")
        return 1

    embeds = [build_embed(c, r, budget.remaining) for c, r in zip(new_cands, new_rows)]
    total_u = sum(float(r["stake_units"]) for r in new_rows)
    C.post_discord(embeds, content=f"**{len(new_rows)} new +EV prop(s)** | {total_u:.2f}u total (${total_u * C.UNIT_SIZE:.2f})")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc()
        sys.exit(1)
