import csv
import io
import json
import os
from datetime import datetime
import psycopg2
import requests
import streamlit as st

SPORT_KEYS = {
    "NFL": "americanfootball_nfl",
    "College Football (NCAAF)": "americanfootball_ncaaf",
    "March Madness / NCAAB": "basketball_ncaab",
}


def get_secret(name: str, default: str = "") -> str:
    try:
        if name in st.secrets:
            return str(st.secrets[name])
    except Exception:
        pass
    return os.environ.get(name, default)


def default_state() -> dict:
    return {
        "settings": {
            "season_name": "The League",
            "invite_code": "PORTO26",
            "sport": "NFL",
            "starting_points": 100.0,
            "playoff_reset_points": 200.0,
            "top_per_division": 3,
            "straight_payout": 1.0,
            "parlay_payout": 2.0,
            "min_bet": 5.0,
            "penalty_per_missed_game": 10.0,
            "rule_mode": "NFL Weekly (Standalone + Sunday Min)",
            "sunday_min_games": 6,
            "free_play_enabled": True,
            "free_play_amount": 100.0,
            "bookmaker": "draftkings",
        },
        "players": {},
        "games": [],
        "bets": [],
    }


def get_db_conn():
    db_url = get_secret("DATABASE_URL")
    if not db_url:
        st.error("Missing DATABASE_URL in Streamlit Secrets.")
        st.stop()
    return psycopg2.connect(db_url, sslmode="require")


def init_and_load_state() -> dict:
    conn = get_db_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS pool_store (
                        pool_id TEXT PRIMARY KEY,
                        payload JSONB NOT NULL,
                        updated_at TIMESTAMPTZ DEFAULT NOW()
                    );
                    """
                )
                cur.execute("SELECT payload FROM pool_store WHERE pool_id = 'main';")
                row = cur.fetchone()
                if row:
                    return row[0] if isinstance(row[0], dict) else json.loads(row[0])
                fresh = default_state()
                cur.execute(
                    "INSERT INTO pool_store (pool_id, payload) VALUES ('main', %s::jsonb);",
                    (json.dumps(fresh),),
                )
                return fresh
    finally:
        conn.close()


def save_state(state: dict) -> None:
    conn = get_db_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO pool_store (pool_id, payload, updated_at)
                    VALUES ('main', %s::jsonb, NOW())
                    ON CONFLICT (pool_id)
                    DO UPDATE SET payload = EXCLUDED.payload, updated_at = NOW();
                    """,
                    (json.dumps(state),),
                )
    finally:
        conn.close()


def fetch_live_odds(api_key: str, sport_label: str, preferred_book: str) -> tuple[list[dict], str]:
    sport_key = SPORT_KEYS[sport_label]
    url = f"https://api.the-odds-api.com/v4/sports/{sport_key}/odds"
    params = {
        "apiKey": api_key.strip(),
        "regions": "us",
        "markets": "spreads,totals",
        "oddsFormat": "american",
    }
    try:
        resp = requests.get(url, params=params, timeout=15)
        resp.raise_for_status()
        events = resp.json()
    except Exception as exc:
        return [], f"API error: {exc}"

    loaded = []
    for ev in events:
        away = ev.get("away_team", "Away")
        home = ev.get("home_team", "Home")
        commence = ev.get("commence_time", "")
        books = ev.get("bookmakers", [])
        chosen = next((b for b in books if b.get("key") == preferred_book), books[0] if books else None)
        if not chosen:
            continue

        away_spread, home_spread, total_pts = None, None, None
        for m in chosen.get("markets", []):
            if m.get("key") == "spreads":
                for out in m.get("outcomes", []):
                    if out.get("name") == away:
                        away_spread = out.get("point")
                    elif out.get("name") == home:
                        home_spread = out.get("point")
            elif m.get("key") == "totals":
                for out in m.get("outcomes", []):
                    if out.get("name") == "Over":
                        total_pts = out.get("point")

        if away_spread is None or home_spread is None or total_pts is None:
            continue

        day_tag = "Sunday"
        if commence:
            try:
                dt = datetime.fromisoformat(commence.replace("Z", "+00:00"))
                wd = dt.strftime("%A")
                if wd in ("Monday", "Thursday"):
                    day_tag = f"{wd} Prime-Time (Required)"
                elif wd == "Sunday":
                    day_tag = "Sunday"
                else:
                    day_tag = wd
            except ValueError:
                pass

        loaded.append({
            "id": ev.get("id", f"{away}_{home}_{commence}"),
            "slate": "Current Slate",
            "day_tag": day_tag,
            "commence_time": commence,
            "away_team": away,
            "home_team": home,
            "away_spread": float(away_spread),
            "home_spread": float(home_spread),
            "total": float(total_pts),
            "status": "OPEN",
            "away_score": None,
            "home_score": None,
        })
    return loaded, f"Loaded {len(loaded)} games from {preferred_book}."


