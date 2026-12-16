#!/usr/bin/env python3
"""
grader.py - auto-grader for plays_log.csv (Devig Machine 2.0)

Grades every PENDING play whose game_date (Central) is before today, using ESPN's public
scoreboard + box score JSON. Designed to run at ~5:00 AM CST (11:00 UTC) so "yesterday" is final.
Catches up automatically on any older PENDING plays that were missed.

Manual option: set GRADE_TODAY=true (the "include_today" box on the Grader workflow) to also grade
today's plays, but only the ones whose game is already final. Games still in progress or not
started stay PENDING and get picked up by a later run. The scheduled 5 AM run leaves this off.

Result rules:
  WIN / LOSS / PUSH  - player played, stat compared to line
  VOID               - player DNP / 0 minutes / not in box score, game postponed or cancelled,
                       or no matching game found VOID_AFTER_DAYS after game_date
  (left PENDING)     - game not final yet, ESPN unreachable, or the player / stat could not be
                       matched confidently (listed under "needs review" in the Discord recap)

Env: DISCORD_WEBHOOK_URL
Optional env: DRY_RUN (true/false), GRADE_TODAY (true/false), PLAYS_LOG_PATH
"""
from __future__ import annotations

import collections
import datetime as dt
import difflib
import sys
import traceback
from typing import Any, Dict, List, Optional, Tuple

import common as C

ESPN_BASE = "https://site.api.espn.com/apis/site/v2/sports"

# stat aliases: matched against ESPN box-score `labels` (case-insensitive) then `keys`
ALIASES = {
    "NBA": {
        "min": ["MIN", "minutes"],
        "pts": ["PTS", "points"],
        "reb": ["REB", "rebounds"],
        "ast": ["AST", "assists"],
    },
    "NHL": {
        "toi": ["TOI", "timeOnIce"],
        "g": ["G", "goals"],
        "a": ["A", "assists"],
        "sog": ["S", "SOG", "shotsTotal", "shots", "shotsOnGoal"],
    },
}

_scoreboard_cache: Dict[Tuple[str, str], Optional[List[Dict[str, Any]]]] = {}
_box_cache: Dict[Tuple[str, str], Optional[List[Dict[str, Any]]]] = {}


# -----------------------------------------------------------------------------
# ESPN
# -----------------------------------------------------------------------------


def get_scoreboard(sport: str, ymd: str) -> Optional[List[Dict[str, Any]]]:
    """Normalized events for a date, or None if ESPN could not be reached."""
    key = (sport, ymd)
    if key in _scoreboard_cache:
        return _scoreboard_cache[key]
    url = f"{ESPN_BASE}/{C.SPORTS[sport]['espn_path']}/scoreboard"
    res = C.http_get(url, params={"dates": ymd, "limit": 300}, label=f"ESPN {sport} scoreboard {ymd}")
    events: Optional[List[Dict[str, Any]]] = None
    if res.status == 200 and isinstance(res.data, dict):
        events = []
        for ev in res.data.get("events") or []:
            try:
                comp = (ev.get("competitions") or [{}])[0]
                teams = [c.get("team") or {} for c in comp.get("competitors") or []]
                st = (ev.get("status") or {}).get("type") or {}
                events.append({
                    "id": str(ev.get("id", "")),
                    "completed": bool(st.get("completed")),
                    "state": str(st.get("state", "")),
                    "status_name": str(st.get("name", "")),
                    "teams": teams,
                })
            except (AttributeError, IndexError, TypeError):
                continue
    _scoreboard_cache[key] = events
    return events


def team_matches(odds_name: str, espn_team: Dict[str, Any]) -> bool:
    a = C.norm_text(odds_name)
    if not a:
        return False
    names = [C.norm_text(espn_team.get(k, "")) for k in ("displayName", "shortDisplayName", "name", "location", "abbreviation")]
    names = [n for n in names if n]
    if a in names:
        return True
    a_last = a.split()[-1]
    for k in ("displayName", "name", "shortDisplayName"):
        n = C.norm_text(espn_team.get(k, ""))
        if n and n.split()[-1] == a_last:
            return True
    return False


