import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import pandas as pd
import requests
import streamlit as st
from supabase import Client, create_client

# ==============================================================================
# PAGE CONFIG & STYLING
# ==============================================================================
st.set_page_config(
    page_title="The Big Leagues",
    page_icon="🏆",
    layout="wide",
    initial_sidebar_state="collapsed",
)

st.markdown(
    """
    <style>
    .stApp { background-color: #0e1117; color: #fafafa; }
    .game-card {
        background: #161b22;
        border: 1px solid #30363d;
        border-radius: 12px;
        padding: 14px 16px;
        margin-bottom: 10px;
    }
    .badge-open { background: #1f6feb; color: #fff; padding: 2px 8px; border-radius: 6px; font-size: 12px; font-weight: 600; }
    .badge-locked { background: #d29922; color: #000; padding: 2px 8px; border-radius: 6px; font-size: 12px; font-weight: 600; }
    .badge-final { background: #238636; color: #fff; padding: 2px 8px; border-radius: 6px; font-size: 12px; font-weight: 600; }
    </style>
    """,
    unsafe_allow_html=True,
)

SPORT_KEYS = {
    "NFL": "americanfootball_nfl",
    "NCAAF": "americanfootball_ncaaf",
    "NBA": "basketball_nba",
    "NCAAB": "basketball_ncaab",
    "MLB": "baseball_mlb",
    "NHL": "icehockey_nhl",
}

TOURNAMENT_ONLY_MODES = {"NBA Playoffs", "MLB Playoffs", "March Madness"}


# ==============================================================================
# SUPABASE STORAGE & SCHEMA NORMALIZATION
# ==============================================================================
@st.cache_resource
def get_supabase() -> Client:
    return create_client(st.secrets["SUPABASE_URL"], st.secrets["SUPABASE_KEY"])


def default_league_template(code: str) -> Dict[str, Any]:
    return {
        "invite_code": code.upper(),
        "league_name": "The Big Leagues",
        "settings": {
            "sport": "NFL",
            "mode": "Football (Regular Season -> Merged Playoffs)",
            "starting_points": 200.0,
            "min_bet": 5.0,
            "max_bet": 9999.0,
            "win_multiplier": 1.91,
            "missed_game_penalty": 10.0,
            "use_divisions": True,
            "num_divisions": 3,
            "qualification_mode": "Top N per Division",
            "playoff_qualifiers_count": 3,
            "reset_playoff_points": True,
            "playoff_reset_points": 300.0,
            "phase": "Regular Season",
        },
        "players": {
            "Garrett Porto": {
                "pin": "1111",
                "division": "Division 1",
                "points": 200.0,
                "eliminated": False,
            }
        },
        "games": {},
        "bets": [],
        "penalties_applied": [],
    }