def evaluate_leg(game: dict, pick_type: str, side: str) -> str:
    away_s = game["away_score"]
    home_s = game["home_score"]
    if away_s is None or home_s is None:
        return "PENDING"

    if pick_type == "Spread":
        diff = ((away_s + game["away_spread"]) - home_s) if side == "Away" else ((home_s + game["home_spread"]) - away_s)
    else:
        combined = away_s + home_s
        diff = (combined - game["total"]) if side == "Over" else (game["total"] - combined)

    if abs(diff) < 1e-9:
        return "PUSH"
    return "WIN" if diff > 0 else "LOSS"


def grade_all_bets(state: dict) -> None:
    games_by_id = {g["id"]: g for g in state["games"]}
    players = state["players"]
    s = state["settings"]

    for b in state["bets"]:
        if b["settled"]:
            continue
        g = games_by_id.get(b["game_id"])
        if not g or g["status"] != "FINAL":
            continue
        if b["player"] not in players:
            continue

        player = players[b["player"]]
        if b["bet_mode"] == "Parlay":
            r1 = evaluate_leg(g, "Spread", b["spread_side"])
            r2 = evaluate_leg(g, "Total", b["total_side"])
            if "PENDING" in (r1, r2):
                continue
            if "LOSS" in (r1, r2):
                outcome = "LOSS"
            elif r1 == "PUSH" and r2 == "PUSH":
                outcome = "PUSH"
            elif r1 == "PUSH" or r2 == "PUSH":
                outcome = "PARTIAL_WIN"
            else:
                outcome = "WIN"
        else:
            outcome = evaluate_leg(g, b["pick_type"], b["side"])
            if outcome == "PENDING":
                continue

        risk = b["risk"]
        to_win = b["to_win"]
        if outcome == "WIN":
            player["points"] = round(player["points"] + (0.0 if b["is_free_play"] else risk) + to_win, 2)
        elif outcome == "PARTIAL_WIN":
            adjusted_win = risk * s["straight_payout"] if not b["is_free_play"] else to_win * (s["straight_payout"] / max(s["parlay_payout"], 0.1))
            player["points"] = round(player["points"] + (0.0 if b["is_free_play"] else risk) + adjusted_win, 2)
        elif outcome == "PUSH":
            if not b["is_free_play"]:
                player["points"] = round(player["points"] + risk, 2)
        b["result"] = outcome
        b["settled"] = True


def bets_to_csv(bets: list[dict]) -> str:
    buf = io.StringIO()
    fields = ["id", "player", "slate", "matchup", "bet_mode", "summary", "is_free_play", "risk", "to_win", "result", "settled"]
    writer = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(bets)
    return buf.getvalue()


st.set_page_config(page_title="The League", layout="wide")
state = init_and_load_state()
cfg = state["settings"]

if "joined" not in st.session_state:
    st.session_state.joined = False
if "is_commish" not in st.session_state:
    st.session_state.is_commish = False

st.title(f"🏈 {cfg['season_name']}")

if not st.session_state.joined:
    st.subheader("Enter League Invite Code to Join")
    with st.form("join_form"):
        code_in = st.text_input("Invite Code", placeholder="Enter invite code from your group chat")
        new_player = st.text_input("Your Name (required first time; leave blank if already added)")
        div_pick = st.selectbox("Division (for new players)", ["Division 1", "Division 2", "Division 3"])
        submitted = st.form_submit_button("Enter League", type="primary")
        if submitted:
            if code_in.strip().upper() == cfg["invite_code"].strip().upper():
                st.session_state.joined = True
                if new_player.strip() and new_player.strip() not in state["players"]:
                    state["players"][new_player.strip()] = {
                        "division": div_pick,
                        "points": float(cfg["starting_points"]),
                        "free_play_used": False,
                        "eliminated": False,
                    }
                    save_state(state)
                st.rerun()
            else:
                st.error("Wrong invite code.")
    st.stop()