def find_event(sport: str, game_date: str, away: str, home: str) -> Tuple[Optional[Dict[str, Any]], bool]:
    """Returns (event, espn_unreachable)."""
    try:
        d0 = dt.datetime.strptime(game_date, "%Y-%m-%d").date()
    except ValueError:
        return None, False
    unreachable = False
    for off in (0, 1, -1):
        ymd = (d0 + dt.timedelta(days=off)).strftime("%Y%m%d")
        events = get_scoreboard(sport, ymd)
        if events is None:
            unreachable = True
            continue
        for ev in events:
            teams = ev["teams"]
            if len(teams) != 2:
                continue
            ok_a = any(team_matches(away, t) for t in teams)
            ok_h = any(team_matches(home, t) for t in teams)
            both_distinct = (team_matches(away, teams[0]) and team_matches(home, teams[1])) or \
                            (team_matches(away, teams[1]) and team_matches(home, teams[0]))
            if ok_a and ok_h and both_distinct:
                return ev, unreachable
    return None, unreachable


def get_boxscore(sport: str, event_id: str) -> Optional[List[Dict[str, Any]]]:
    key = (sport, event_id)
    if key in _box_cache:
        return _box_cache[key]
    url = f"{ESPN_BASE}/{C.SPORTS[sport]['espn_path']}/summary"
    res = C.http_get(url, params={"event": event_id}, label=f"ESPN {sport} box {event_id}")
    recs: Optional[List[Dict[str, Any]]] = None
    if res.status == 200 and isinstance(res.data, dict):
        recs = parse_boxscore(res.data)
    _box_cache[key] = recs
    return recs