def normalize_league(code: str, raw_data: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    base = default_league_template(code)
    if not isinstance(raw_data, dict):
        return base

    merged = dict(base)
    merged.update({k: v for k, v in raw_data.items() if v is not None})

    merged_settings = dict(base["settings"])
    if isinstance(raw_data.get("settings"), dict):
        merged_settings.update(raw_data["settings"])
    merged["settings"] = merged_settings

    merged["players"] = (
        raw_data.get("players")
        if isinstance(raw_data.get("players"), dict)
        else base["players"]
    )
    merged["games"] = (
        raw_data.get("games") if isinstance(raw_data.get("games"), dict) else {}
    )
    merged["bets"] = (
        raw_data.get("bets") if isinstance(raw_data.get("bets"), list) else []
    )
    merged["penalties_applied"] = (
        raw_data.get("penalties_applied")
        if isinstance(raw_data.get("penalties_applied"), list)
        else []
    )
    merged["invite_code"] = code.upper()
    return merged


def load_league(code: str) -> Optional[Dict[str, Any]]:
    sb = get_supabase()
    res = (
        sb.table("pool_store")
        .select("data")
        .eq("invite_code", code.upper())
        .execute()
    )
    if res.data:
        raw = res.data[0].get("data")
        parsed = json.loads(raw) if isinstance(raw, str) else raw
        return normalize_league(code, parsed)
    return None


def save_league(code: str, data: Dict[str, Any]) -> None:
    sb = get_supabase()
    sb.table("pool_store").upsert(
        {
            "invite_code": code.upper(),
            "data": data,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
    ).execute()


def is_tournament_mode(settings: Dict[str, Any]) -> bool:
    return settings.get("mode") in TOURNAMENT_ONLY_MODES


# ==============================================================================
# TIME, ODDS, CONFLICT CHECKS, GRADING & STANDINGS
# ==============================================================================
def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def parse_iso(ts: str) -> datetime:
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def game_has_started(game: Dict[str, Any]) -> bool:
    if not game or game.get("status") in ("Locked", "Final"):
        return True
    commence = game.get("commence_time")
    if not commence:
        return False
    try:
        return now_utc() >= parse_iso(commence)
    except Exception:
        return False


def format_kickoff(ts: str) -> str:
    try:
        return parse_iso(ts).astimezone().strftime("%a %b %d, %I:%M %p")
    except Exception:
        return ts


def classify_pick_side(game: Dict[str, Any], pick: str) -> str:
    away_team = game.get("away_team", "")
    home_team = game.get("home_team", "")
    if pick.startswith(f"{away_team} ("):
        return "AWAY"
    if pick.startswith(f"{home_team} ("):
        return "HOME"
    if pick.startswith("OVER "):
        return "OVER"
    if pick.startswith("UNDER "):
        return "UNDER"
    return "UNKNOWN"


def has_opposite_bet(
    league: Dict[str, Any], player: str, game_id: str, new_pick: str
) -> Optional[str]:
    game = league["games"].get(game_id, {})
    new_side = classify_pick_side(game, new_pick)
    opposite_map = {"AWAY": "HOME", "HOME": "AWAY", "OVER": "UNDER", "UNDER": "OVER"}
    forbidden_side = opposite_map.get(new_side)

    for b in league.get("bets", []):
        if b["player"] != player or b.get("status") in ("PENALTY", "CANCELLED"):
            continue
        if b.get("type", "single") == "single" and b.get("game_id") == game_id:
            existing_side = classify_pick_side(game, b["pick"])
            if existing_side == forbidden_side:
                return f"You already have {b['pick']} on this game. Cancel that pick before kickoff if you want to switch sides."
        if b.get("type") == "parlay":
            for leg in b.get("legs", []):
                if leg.get("game_id") == game_id:
                    existing_side = classify_pick_side(game, leg["pick"])
                    if existing_side == forbidden_side:
                        return f"Your parlay already has {leg['pick']} on this game. Cancel that parlay before kickoff to switch sides."
    return None


def fetch_odds_games(sport_label: str) -> List[Dict[str, Any]]:
    api_key = st.secrets.get("ODDS_API_KEY", "")
    if not api_key:
        raise RuntimeError("Missing ODDS_API_KEY in Streamlit Secrets.")
    sport_key = SPORT_KEYS.get(sport_label, "americanfootball_nfl")
    resp = requests.get(
        f"https://api.the-odds-api.com/v4/sports/{sport_key}/odds",
        params={
            "apiKey": api_key,
            "regions": "us",
            "markets": "spreads,totals",
            "oddsFormat": "american",
        },
        timeout=15,
    )
    resp.raise_for_status()
    raw_events = resp.json()

    games = []
    for ev in raw_events:
        home = ev.get("home_team", "Home")
        away = ev.get("away_team", "Away")
        home_spread = 0.0
        away_spread = 0.0
        total_line = 45.5
        books = ev.get("bookmakers", [])
        if books:
            for m in books[0].get("markets", []):
                if m.get("key") == "spreads":
                    for o in m.get("outcomes", []):
                        if o.get("name") == home:
                            home_spread = float(o.get("point", 0.0))
                        elif o.get("name") == away:
                            away_spread = float(o.get("point", 0.0))
                elif m.get("key") == "totals" and m.get("outcomes"):
                    total_line = float(m["outcomes"][0].get("point", 45.5))
        games.append(
            {
                "id": ev.get("id"),
                "away_team": away,
                "home_team": home,
                "commence_time": ev.get("commence_time", now_utc().isoformat()),
                "away_spread": away_spread,
                "home_spread": home_spread,
                "total_line": total_line,
                "status": "Open",
                "away_score": None,
                "home_score": None,
            }
        )
    return games


def evaluate_pick(game: Dict[str, Any], pick: str) -> str:
    away_score = float(game["away_score"])
    home_score = float(game["home_score"])
    away_team = game["away_team"]
    home_team = game["home_team"]
    away_spread = float(game.get("away_spread", 0.0))
    home_spread = float(game.get("home_spread", 0.0))
    total_line = float(game.get("total_line", 0.0))

    if pick == f"{away_team} ({away_spread:+g})":
        diff = (away_score + away_spread) - home_score
        return "WIN" if diff > 0 else ("LOSS" if diff < 0 else "PUSH")
    if pick == f"{home_team} ({home_spread:+g})":
        diff = (home_score + home_spread) - away_score
        return "WIN" if diff > 0 else ("LOSS" if diff < 0 else "PUSH")
    total_pts = away_score + home_score
    if pick == f"OVER {total_line:g}":
        return "WIN" if total_pts > total_line else ("LOSS" if total_pts < total_line else "PUSH")
    if pick == f"UNDER {total_line:g}":
        return "WIN" if total_pts < total_line else ("LOSS" if total_pts > total_line else "PUSH")
    return "PUSH"


def grade_game(league: Dict[str, Any], game_id: str) -> Dict[str, Any]:
    game = league["games"][game_id]
    settings = league["settings"]
    mult = float(settings.get("win_multiplier", 1.91))
    penalty = float(settings.get("missed_game_penalty", 10.0))
    players = league["players"]

    players_who_bet = set()

    for bet in league["bets"]:
        if bet.get("status") in ("PENALTY", "CANCELLED"):
            continue

        if bet.get("type", "single") == "single" and bet.get("game_id") == game_id:
            players_who_bet.add(bet["player"])
            if bet.get("status") == "Pending":
                outcome = evaluate_pick(game, bet["pick"])
                bet["status"] = outcome
                wager = float(bet["wager"])
                pname = bet["player"]
                if pname in players:
                    if outcome == "WIN":
                        payout = round(wager * mult, 2)
                        bet["payout"] = payout
                        players[pname]["points"] = round(players[pname]["points"] + payout, 2)
                    elif outcome == "PUSH":
                        bet["payout"] = wager
                        players[pname]["points"] = round(players[pname]["points"] + wager, 2)
                    else:
                        bet["payout"] = 0.0

        elif bet.get("type") == "parlay":
            for leg in bet.get("legs", []):
                if leg.get("game_id") == game_id:
                    players_who_bet.add(bet["player"])
                    if leg.get("status") == "Pending":
                        leg["status"] = evaluate_pick(game, leg["pick"])

            if bet.get("status") == "Pending":
                leg_statuses = [l.get("status") for l in bet.get("legs", [])]
                pname = bet["player"]
                wager = float(bet["wager"])
                if "LOSS" in leg_statuses:
                    bet["status"] = "LOSS"
                    bet["payout"] = 0.0
                elif "Pending" not in leg_statuses:
                    win_legs = sum(1 for st_val in leg_statuses if st_val == "WIN")
                    if win_legs == 0:
                        bet["status"] = "PUSH"
                        bet["payout"] = wager
                        if pname in players:
                            players[pname]["points"] = round(players[pname]["points"] + wager, 2)
                    else:
                        bet["status"] = "WIN"
                        payout = round(wager * (mult ** win_legs), 2)
                        bet["payout"] = payout
                        if pname in players:
                            players[pname]["points"] = round(players[pname]["points"] + payout, 2)

    pen_key = f"pen_{game_id}"
    if pen_key not in league.setdefault("penalties_applied", []) and penalty > 0:
        for pname, pdata in players.items():
            if pdata.get("eliminated"):
                continue
            if pname not in players_who_bet:
                pdata["points"] = round(pdata["points"] - penalty, 2)
                league["bets"].append(
                    {
                        "id": f"{pen_key}_{pname}",
                        "type": "penalty",
                        "player": pname,
                        "game_id": game_id,
                        "matchup": f"{game['away_team']} @ {game['home_team']}",
                        "pick": "MISSED GAME PENALTY",
                        "wager": penalty,
                        "payout": -penalty,
                        "status": "PENALTY",
                        "timestamp": now_utc().isoformat(),
                    }
                )
        league["penalties_applied"].append(pen_key)

    game["status"] = "Final"
    return league


def get_standings_df(league: Dict[str, Any]) -> pd.DataFrame:
    rows = []
    bets = league.get("bets", [])
    for pname, pdata in league.get("players", {}).items():
        pbets = [b for b in bets if b["player"] == pname and b.get("status") != "CANCELLED"]
        w = sum(1 for b in pbets if b.get("status") == "WIN")
        l = sum(1 for b in pbets if b.get("status") == "LOSS")
        p = sum(1 for b in pbets if b.get("status") == "PUSH")
        missed = sum(1 for b in pbets if b.get("status") == "PENALTY")
        pending = sum(float(b["wager"]) for b in pbets if b.get("status") == "Pending")
        pts = float(pdata.get("points", 0.0))
        rows.append(
            {
                "Player": pname,
                "Division": pdata.get("division", "Division 1"),
                "Points": round(pts, 2),
                "In Play": round(pending, 2),
                "Total Equity": round(pts + pending, 2),
                "Record": f"{w}-{l}-{p}",
                "Missed": missed,
                "Status": "Eliminated" if pdata.get("eliminated") else "Active",
            }
        )
    df = pd.DataFrame(rows)
    if not df.empty:
        df = df.sort_values(by=["Total Equity", "Points"], ascending=False).reset_index(drop=True)
        df.index = df.index + 1
    return df


def merge_into_playoff_pool(league: Dict[str, Any]) -> Dict[str, Any]:
    settings = league["settings"]
    df = get_standings_df(league)
    if df.empty:
        return league

    n_qual = int(settings.get("playoff_qualifiers_count", 3))
    qualifiers = set()

    if settings.get("use_divisions", True) and settings.get("qualification_mode") == "Top N per Division":
        for _, grp in df.groupby("Division"):
            qualifiers.update(grp.head(n_qual)["Player"].tolist())
    else:
        qualifiers.update(df.head(n_qual)["Player"].tolist())

    do_reset = bool(settings.get("reset_playoff_points", True))
    reset_amt = float(settings.get("playoff_reset_points", 300.0))

    for pname, pdata in league["players"].items():
        if pname in qualifiers:
            pdata["eliminated"] = False
            pdata["division"] = "Playoff Pool"
            if do_reset:
                pdata["points"] = reset_amt
        else:
            pdata["eliminated"] = True

    settings["use_divisions"] = False
    settings["phase"] = "Playoffs (Merged Pool)"
    return league


# ==============================================================================
# LOAD LEAGUE & AUTH
# ==============================================================================
if "league_code" not in st.session_state:
    st.session_state.league_code = "NFL2026"
if "current_user" not in st.session_state:
    st.session_state.current_user = None
if "is_admin" not in st.session_state:
    st.session_state.is_admin = False
if "parlay_slip" not in st.session_state:
    st.session_state.parlay_slip = []

league = load_league(st.session_state.league_code)
if league is None:
    league = default_league_template(st.session_state.league_code)
    save_league(st.session_state.league_code, league)

top_l, top_r = st.columns([3, 1])
with top_l:
    st.title(f"🏆 {league.get('league_name', 'The Big Leagues')}")
with top_r:
    code_val = st.text_input("League Code", value=st.session_state.league_code).strip().upper()
    if code_val and code_val != st.session_state.league_code:
        st.session_state.league_code = code_val
        st.session_state.current_user = None
        st.session_state.is_admin = False
        st.session_state.parlay_slip = []
        st.rerun()

if st.session_state.current_user is None and not st.session_state.is_admin:
    t_in, t_join, t_adm = st.tabs(["Player Login", "Join League", "Commissioner"])
    with t_in:
        names = sorted(list(league["players"].keys()))
        who = st.selectbox("Player", names)
        pin = st.text_input("4-Digit PIN", type="password", max_chars=4)
        if st.button("Sign In", type="primary"):
            if who and league["players"][who]["pin"] == pin:
                st.session_state.current_user = who
                st.rerun()
            st.error("Wrong PIN.")
    with t_join:
        new_name = st.text_input("Your Name")
        new_pin = st.text_input("Choose 4-Digit PIN", type="password", max_chars=4)
        settings = league["settings"]
        if is_tournament_mode(settings) or not settings.get("use_divisions", True):
            div_choice = "Playoff Pool" if settings.get("phase", "").startswith("Playoffs") else "Open Pool"
        else:
            div_choice = st.selectbox(
                "Division",
                [f"Division {i}" for i in range(1, int(settings.get("num_divisions", 3)) + 1)],
            )
        if st.button("Join"):
            clean = new_name.strip()
            if not clean or len(new_pin) != 4 or not new_pin.isdigit():
                st.error("Enter a name and 4-digit PIN.")
            elif clean in league["players"]:
                st.error("Name already exists.")
            else:
                league["players"][clean] = {
                    "pin": new_pin,
                    "division": div_choice,
                    "points": float(settings.get("starting_points", 200.0)),
                    "eliminated": False,
                }
                save_league(st.session_state.league_code, league)
                st.session_state.current_user = clean
                st.rerun()
    with t_adm:
        adm_pin = st.text_input("Commissioner PIN", type="password")
        if st.button("Unlock"):
            if adm_pin == str(st.secrets.get("COMMISSIONER_PIN", "2468")):
                st.session_state.is_admin = True
                st.rerun()
            st.error("Wrong Commissioner PIN.")
    st.stop()

# Header bar
s = league["settings"]
h1, h2, h3 = st.columns([4, 1, 1])
with h1:
    user_label = st.session_state.current_user or "Commissioner"
    st.caption(
        f"User: **{user_label}** | Mode: **{s.get('mode')}** | Phase: **{s.get('phase', 'Regular Season')}**"
    )
with h2:
    if not st.session_state.is_admin and st.button("Admin"):
        st.session_state.show_admin_prompt = True
with h3:
    if st.button("Log Out"):
        st.session_state.current_user = None
        st.session_state.is_admin = False
        st.session_state.parlay_slip = []
        st.rerun()

if not st.session_state.is_admin and st.session_state.get("show_admin_prompt"):
    ap = st.text_input("Enter Commissioner PIN", type="password", key="hdr_adm_pin")
    if st.button("Verify PIN"):
        if ap == str(st.secrets.get("COMMISSIONER_PIN", "2468")):
            st.session_state.is_admin = True
            st.session_state.show_admin_prompt = False
            st.rerun()
        st.error("Invalid PIN.")

tab_names = ["🎯 Bet Every Game", "📊 Standings", "👀 Public Picks"]
if st.session_state.is_admin:
    tab_names.append("⚙️ Admin")
tabs = st.tabs(tab_names)

# ==============================================================================
# TAB 1: FLAT-OUT BET EVERY GAME (SINGLES + PARLAY + CANCEL BEFORE KICKOFF)
# ==============================================================================
with tabs[0]:
    if st.session_state.current_user:
        me = league["players"][st.session_state.current_user]
        in_play = sum(
            float(b["wager"])
            for b in league["bets"]
            if b["player"] == st.session_state.current_user and b.get("status") == "Pending"
        )
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Points", f"{float(me['points']):,.2f}")
        c2.metric("In Play", f"{in_play:,.2f}")
        c3.metric("Group", me.get("division", "Open Pool"))
        c4.metric("Missed Penalty", f"-{float(s.get('missed_game_penalty', 10.0)):,.2f}")
        if me.get("eliminated"):
            st.warning("Eliminated from playoff contention.")

    games = sorted(league.get("games", {}).values(), key=lambda x: x.get("commence_time", ""))
    min_bet = float(s.get("min_bet", 5.0))
    max_bet = float(s.get("max_bet", 9999.0))
    mult = float(s.get("win_multiplier", 1.91))

    if st.session_state.current_user and st.session_state.parlay_slip:
        with st.container():
            st.subheader(f"🎟️ Parlay Slip ({len(st.session_state.parlay_slip)} Legs)")
            valid_slip = []
            for idx, leg in enumerate(st.session_state.parlay_slip):
                g_obj = league["games"].get(leg["game_id"], {})
                if game_has_started(g_obj):
                    st.warning(f"Removed {leg['pick']} (game already started).")
                    continue
                valid_slip.append(leg)
                sc1, sc2 = st.columns([5, 1])
                sc1.write(f"• **{leg['matchup']}** — `{leg['pick']}`")
                if sc2.button("Remove", key=f"rm_leg_{idx}"):
                    st.session_state.parlay_slip.pop(idx)
                    st.rerun()
            st.session_state.parlay_slip = valid_slip

            if len(st.session_state.parlay_slip) >= 2:
                parlay_mult = round(mult ** len(st.session_state.parlay_slip), 2)
                avail_p = float(league["players"][st.session_state.current_user]["points"])
                pc1, pc2, pc3 = st.columns([2, 2, 2])
                p_wager = pc1.number_input(
                    "Parlay Wager",
                    min_value=0.0,
                    max_value=max(avail_p, 0.0),
                    value=min(min_bet, max(avail_p, 0.0)),
                    step=5.0,
                    key="parlay_wager_input",
                )
                pc2.metric("Parlay Payout", f"{round(p_wager * parlay_mult, 2):,.2f} pts ({parlay_mult}x)")
                with pc3:
                    st.write("")
                    if st.button("Lock Parlay", type="primary", key="lock_parlay_btn"):
                        cur_a = float(league["players"][st.session_state.current_user]["points"])
                        conflict_msg = None
                        for l_item in st.session_state.parlay_slip:
                            if game_has_started(league["games"].get(l_item["game_id"], {})):
                                conflict_msg = f"{l_item['matchup']} already started."
                                break
                            c_err = has_opposite_bet(
                                league, st.session_state.current_user, l_item["game_id"], l_item["pick"]
                            )
                            if c_err:
                                conflict_msg = c_err
                                break
                        if conflict_msg:
                            st.error(conflict_msg)
                        elif p_wager < min_bet or p_wager > max_bet:
                            st.error(f"Wager must be {min_bet}–{max_bet}.")
                        elif p_wager > cur_a:
                            st.error("Not enough points.")
                        else:
                            league["players"][st.session_state.current_user]["points"] = round(
                                cur_a - p_wager, 2
                            )
                            summary_str = " + ".join(x["pick"] for x in st.session_state.parlay_slip)
                            league["bets"].append(
                                {
                                    "id": f"par_{st.session_state.current_user}_{len(league['bets'])+1}",
                                    "type": "parlay",
                                    "player": st.session_state.current_user,
                                    "game_id": "PARLAY",
                                    "matchup": f"{len(st.session_state.parlay_slip)}-Leg Parlay",
                                    "pick": summary_str,
                                    "legs": [
                                        {
                                            "game_id": x["game_id"],
                                            "matchup": x["matchup"],
                                            "pick": x["pick"],
                                            "status": "Pending",
                                        }
                                        for x in st.session_state.parlay_slip
                                    ],
                                    "wager": round(p_wager, 2),
                                    "payout": 0.0,
                                    "status": "Pending",
                                    "timestamp": now_utc().isoformat(),
                                }
                            )
                            st.session_state.parlay_slip = []
                            save_league(st.session_state.league_code, league)
                            st.rerun()
            else:
                st.caption("Add at least 2 picks to lock a parlay (or click Clear Slip).")
                if st.button("Clear Slip"):
                    st.session_state.parlay_slip = []
                    st.rerun()
            st.divider()

    if st.session_state.current_user:
        my_pending = [
            b
            for b in league.get("bets", [])
            if b["player"] == st.session_state.current_user and b.get("status") == "Pending"
        ]
        if my_pending:
            with st.expander(f"📋 My Active Picks ({len(my_pending)}) — Cancel Before Kickoff"):
                for b in my_pending:
                    if b.get("type") == "parlay":
                        can_cancel = all(
                            not game_has_started(league["games"].get(lg["game_id"], {}))
                            for lg in b.get("legs", [])
                        )
                    else:
                        can_cancel = not game_has_started(league["games"].get(b["game_id"], {}))

                    ac1, ac2 = st.columns([4, 1])
                    ac1.write(f"**{b['matchup']}**: `{b['pick']}` — Wager: **{b['wager']} pts**")
                    if can_cancel:
                        if ac2.button("Cancel & Refund", key=f"can_{b['id']}"):
                            b["status"] = "CANCELLED"
                            league["players"][st.session_state.current_user]["points"] = round(
                                float(league["players"][st.session_state.current_user]["points"])
                                + float(b["wager"]),
                                2,
                            )
                            save_league(st.session_state.league_code, league)
                            st.rerun()
                    else:
                        ac2.caption("🔒 Locked")

    if not games:
        st.info("No games loaded yet.")
    else:
        if st.session_state.current_user:
            covered_gids = set()
            for b in league["bets"]:
                if b["player"] == st.session_state.current_user and b.get("status") not in ("PENALTY", "CANCELLED"):
                    if b.get("type") == "parlay":
                        for lg in b.get("legs", []):
                            covered_gids.add(lg["game_id"])
                    else:
                        covered_gids.add(b["game_id"])
            missing = [g for g in games if not game_has_started(g) and g["id"] not in covered_gids]
            if missing:
                st.warning(
                    f"You have {len(missing)} open game(s) without a pick. Missed games deduct {s.get('missed_game_penalty', 10.0)} pts."
                )

        for g in games:
            gid = g["id"]
            started = game_has_started(g)
            badge = g.get("status", "Open")
            if started and badge == "Open":
                badge = "Locked"

            st.markdown(
                f"<div class='game-card'><b>{g['away_team']} @ {g['home_team']}</b> "
                f"<span class='badge-{badge.lower()}'>{badge.upper()}</span><br>"
                f"<small>{format_kickoff(g.get('commence_time', ''))}</small></div>",
                unsafe_allow_html=True,
            )
            if badge == "Final":
                st.write(f"Final: {g['away_team']} {g['away_score']} — {g['home_team']} {g['home_score']}")

            if st.session_state.current_user:
                mine = [
                    b
                    for b in league["bets"]
                    if b["player"] == st.session_state.current_user
                    and b.get("status") not in ("PENALTY", "CANCELLED")
                    and (
                        b.get("game_id") == gid
                        or any(lg.get("game_id") == gid for lg in b.get("legs", []))
                    )
                ]
                for b in mine:
                    st.success(f"Active: **{b['pick']}** | Wager: **{b['wager']}** | {b['status']}")

                if not started and not league["players"][st.session_state.current_user].get("eliminated"):
                    a_sp = float(g.get("away_spread", 0.0))
                    h_sp = float(g.get("home_spread", 0.0))
                    tot = float(g.get("total_line", 45.5))
                    opts = [
                        f"{g['away_team']} ({a_sp:+g})",
                        f"{g['home_team']} ({h_sp:+g})",
                        f"OVER {tot:g}",
                        f"UNDER {tot:g}",
                    ]
                    p1, p2, p3, p4 = st.columns([3, 2, 2, 2])
                    pick = p1.selectbox("Pick", opts, key=f"pk_{gid}")
                    avail = float(league["players"][st.session_state.current_user]["points"])
                    wager = p2.number_input(
                        "Wager",
                        min_value=0.0,
                        max_value=max(avail, 0.0),
                        value=min(min_bet, max(avail, 0.0)),
                        step=5.0,
                        key=f"wg_{gid}",
                    )
                    with p3:
                        st.write("")
                        st.write("")
                        if st.button(f"Lock ({round(wager * mult, 2)} ret)", key=f"sb_{gid}"):
                            cur_avail = float(league["players"][st.session_state.current_user]["points"])
                            opp_err = has_opposite_bet(
                                league, st.session_state.current_user, gid, pick
                            )
                            if game_has_started(g):
                                st.error("Game already started.")
                            elif opp_err:
                                st.error(opp_err)
                            elif wager < min_bet or wager > max_bet:
                                st.error(f"Wager must be {min_bet}–{max_bet}.")
                            elif wager > cur_avail:
                                st.error("Not enough points.")
                            else:
                                league["players"][st.session_state.current_user]["points"] = round(
                                    cur_avail - wager, 2
                                )
                                league["bets"].append(
                                    {
                                        "id": f"b_{gid}_{st.session_state.current_user}_{len(league['bets'])+1}",
                                        "type": "single",
                                        "player": st.session_state.current_user,
                                        "game_id": gid,
                                        "matchup": f"{g['away_team']} @ {g['home_team']}",
                                        "pick": pick,
                                        "wager": round(wager, 2),
                                        "payout": 0.0,
                                        "status": "Pending",
                                        "timestamp": now_utc().isoformat(),
                                    }
                                )
                                save_league(st.session_state.league_code, league)
                                st.rerun()
                    with p4:
                        st.write("")
                        st.write("")
                        if st.button("+ Parlay", key=f"ap_{gid}"):
                            opp_err = has_opposite_bet(
                                league, st.session_state.current_user, gid, pick
                            )
                            new_side = classify_pick_side(g, pick)
                            opp_map = {"AWAY": "HOME", "HOME": "AWAY", "OVER": "UNDER", "UNDER": "OVER"}
                            slip_conflict = any(
                                x["game_id"] == gid
                                and (
                                    x["pick"] == pick
                                    or classify_pick_side(g, x["pick"]) == opp_map.get(new_side)
                                )
                                for x in st.session_state.parlay_slip
                            )
                            if opp_err:
                                st.error(opp_err)
                            elif slip_conflict:
                                st.error("Duplicate or opposite-side pick already in your parlay slip.")
                            else:
                                st.session_state.parlay_slip.append(
                                    {
                                        "game_id": gid,
                                        "matchup": f"{g['away_team']} @ {g['home_team']}",
                                        "pick": pick,
                                    }
                                )
                                st.rerun()

# ==============================================================================
# TAB 2: STANDINGS
# ==============================================================================
with tabs[1]:
    df = get_standings_df(league)
    if df.empty:
        st.info("No players yet.")
    elif not is_tournament_mode(s) and s.get("use_divisions", True):
        st.subheader("Overall Standings")
        st.dataframe(df, use_container_width=True)
        st.subheader("By Division")
        divs = sorted(df["Division"].unique())
        cols = st.columns(len(divs))
        for i, d in enumerate(divs):
            with cols[i]:
                st.markdown(f"**{d}**")
                st.dataframe(df[df["Division"] == d].drop(columns=["Division"]), use_container_width=True)
    else:
        st.subheader("Tournament / Playoff Pool Leaderboard")
        st.dataframe(df.drop(columns=["Division"]), use_container_width=True)

# ==============================================================================
# TAB 3: PUBLIC PICKS (ALWAYS HIDDEN BEFORE KICKOFF, VISIBLE ONCE STARTED)
# ==============================================================================
with tabs[2]:
    st.caption("Picks stay hidden until kickoff—once a game starts, all picks for that game reveal automatically.")
    rows = []
    for b in league.get("bets", []):
        if b.get("status") == "CANCELLED":
            continue
        is_mine = b["player"] == st.session_state.current_user
        if b.get("type") == "parlay":
            all_started = all(
                game_has_started(league["games"].get(lg["game_id"], {}))
                for lg in b.get("legs", [])
            )
            can_see = is_mine or all_started
        else:
            g = league["games"].get(b["game_id"], {})
            can_see = is_mine or game_has_started(g)

        rows.append(
            {
                "Player": b["player"],
                "Matchup": b.get("matchup", b["game_id"]),
                "Pick": b["pick"] if can_see else "🔒 Hidden until kickoff",
                "Wager": b["wager"] if can_see else "🔒",
                "Status": b["status"],
                "Payout": b.get("payout", 0.0),
            }
        )
    if rows:
        st.dataframe(pd.DataFrame(rows), use_container_width=True)
    else:
        st.info("No picks yet.")

# ==============================================================================
# TAB 4: ADMIN
# ==============================================================================
if st.session_state.is_admin:
    with tabs[-1]:
        st.success(f"Admin Unlocked — {st.session_state.league_code}")

        backup_csv = pd.DataFrame(league.get("bets", [])).to_csv(index=False).encode("utf-8")
        st.download_button("⬇️ Backup CSV", backup_csv, f"{st.session_state.league_code}.csv", "text/csv")

        st.subheader("1. League Mode, Divisions & Playoff Pool Rules")
        modes = [
            "Football (Regular Season -> Merged Playoffs)",
            "NBA Playoffs",
            "MLB Playoffs",
            "March Madness",
        ]
        c1, c2, c3 = st.columns(3)
        with c1:
            lname = st.text_input("League Name", value=league.get("league_name", "The Big Leagues"))
            sport = st.selectbox(
                "Sport", list(SPORT_KEYS.keys()), index=list(SPORT_KEYS.keys()).index(s.get("sport", "NFL"))
            )
            mode = st.selectbox("Format", modes, index=modes.index(s.get("mode", modes[0])))
            start_pts = st.number_input("Starting Points", value=float(s.get("starting_points", 200.0)), step=10.0)
        with c2:
            min_b = st.number_input("Min Bet", value=float(s.get("min_bet", 5.0)), step=1.0)
            max_b = st.number_input("Max Bet", value=float(s.get("max_bet", 9999.0)), step=50.0)
            mult_v = st.number_input("Win Payout Multiplier", value=float(s.get("win_multiplier", 1.91)), step=0.01)
            pen_v = st.number_input("Penalty / Missed Game", value=float(s.get("missed_game_penalty", 10.0)), step=1.0)
        with c3:
            is_tourney = mode in TOURNAMENT_ONLY_MODES
            use_divs = st.checkbox(
                "Use Divisions (Football Regular Season)",
                value=False if is_tourney else bool(s.get("use_divisions", True)),
                disabled=is_tourney,
            )
            num_divs = st.number_input(
                "Number of Divisions",
                min_value=1,
                max_value=8,
                value=int(s.get("num_divisions", 3)),
                disabled=is_tourney or not use_divs,
            )
            q_modes = ["Top N per Division", "Top N Overall"] if use_divs else ["Top N Overall"]
            q_mode = st.selectbox(
                "Playoff Qualification",
                q_modes,
                index=q_modes.index(s.get("qualification_mode", "Top N Overall")) if s.get("qualification_mode") in q_modes else 0,
                disabled=is_tourney,
            )
            qual_n = st.number_input(
                "Top N Make Playoffs",
                min_value=1,
                max_value=64,
                value=int(s.get("playoff_qualifiers_count", 3)),
                disabled=is_tourney,
            )
            reset_flag = st.checkbox(
                "Reset Points for Playoffs", value=bool(s.get("reset_playoff_points", True)), disabled=is_tourney
            )
            reset_pts = st.number_input(
                "Playoff Reset Points",
                value=float(s.get("playoff_reset_points", 300.0)),
                step=25.0,
                disabled=is_tourney or not reset_flag,
            )

        a1, a2 = st.columns(2)
        with a1:
            if st.button("Save Rules", type="primary"):
                league["league_name"] = lname
                league["settings"].update(
                    {
                        "sport": sport,
                        "mode": mode,
                        "starting_points": start_pts,
                        "min_bet": min_b,
                        "max_bet": max_b,
                        "win_multiplier": mult_v,
                        "missed_game_penalty": pen_v,
                        "use_divisions": False if mode in TOURNAMENT_ONLY_MODES else use_divs,
                        "num_divisions": int(num_divs),
                        "qualification_mode": q_mode,
                        "playoff_qualifiers_count": int(qual_n),
                        "reset_playoff_points": reset_flag,
                        "playoff_reset_points": reset_pts,
                        "phase": "Tournament (All-In)" if mode in TOURNAMENT_ONLY_MODES else s.get("phase", "Regular Season"),
                    }
                )
                save_league(st.session_state.league_code, league)
                st.success("Saved.")
                st.rerun()
        with a2:
            if st.button("Start Playoffs (Merge Pool & Reset Points)", disabled=mode in TOURNAMENT_ONLY_MODES):
                league = merge_into_playoff_pool(league)
                save_league(st.session_state.league_code, league)
                st.success("Qualifiers merged into one Playoff Pool and points reset.")
                st.rerun()

        st.divider()
        st.subheader("2. Roster, Divisions & PIN Resets")
        p_names = sorted(list(league["players"].keys()))
        if p_names:
            sel = st.selectbox("Player", p_names)
            po = league["players"][sel]
            div_opts = [f"Division {i}" for i in range(1, int(s.get("num_divisions", 3)) + 1)] + ["Playoff Pool", "Open Pool"]
            cur_d = po.get("division", "Division 1")
            if cur_d not in div_opts:
                div_opts.append(cur_d)
            r1, r2, r3, r4 = st.columns(4)
            nd = r1.selectbox("Division", div_opts, index=div_opts.index(cur_d))
            np = r2.number_input("Points", value=float(po.get("points", 200.0)), step=5.0)
            npin = r3.text_input("4-Digit PIN", value=po.get("pin", "1111"), max_chars=4)
            nelim = r4.checkbox("Eliminated", value=bool(po.get("eliminated", False)))
            if st.button("Update Player"):
                po.update({"division": nd, "points": round(float(np), 2), "pin": npin, "eliminated": nelim})
                save_league(st.session_state.league_code, league)
                st.success("Updated.")
                st.rerun()

        st.divider()
        st.subheader("3. Odds, Manual Games & Grading")
        oc1, oc2 = st.columns(2)
        with oc1:
            if st.button("📡 Fetch Live Odds"):
                try:
                    fetched = fetch_odds_games(sport)
                    added = 0
                    for g in fetched:
                        if g["id"] not in league["games"]:
                            league["games"][g["id"]] = g
                            added += 1
                    save_league(st.session_state.league_code, league)
                    st.success(f"Added {added} game(s).")
                    st.rerun()
                except Exception as e:
                    st.error(str(e))
        with oc2:
            with st.expander("✍️ Add Manual Game"):
                ma = st.text_input("Away Team", placeholder="Dallas Cowboys")
                mh = st.text_input("Home Team", placeholder="Philadelphia Eagles")
                m1, m2, m3 = st.columns(3)
                mas = m1.number_input("Away Spread", value=3.5, step=0.5)
                mhs = m2.number_input("Home Spread", value=-3.5, step=0.5)
                mtot = m3.number_input("Total", value=47.5, step=0.5)
                mkick = st.text_input("Kickoff (UTC ISO)", value=now_utc().replace(microsecond=0).isoformat())
                if st.button("Add Game"):
                    if ma.strip() and mh.strip():
                        mgid = f"man_{len(league['games'])+1}_{int(now_utc().timestamp())}"
                        league["games"][mgid] = {
                            "id": mgid,
                            "away_team": ma.strip(),
                            "home_team": mh.strip(),
                            "commence_time": mkick.strip(),
                            "away_spread": float(mas),
                            "home_spread": float(mhs),
                            "total_line": float(mtot),
                            "status": "Open",
                            "away_score": None,
                            "home_score": None,
                        }
                        save_league(st.session_state.league_code, league)
                        st.rerun()

        for gid, g in sorted(league.get("games", {}).items(), key=lambda x: x[1].get("commence_time", "")):
            with st.expander(f"{g['away_team']} @ {g['home_team']} [{g.get('status', 'Open')}]"):
                g1, g2, g3, g4 = st.columns([2, 2, 2, 2])
                asc = g1.number_input("Away", min_value=0, value=int(g.get("away_score") or 0), key=f"a_{gid}")
                hsc = g2.number_input("Home", min_value=0, value=int(g.get("home_score") or 0), key=f"h_{gid}")
                with g3:
                    st.write("")
                    st.write("")
                    if st.button("Grade & Apply Penalties", key=f"gr_{gid}"):
                        g["away_score"] = int(asc)
                        g["home_score"] = int(hsc)
                        league = grade_game(league, gid)
                        save_league(st.session_state.league_code, league)
                        st.success("Graded.")
                        st.rerun()
                with g4:
                    st.write("")
                    st.write("")
                    if st.button("🗑️ Delete", key=f"dg_{gid}"):
                        del league["games"][gid]
                        save_league(st.session_state.league_code, league)
                        st.rerun()