tab_pick, tab_standings, tab_commish = st.tabs([
    "🎯 Place Picks",
    "🏆 Division Standings",
    "🔐 League Leader (Admin)",
])

with tab_pick:
    active_players = [p for p, info in state["players"].items() if not info.get("eliminated")]
    if not active_players:
        st.info("No players added yet. Add players in League Leader (Admin) or join with your name on the login screen.")
    else:
        c1, c2, c3 = st.columns([2, 1, 1])
        selected_player = c1.selectbox("Select Your Name", active_players)
        p_info = state["players"][selected_player]
        c2.metric("Available Points", f"{p_info['points']:.1f}")
        fp_status = "AVAILABLE" if (cfg["free_play_enabled"] and not p_info["free_play_used"]) else "USED / OFF"
        c3.metric(f"Free Play ({cfg['free_play_amount']:g} pts)", fp_status)

        open_games = [g for g in state["games"] if g["status"] == "OPEN"]
        if not open_games:
            st.info("No OPEN games on the board right now. Check back after the League Leader posts the slate.")
        else:
            st.caption(
                f"Straight: {cfg['straight_payout']:g}:1 | Parlay: {cfg['parlay_payout']:g}:1 | "
                f"Min Bet: {cfg['min_bet']:g} pts | Rule: {cfg['rule_mode']}"
            )
            for g in open_games:
                with st.container(border=True):
                    tl, tr = st.columns([3, 1])
                    tl.subheader(f"{g['away_team']} @ {g['home_team']}")
                    tr.caption(f"{g['slate']} • {g['day_tag']}")

                    bet_mode = st.radio(
                        "Bet Type",
                        ["Straight (Spread OR O/U)", "Parlay (Spread + O/U)"],
                        horizontal=True,
                        key=f"mode_{g['id']}",
                    )

                    if bet_mode.startswith("Straight"):
                        choice = st.radio(
                            "Tap to Choose Line",
                            [
                                f"Spread: {g['away_team']} ({g['away_spread']:+g})",
                                f"Spread: {g['home_team']} ({g['home_spread']:+g})",
                                f"Total: Over {g['total']:g}",
                                f"Total: Under {g['total']:g}",
                            ],
                            horizontal=True,
                            key=f"pick_{g['id']}",
                        )
                    else:
                        cp1, cp2 = st.columns(2)
                        sp_choice = cp1.radio(
                            "Parlay Leg 1 — Spread",
                            [f"{g['away_team']} ({g['away_spread']:+g})", f"{g['home_team']} ({g['home_spread']:+g})"],
                            key=f"psp_{g['id']}",
                        )
                        ou_choice = cp2.radio(
                            "Parlay Leg 2 — Over/Under",
                            [f"Over {g['total']:g}", f"Under {g['total']:g}"],
                            key=f"pou_{g['id']}",
                        )

                    bc1, bc2, bc3 = st.columns([2, 2, 1])
                    can_fp = cfg["free_play_enabled"] and not p_info["free_play_used"]
                    use_fp = bc2.checkbox(
                        f"Use 1x Free Play ({cfg['free_play_amount']:g} pts, 0 risk)",
                        disabled=not can_fp,
                        key=f"fp_{g['id']}",
                    )

                    mult = cfg["straight_payout"] if bet_mode.startswith("Straight") else cfg["parlay_payout"]
                    if use_fp:
                        to_win = float(cfg["free_play_amount"])
                        risk = 0.0
                        bc1.info(f"Free Play: Risk 0 pts -> Win {to_win:g} pts")
                    else:
                        to_win = bc1.number_input(
                            "Custom Points You Want to Win",
                            min_value=float(cfg["min_bet"]),
                            value=float(max(cfg["min_bet"], 10.0)),
                            step=1.0,
                            key=f"win_{g['id']}",
                        )
                        risk = round(to_win / mult, 2)
                        bc1.caption(f"Risked from bankroll: **{risk:g} pts**")

                    if bc3.button("Lock Bet", key=f"btn_{g['id']}", type="primary"):
                        fresh_state = init_and_load_state()
                        fresh_player = fresh_state["players"][selected_player]
                        already_bet = any(
                            b["player"] == selected_player and b["game_id"] == g["id"] for b in fresh_state["bets"]
                        )
                        if already_bet:
                            st.error("You already locked a bet on this game.")
                        elif use_fp and fresh_player["free_play_used"]:
                            st.error("Your Free Play was already used.")
                        elif not use_fp and risk > fresh_player["points"]:
                            st.error("Not enough points in your bankroll.")
                        else:
                            if use_fp:
                                fresh_player["free_play_used"] = True
                            else:
                                fresh_player["points"] = round(fresh_player["points"] - risk, 2)

                            bet_record = {
                                "id": f"{selected_player}_{g['id']}_{len(fresh_state['bets'])+1}",
                                "player": selected_player,
                                "game_id": g["id"],
                                "matchup": f"{g['away_team']} @ {g['home_team']}",
                                "slate": g["slate"],
                                "day_tag": g["day_tag"],
                                "is_free_play": use_fp,
                                "risk": risk,
                                "to_win": to_win,
                                "settled": False,
                                "result": "OPEN",
                            }
                            if bet_mode.startswith("Straight"):
                                bet_record["bet_mode"] = "Straight"
                                if choice.startswith("Spread:"):
                                    bet_record["pick_type"] = "Spread"
                                    bet_record["side"] = "Away" if g["away_team"] in choice else "Home"
                                else:
                                    bet_record["pick_type"] = "Total"
                                    bet_record["side"] = "Over" if "Over" in choice else "Under"
                                bet_record["summary"] = choice
                            else:
                                bet_record["bet_mode"] = "Parlay"
                                bet_record["spread_side"] = "Away" if g["away_team"] in sp_choice else "Home"
                                bet_record["total_side"] = "Over" if "Over" in ou_choice else "Under"
                                bet_record["summary"] = f"PARLAY: {sp_choice} + {ou_choice}"

                            fresh_state["bets"].append(bet_record)
                            save_state(fresh_state)
                            st.success("Bet locked!")
                            st.rerun()

        st.divider()
        st.subheader(f"📋 {selected_player}'s Bets")
        my_bets = [b for b in state["bets"] if b["player"] == selected_player]
        if my_bets:
            st.dataframe(my_bets, use_container_width=True)
        else:
            st.caption("No bets placed yet.")