def parse_boxscore(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    merged: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for tblock in (data.get("boxscore") or {}).get("players") or []:
        team = (tblock.get("team") or {}).get("displayName", "")
        for grp in tblock.get("statistics") or []:
            labels = [str(x).upper() for x in (grp.get("labels") or [])]
            keys = [str(x).lower() for x in (grp.get("keys") or grp.get("names") or [])]
            for a in grp.get("athletes") or []:
                ath = a.get("athlete") or {}
                name = ath.get("displayName") or ath.get("fullName") or ath.get("shortName")
                if not name:
                    continue
                vals = a.get("stats") or []
                rec = merged.setdefault((team, name), {
                    "name": name, "norm": C.norm_name(name), "team": team,
                    "label": {}, "key": {}, "dnp": True, "listed": True,
                })
                for i, v in enumerate(vals):
                    if i < len(labels):
                        rec["label"].setdefault(labels[i], v)
                    if i < len(keys):
                        rec["key"].setdefault(keys[i], v)
                if not a.get("didNotPlay") and vals:
                    rec["dnp"] = False
    return list(merged.values())


def stat_value(rec: Dict[str, Any], aliases: List[str]) -> Optional[str]:
    for al in aliases:
        v = rec["label"].get(al.upper())
        if v is None:
            v = rec["key"].get(al.lower())
        if v is not None and str(v).strip() not in ("", "--"):
            return str(v).strip()
    return None


def to_num(v: Optional[str]) -> Optional[float]:
    if v is None:
        return None
    try:
        return float(v)
    except ValueError:
        return None


def to_minutes(v: Optional[str]) -> Optional[float]:
    if v is None:
        return None
    try:
        if ":" in v:
            m, s = v.split(":", 1)
            return float(m) + float(s) / 60.0
        return float(v)
    except ValueError:
        return None


# -----------------------------------------------------------------------------
# Player matching + stat computation
# -----------------------------------------------------------------------------


def find_player(recs: List[Dict[str, Any]], play_name: str) -> Tuple[str, Optional[Dict[str, Any]]]:
    """('found', rec) | ('none', None) | ('ambiguous', None)"""
    n = C.norm_name(play_name)
    exact = [r for r in recs if r["norm"] == n]
    if len(exact) == 1:
        return "found", exact[0]
    if len(exact) > 1:
        return "ambiguous", None

    toks = n.split()
    if len(toks) >= 2:
        first, last = toks[0], toks[-1]
        loose = []
        for r in recs:
            rt = r["norm"].split()
            if len(rt) >= 2 and rt[-1] == last and (rt[0].startswith(first) or first.startswith(rt[0])):
                loose.append(r)
        if len(loose) == 1:
            return "found", loose[0]
        if len(loose) > 1:
            return "ambiguous", None

    scored = sorted(((difflib.SequenceMatcher(None, n, r["norm"]).ratio(), r) for r in recs),
                    key=lambda x: x[0], reverse=True)
    if scored:
        best = scored[0][0]
        second = scored[1][0] if len(scored) > 1 else 0.0
        if best >= 0.92 and best - second >= 0.03:
            return "found", scored[0][1]
        if best >= 0.75:
            return "ambiguous", None
    return "none", None


def player_minutes(sport: str, rec: Dict[str, Any]) -> Optional[float]:
    al = ALIASES[sport]
    return to_minutes(stat_value(rec, al["min"] if sport == "NBA" else al["toi"]))


def compute_actual(sport: str, market: str, rec: Dict[str, Any]) -> Optional[float]:
    al = ALIASES[sport]
    if sport == "NBA":
        pts, reb, ast = (to_num(stat_value(rec, al[k])) for k in ("pts", "reb", "ast"))
        if market == "player_points":
            return pts
        if market == "player_rebounds":
            return reb
        if market == "player_assists":
            return ast
        if market == "player_points_rebounds_assists":
            return None if None in (pts, reb, ast) else pts + reb + ast
    elif sport == "NHL":
        g, a, sog = (to_num(stat_value(rec, al[k])) for k in ("g", "a", "sog"))
        if market == "player_goals":
            return g
        if market == "player_points":
            return None if None in (g, a) else g + a
        if market == "player_shots_on_goal":
            return sog
    return None


def settle(side: str, line: float, actual: float) -> str:
    if abs(actual - line) < 1e-9:
        return "PUSH"
    over = actual > line
    return "WIN" if (over if side.strip().lower() == "over" else not over) else "LOSS"


def apply_result(row: Dict[str, str], status: str, actual: Optional[float], note: str = "") -> None:
    units = float(row.get("stake_units") or 0)
    odds = float(row.get("target_odds") or 0)
    if status == "WIN":
        pnl = units * (C.effective_decimal(row.get("target_book", ""), odds) - 1.0)   # Novig: after taker fee
    elif status == "LOSS":
        pnl = -units
    else:
        pnl = 0.0
    row["status"] = status
    row["actual_stat"] = note if actual is None else f"{actual:g}"
    row["pnl_units"] = f"{pnl:.2f}"
    row["pnl_dollars"] = f"{pnl * C.UNIT_SIZE:.2f}"


# -----------------------------------------------------------------------------
# Grading a group of plays that share one game
# -----------------------------------------------------------------------------


def grade_group(sport: str, game_date: str, matchup: str, plays: List[Dict[str, str]],
                today_ct: dt.date, review: List[str], stats: collections.Counter) -> List[Dict[str, str]]:
    graded: List[Dict[str, str]] = []
    if " @ " not in matchup:
        review.append(f"{matchup}: unparseable matchup")
        return graded
    away, home = [s.strip() for s in matchup.split(" @ ", 1)]
    try:
        age_days = (today_ct - dt.datetime.strptime(game_date, "%Y-%m-%d").date()).days
    except ValueError:
        review.append(f"{matchup}: bad game_date '{game_date}'")
        return graded

    ev, unreachable = find_event(sport, game_date, away, home)
    if ev is None:
        if unreachable:
            stats["espn_unreachable"] += 1
            review.append(f"{matchup} ({game_date}): ESPN unreachable - will retry")
        elif age_days >= C.VOID_AFTER_DAYS:
            for p in plays:
                apply_result(p, "VOID", None, "NO_GAME")
                graded.append(p)
        else:
            review.append(f"{matchup} ({game_date}): game not found on ESPN yet")
        return graded

    status_name = ev["status_name"].upper()
    if "POSTPONED" in status_name or "CANCEL" in status_name:
        for p in plays:
            apply_result(p, "VOID", None, "POSTPONED")
            graded.append(p)
        return graded
    if not ev["completed"]:
        stats["game_not_final"] += 1
        return graded

    recs = get_boxscore(sport, ev["id"])
    if not recs or len(recs) < 8:
        review.append(f"{matchup} ({game_date}): box score unavailable/incomplete - will retry")
        return graded

    for p in plays:
        who = f"{p['player']} {p['side']} {p['line']} {p['market']}"
        status_f, rec = find_player(recs, p["player"])
        if status_f == "none":
            apply_result(p, "VOID", None, "DNP")
            graded.append(p)
            continue
        if status_f == "ambiguous" or rec is None:
            review.append(f"{who}: could not match player in box score")
            continue
        mins = player_minutes(sport, rec)
        if rec["dnp"] or (mins is not None and mins <= 0):
            apply_result(p, "VOID", None, "DNP")
            graded.append(p)
            continue
        actual = compute_actual(sport, p["market"], rec)
        if actual is None:
            review.append(f"{who}: stat not found in box score (labels: {sorted(rec['label'])[:14]})")
            continue
        try:
            line = float(p["line"])
        except ValueError:
            review.append(f"{who}: bad line")
            continue
        apply_result(p, settle(p["side"], line, actual), actual)
        graded.append(p)
    return graded


# -----------------------------------------------------------------------------
# Summary / Discord
# -----------------------------------------------------------------------------


def summarize(rows: List[Dict[str, str]]) -> Dict[str, float]:
    s = {"w": 0, "l": 0, "p": 0, "v": 0, "units": 0.0, "dollars": 0.0, "risk": 0.0}
    for r in rows:
        st = (r.get("status") or "").upper()
        if st not in ("WIN", "LOSS", "PUSH", "VOID"):
            continue
        s[{"WIN": "w", "LOSS": "l", "PUSH": "p", "VOID": "v"}[st]] += 1
        try:
            s["units"] += float(r.get("pnl_units") or 0)
            s["dollars"] += float(r.get("pnl_dollars") or 0)
            if st in ("WIN", "LOSS"):
                s["risk"] += float(r.get("stake_units") or 0)
        except ValueError:
            pass
    return s


def fmt_summary(s: Dict[str, float]) -> Tuple[str, str, str, str]:
    record = f"{int(s['w'])}-{int(s['l'])}-{int(s['p'])}" + (f" ({int(s['v'])} void)" if s["v"] else "")
    roi = (s["units"] / s["risk"] * 100.0) if s["risk"] > 0 else 0.0
    return record, f"{s['units']:+.2f}u", f"{'+' if s['dollars'] >= 0 else '-'}${abs(s['dollars']):.2f}", f"{roi:+.1f}%"


def build_recap(graded: List[Dict[str, str]], all_rows: List[Dict[str, str]], review: List[str]) -> Dict[str, Any]:
    s = summarize(graded)
    record, units, dollars, roi = fmt_summary(s)
    dates = sorted({r["game_date"] for r in graded})
    title_dates = dates[0] if len(dates) == 1 else f"{dates[0]} to {dates[-1]}" if dates else ""
    color = 0x2ECC71 if s["units"] > 0 else (0xE74C3C if s["units"] < 0 else 0x95A5A6)

    lines = []
    icon = {"WIN": "\u2705", "LOSS": "\u274C", "PUSH": "\u2796", "VOID": "\u26AA"}
    for r in sorted(graded, key=lambda x: float(x.get("pnl_units") or 0), reverse=True)[:20]:
        mlabel = C.SPORTS[r["sport"]]["markets"].get(r["market"], r["market"])
        lines.append(f"{icon.get(r['status'], '')} {r['player']} {r['side']} {r['line']} {mlabel} "
                     f"({r['actual_stat']}) {float(r.get('pnl_units') or 0):+.2f}u")
    if len(graded) > 20:
        lines.append(f"... and {len(graded) - 20} more")

    fields = [
        {"name": "Record", "value": record, "inline": True},
        {"name": "Units", "value": units, "inline": True},
        {"name": "Dollars", "value": dollars, "inline": True},
        {"name": "ROI", "value": roi, "inline": True},
    ]
    for sp in C.SPORTS:
        sub = [r for r in graded if r["sport"] == sp]
        if sub:
            rec_s, u_s, d_s, roi_s = fmt_summary(summarize(sub))
            fields.append({"name": f"{C.SPORTS[sp]['emoji']} {sp}", "value": f"{rec_s} | {u_s} | {d_s} | {roi_s}", "inline": False})
    at = fmt_summary(summarize(all_rows))
    fields.append({"name": "All-time", "value": f"{at[0]} | {at[1]} | {at[2]} | ROI {at[3]}", "inline": False})
    if review:
        fields.append({"name": f"Needs review ({len(review)})", "value": C.trim("\n".join(review[:8]), 1000), "inline": False})
    return {
        "title": f"\U0001F4CA Grading recap - {title_dates}",
        "description": C.trim("\n".join(lines), 4000),
        "color": color,
        "fields": fields,
        "footer": {"text": "Devig Machine 2.0 | ROI = units won / units staked (W+L)"},
        "timestamp": C.iso_z(C.utc_now()),
    }


# -----------------------------------------------------------------------------
# Main
# -----------------------------------------------------------------------------


def main() -> int:
    dry_run = C.env_flag("DRY_RUN")
    try:
        rows = C.read_log()
    except Exception as e:
        print(f"::error::Could not read {C.LOG_PATH}: {e}")
        return 1

    grade_today = C.env_flag("GRADE_TODAY")
    today_ct = dt.datetime.now(C.CT).date()
    today_str = today_ct.strftime("%Y-%m-%d")
    pending = [r for r in rows
               if (r.get("status") or "").strip().upper() == "PENDING"
               and r.get("sport") in C.SPORTS
               and r.get("game_date")
               and (r["game_date"] <= today_str if grade_today else r["game_date"] < today_str)]
    C.log(f"Grader start | today(CT)={today_str} | rows={len(rows)} | pending to grade={len(pending)} "
          f"| include_today={grade_today} | dry_run={dry_run}")
    if not pending:
        return 0

    groups: Dict[Tuple[str, str, str], List[Dict[str, str]]] = collections.defaultdict(list)
    for r in pending:
        groups[(r["sport"], r["game_date"], r["matchup"])].append(r)

    graded: List[Dict[str, str]] = []
    review: List[str] = []
    stats: collections.Counter = collections.Counter()
    for (sport, gdate, matchup), plays in sorted(groups.items()):
        try:
            graded.extend(grade_group(sport, gdate, matchup, plays, today_ct, review, stats))
        except Exception as e:
            C.log(f"  error grading {matchup} ({gdate}): {type(e).__name__}: {e}")
            traceback.print_exc()
            review.append(f"{matchup} ({gdate}): grader error {type(e).__name__}")

    C.log("---- grading summary ----")
    for k in sorted(stats):
        C.log(f"  {k}: {stats[k]}")
    C.log(f"  graded: {len(graded)} | still pending (review/not final): {len(pending) - len(graded)}")
    for r in graded:
        C.log(f"  {r['status']:<5} {r['sport']} {r['player']} {r['side']} {r['line']} {r['market']} "
              f"actual={r['actual_stat']} pnl={r['pnl_units']}u")
    for line in review:
        C.log(f"  REVIEW: {line}")

    if not graded and not review:
        return 0
    if dry_run:
        C.log("DRY_RUN=true -> not writing CSV, not sending Discord.")
        return 0

    if graded:
        try:
            C.write_log(rows)  # graded dicts are the same objects as in `rows`
            C.log(f"Updated {C.LOG_PATH}")
        except Exception as e:
            print(f"::error::Failed to write {C.LOG_PATH}: {e}")
            return 1
        C.post_discord([build_recap(graded, rows, review)])
    elif review:
        C.post_discord([{
            "title": "\U0001F4CA Grader: nothing graded",
            "description": C.trim("\n".join(review[:10]), 3500),
            "color": 0x95A5A6,
            "footer": {"text": "Devig Machine 2.0"},
        }])
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc()
        sys.exit(1)