with tab_standings:
    divs = ["Division 1", "Division 2", "Division 3"]
    cols = st.columns(3)
    for idx, div_name in enumerate(divs):
        with cols[idx]:
            st.subheader(div_name)
            div_players = [
                {
                    "Player": name,
                    "Points": info["points"],
                    "Free Play": "Used" if info["free_play_used"] else "Open",
                    "Status": "OUT" if info["eliminated"] else "IN",
                }
                for name, info in state["players"].items()
                if info["division"] == div_name
            ]
            div_players.sort(key=lambda x: x["Points"], reverse=True)
            for rank, row in enumerate(div_players, start=1):
                badge = "🟢 Playoff" if (rank <= cfg["top_per_division"] and row["Status"] == "IN") else "⚪"
                row["Rank"] = f"#{rank} {badge}"
            st.dataframe(div_players, use_container_width=True, hide_index=True)

with tab_commish:
    if not st.session_state.is_commish:
        pin_try = st.text_input("Enter League Leader PIN", type="password")
        if st.button("Unlock League Leader Controls"):
            if pin_try == get_secret("COMMISSIONER_PIN", "2468"):
                st.session_state.is_commish = True
                st.rerun()
            else:
                st.error("Invalid PIN.")
    else:
        st.success("League Leader Controls Unlocked")
        st.download_button(
            "⬇️ Download Full Bet & Score Backup (CSV)",
            data=bets_to_csv(state["bets"]),
            file_name=f"pool_backup_{datetime.now().strftime('%Y%m%d_%H%M')}.csv",
            mime="text/csv",
        )

        st.divider()
        st.subheader("1. Custom League Rules & Invite Code")
        cs1, cs2, cs3, cs4 = st.columns(4)
        cfg["season_name"] = cs1.text_input("League Title", cfg["season_name"])
        cfg["invite_code"] = cs2.text_input("Invite Code", cfg["invite_code"])
        cfg["sport"] = cs3.selectbox("Sport", list(SPORT_KEYS.keys()), index=list(SPORT_KEYS.keys()).index(cfg["sport"]))
        cfg["rule_mode"] = cs4.selectbox(
            "Required Bet Mode",
            ["NFL Weekly (Standalone + Sunday Min)", "Tournament / All Games Required (CFP / March Madness)"],
            index=0 if cfg["rule_mode"].startswith("NFL") else 1,
        )

        cr1, cr2, cr3, cr4 = st.columns(4)
        cfg["starting_points"] = cr1.number_input("Starting Points", value=float(cfg["starting_points"]), step=10.0)
        cfg["playoff_reset_points"] = cr2.number_input("Playoff Reset Points", value=float(cfg["playoff_reset_points"]), step=10.0)
        cfg["top_per_division"] = cr3.number_input("Top Teams Advancing / Div", value=int(cfg["top_per_division"]), min_value=1, step=1)
        cfg["min_bet"] = cr4.number_input("Min Bet (Pts to Win)", value=float(cfg["min_bet"]), min_value=1.0, step=1.0)

        cp1, cp2, cp3, cp4 = st.columns(4)
        cfg["straight_payout"] = cp1.number_input("Straight Payout (1 = 1:1)", value=float(cfg["straight_payout"]), step=0.1)
        cfg["parlay_payout"] = cp2.number_input("Parlay Payout (2 = 2:1)", value=float(cfg["parlay_payout"]), step=0.1)
        cfg["sunday_min_games"] = cp3.number_input("Sunday Min Games", value=int(cfg["sunday_min_games"]), min_value=0, step=1)
        cfg["penalty_per_missed_game"] = cp4.number_input("Penalty / Missed Game", value=float(cfg["penalty_per_missed_game"]), step=1.0)

        cf1, cf2 = st.columns(2)
        cfg["free_play_enabled"] = cf1.checkbox("Enable 1x Free Play", value=bool(cfg["free_play_enabled"]))
        cfg["free_play_amount"] = cf2.number_input("Free Play Win Amount", value=float(cfg["free_play_amount"]), step=10.0)

        if st.button("Save League Rules", type="primary"):
            save_state(state)
            st.success("Rules saved to cloud database!")

        st.divider()
        st.subheader("2. Manage Players & Divisions")
        ap1, ap2, ap3 = st.columns([2, 1, 1])
        add_name = ap1.text_input("Add Custom Player Name", key="admin_add_name")
        add_div = ap2.selectbox("Assign Division", ["Division 1", "Division 2", "Division 3"], key="admin_add_div")
        if ap3.button("Add Player", key="admin_add_btn"):
            clean_name = add_name.strip()
            if not clean_name:
                st.error("Enter a player name.")
            elif clean_name in state["players"]:
                st.error("That name already exists.")
            else:
                state["players"][clean_name] = {
                    "division": add_div,
                    "points": float(cfg["starting_points"]),
                    "free_play_used": False,
                    "eliminated": False,
                }
                save_state(state)
                st.success(f"Added {clean_name} to {add_div}!")
                st.rerun()

        if state["players"]:
            ep1, ep2, ep3, ep4, ep5 = st.columns([2, 1.5, 1.5, 1, 1])
            edit_who = ep1.selectbox("Select Player to Edit/Remove", list(state["players"].keys()), key="admin_edit_who")
            cur_p = state["players"][edit_who]
            div_opts = ["Division 1", "Division 2", "Division 3"]
            new_div = ep2.selectbox(
                "Division",
                div_opts,
                index=div_opts.index(cur_p["division"]) if cur_p["division"] in div_opts else 0,
                key=f"ediv_{edit_who}",
            )
            new_pts = ep3.number_input("Points", value=float(cur_p["points"]), step=5.0, key=f"epts_{edit_who}")
            if ep4.button("Update", key=f"upd_{edit_who}"):
                cur_p["division"] = new_div
                cur_p["points"] = float(new_pts)
                save_state(state)
                st.success(f"Updated {edit_who}!")
                st.rerun()
            if ep5.button("Delete", key=f"del_{edit_who}"):
                del state["players"][edit_who]
                save_state(state)
                st.warning(f"Removed {edit_who}.")
                st.rerun()

        st.divider()
        st.subheader("3. Pull Live Odds (Day Before Games)")
        o1, o2, o3 = st.columns([2, 1, 1])
        api_override = o1.text_input("Odds API Key (blank = uses Streamlit Secret)", value="", type="password")
        cfg["bookmaker"] = o2.selectbox("Sportsbook", ["draftkings", "fanduel", "betmgm", "caesars", "bovada"])
        slate_label = o3.text_input("Slate Name", value="Week 1")
        if st.button("Pull Upcoming Games & Lines"):
            active_key = api_override.strip() or get_secret("ODDS_API_KEY")
            if not active_key:
                st.error("Add ODDS_API_KEY in Streamlit Secrets or paste it above.")
            else:
                games, msg = fetch_live_odds(active_key, cfg["sport"], cfg["bookmaker"])
                existing_ids = {g["id"] for g in state["games"]}
                added = 0
                for g in games:
                    g["slate"] = slate_label
                    if g["id"] not in existing_ids:
                        state["games"].append(g)
                        added += 1
                save_state(state)
                st.info(f"{msg} ({added} new games added).")

        st.divider()
        st.subheader("4. Grade Final Scores, Enforce Penalties & Playoff Reset")
        for g in state["games"]:
            with st.container(border=True):
                g1, g2, g3, g4 = st.columns([3, 1, 1, 1])
                g1.write(f"**{g['away_team']} ({g['away_spread']:+g}) @ {g['home_team']} ({g['home_spread']:+g})** | O/U {g['total']:g} [{g['status']}]")
                asc = g2.number_input("Away", value=int(g["away_score"] or 0), step=1, key=f"asc_{g['id']}")
                hsc = g3.number_input("Home", value=int(g["home_score"] or 0), step=1, key=f"hsc_{g['id']}")
                if g4.button("Mark Final", key=f"fin_{g['id']}"):
                    g["away_score"] = int(asc)
                    g["home_score"] = int(hsc)
                    g["status"] = "FINAL"
                    grade_all_bets(state)
                    save_state(state)
                    st.success("Graded & saved!")
                    st.rerun()

        slates = sorted({g["slate"] for g in state["games"]}) or ["Week 1"]
        target_slate = st.selectbox("Select Slate to Audit Penalties", slates)
        p_col1, p_col2 = st.columns(2)
        if p_col1.button("Deduct Missed-Game Penalties"):
            slate_games = [g for g in state["games"] if g["slate"] == target_slate]
            req_prime = [g["id"] for g in slate_games if "Required" in g["day_tag"]]
            sunday_ids = [g["id"] for g in slate_games if g["day_tag"] == "Sunday"]
            all_ids = [g["id"] for g in slate_games]

            report = []
            for pname, pinfo in state["players"].items():
                if pinfo.get("eliminated"):
                    continue
                player_game_ids = {b["game_id"] for b in state["bets"] if b["player"] == pname and b["slate"] == target_slate}
                if cfg["rule_mode"].startswith("Tournament"):
                    missed = len([gid for gid in all_ids if gid not in player_game_ids])
                else:
                    missed_prime = len([gid for gid in req_prime if gid not in player_game_ids])
                    sun_count = len([gid for gid in sunday_ids if gid in player_game_ids])
                    missed_sun = max(0, int(cfg["sunday_min_games"]) - sun_count)
                    missed = missed_prime + missed_sun

                deduction = missed * float(cfg["penalty_per_missed_game"])
                if deduction > 0:
                    pinfo["points"] = round(pinfo["points"] - deduction, 2)
                report.append({"Player": pname, "Missed": missed, "Penalty": -deduction, "Balance": pinfo["points"]})

            save_state(state)
            st.dataframe(report, use_container_width=True, hide_index=True)

        if p_col2.button("🏆 Trigger Playoff Reset"):
            qualifiers = set()
            for div_name in ["Division 1", "Division 2", "Division 3"]:
                ranked = sorted(
                    [(n, info["points"]) for n, info in state["players"].items() if info["division"] == div_name and not info["eliminated"]],
                    key=lambda x: x[1],
                    reverse=True,
                )
                for n, _ in ranked[: int(cfg["top_per_division"])]:
                    qualifiers.add(n)

            for n, info in state["players"].items():
                if n in qualifiers:
                    info["points"] = float(cfg["playoff_reset_points"])
                    info["eliminated"] = False
                else:
                    info["eliminated"] = True
            save_state(state)
            st.success(f"Playoffs started! {len(qualifiers)} players reset to {cfg['playoff_reset_points']:g} pts.")
            st.rerun()
