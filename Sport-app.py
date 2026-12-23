import streamlit as st
import requests
import pandas as pd
from datetime import datetime, timezone
from supabase import create_client

st.set_page_config(page_title="The Big Leagues", page_icon="🏆", layout="wide")

SPORT_KEYS = {
    "NFL": "americanfootball_nfl",
    "College Football Playoffs": "americanfootball_ncaaf",
    "March Madness": "basketball_ncaab",
    "NBA Playoffs": "basketball_nba",
    "MLB Playoffs": "baseball_mlb",
}

DEFAULT_ADMIN_PIN = "2468"


@st.cache_resource
def get_supabase():
    url = st.secrets["SUPABASE_URL"]
    key = st.secrets["SUPABASE_KEY"]
    return create_client(url, key)


def default_league_state(invite_code: str, sport: str = "NFL") -> dict:
    return {
        "rules": {
            "invite_code": invite_code.upper(),
            "sport": sport,
            "starting_points": 200.0,
            "win_payout": 1.91,
            "min_bet": 5.0,
            "max_bet": 50.0,
            "req_mode": "NFL Regular Season (2 Picks Required)",
            "missed_penalty": 10.0,
            "num_divisions": 3,
            "playoff_top_n": 3,
            "playoff_reset_pts": 300.0,
            "admin_pin": DEFAULT_ADMIN_PIN,
            "show_championship_picks": False,
        },
        "players": {},
        "games": {},
        "bets": [],
        "slate_requirements": {},
        "penalized_slates": [],
        "version": 1,
    }


def load_league(invite_code: str):
    sb = get_supabase()
    code = invite_code.strip().upper()
    res = sb.table("pool_store").select("data").eq("invite_code", code).execute()
    if res.data:
        data = res.data[0]["data"]
        data.setdefault("slate_requirements", {})
        data.setdefault("penalized_slates", [])
        data.setdefault("version", 1)
        return data
    return None


def save_league_safe(invite_code: str, mutator_fn):
    """Reloads latest DB state right before writing so concurrent bets never overwrite each other."""
    sb = get_supabase()
    code = invite_code.strip().upper()
    latest = load_league(code)
    if latest is None:
        return False, "League not found."
    ok, msg = mutator_fn(latest)
    if not ok:
        return False, msg
    latest["version"] = int(latest.get("version", 1)) + 1
    sb.table("pool_store").upsert(
        {
            "invite_code": code,
            "data": latest,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        },
        on_conflict="invite_code",
    ).execute()
    return True, msg


def save_league_direct(invite_code: str, state: dict):
    sb = get_supabase()
    code = invite_code.strip().upper()
    state["version"] = int(state.get("version", 1)) + 1
    sb.table("pool_store").upsert(
        {
            "invite_code": code,
            "data": state,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        },
        on_conflict="invite_code",
    ).execute()


def ensure_default_nfl():
    if load_league("NFL2026") is None:
        save_league_direct("NFL2026", default_league_state("NFL2026", "NFL"))


def is_game_locked(game: dict) -> bool:
    if not game:
        return True
    if game.get("final", False):
        return True
    commence = game.get("commence_time")
    if not commence:
        return False
    try:
        dt = datetime.fromisoformat(commence.replace("Z", "+00:00"))
        return datetime.now(timezone.utc) >= dt
    except Exception:
        return False


def is_bet_cancelable(bet: dict, games: dict) -> bool:
    if bet.get("status") != "Pending":
        return False
    if bet.get("is_parlay"):
        legs = bet.get("legs", [])
        return bool(legs) and not any(is_game_locked(games.get(lg.get("game_id", ""), {})) for lg in legs)
    return not is_game_locked(games.get(bet.get("game_id", ""), {}))


def market_of_selection(selection: str, game: dict) -> str:
    if selection.startswith("Over ") or selection.startswith("Under "):
        return "total"
    if selection.startswith(f"{game['away']} ") or selection.startswith(f"{game['home']} "):
        return "spread"
    return "other"


def check_straight_conflict(bets: list, player: str, gid: str, selection: str, game: dict):
    new_market = market_of_selection(selection, game)
    for b in bets:
        if b.get("player") != player or b.get("game_id") != gid or b.get("is_parlay"):
            continue
        existing = b.get("selection", "")
        if existing == selection:
            return "You already placed this exact bet on this game."
        existing_market = market_of_selection(existing, game)
        if new_market == "total" and existing_market == "total":
            return "You cannot bet both Over and Under on the same game."
        if new_market == "spread" and existing_market == "spread":
            return "You cannot bet both teams' spreads on the same game."
    return None


def reverse_bet_payout(b: dict, players: dict):
    if b.get("status") == "Pending":
        return
    p_obj = players.get(b["player"])
    if p_obj:
        p_obj["points"] = round(float(p_obj["points"]) - float(b.get("payout", 0.0)), 2)
        if b["status"] == "Won":
            p_obj["wins"] = max(0, p_obj.get("wins", 0) - 1)
        elif b["status"] == "Lost":
            p_obj["losses"] = max(0, p_obj.get("losses", 0) - 1)
        elif b["status"] == "Push":
            p_obj["pushes"] = max(0, p_obj.get("pushes", 0) - 1)
    b["status"] = "Pending"
    b["payout"] = 0.0


def grade_parlay_if_ready(b: dict, games: dict, players: dict, win_mult: float):
    legs = b.get("legs", [])
    if not legs:
        return
    if not all(games.get(lg["game_id"], {}).get("final") for lg in legs):
        return
    if b.get("status") != "Pending":
        reverse_bet_payout(b, players)
    leg_results = []
    for lg in legs:
        lg_g = games[lg["game_id"]]
        la, lh = lg_g["away_score"], lg_g["home_score"]
        sel = lg["selection"]
        if sel.startswith(lg_g["away"]):
            diff = (la + lg_g["away_spread"]) - lh
            leg_results.append(True if diff > 0 else (None if diff == 0 else False))
        elif sel.startswith(lg_g["home"]):
            diff = (lh + lg_g["home_spread"]) - la
            leg_results.append(True if diff > 0 else (None if diff == 0 else False))
        elif sel.startswith("Over"):
            tot_sc = la + lh
            leg_results.append(True if tot_sc > lg_g["total"] else (None if tot_sc == lg_g["total"] else False))
        elif sel.startswith("Under"):
            tot_sc = la + lh
            leg_results.append(True if tot_sc < lg_g["total"] else (None if tot_sc == lg_g["total"] else False))
    p_obj = players.get(b["player"])
    w = float(b["wager"])
    if any(r is False for r in leg_results):
        b["status"], b["payout"] = "Lost", 0.0
        if p_obj:
            p_obj["losses"] = p_obj.get("losses", 0) + 1
    elif all(r is None for r in leg_results):
        b["status"], b["payout"] = "Push", w
        if p_obj:
            p_obj["points"] = round(float(p_obj["points"]) + w, 2)
            p_obj["pushes"] = p_obj.get("pushes", 0) + 1
    else:
        active_legs = sum(1 for r in leg_results if r is True)
        pay = round(w * (win_mult ** active_legs), 2)
        b["status"], b["payout"] = "Won", pay
        if p_obj:
            p_obj["points"] = round(float(p_obj["points"]) + pay, 2)
            p_obj["wins"] = p_obj.get("wins", 0) + 1


ensure_default_nfl()

if "active_code" not in st.session_state:
    st.session_state["active_code"] = ""
if "logged_player" not in st.session_state:
    st.session_state["logged_player"] = ""
if "admin_unlocked" not in st.session_state:
    st.session_state["admin_unlocked"] = False

# --- LOGIN / JOIN GATE ---
if not st.session_state["active_code"]:
    st.title("🏆 The Big Leagues")
    st.caption("Enter your League Invite Code to join or sign in.")

    col1, col2 = st.columns(2)
    with col1:
        st.subheader("Join or Enter a League")
        code_in = st.text_input("League Invite Code (e.g., NFL2026)").strip().upper()
        name_in = st.text_input("Your Name (required for new & returning players)").strip()
        pin_in = st.text_input("Your 4-Digit Personal PIN", max_chars=4, type="password").strip()
        div_in = st.selectbox("Division (for new players)", ["Division 1", "Division 2", "Division 3"])

        if st.button("Enter League", type="primary"):
            if not code_in or not name_in or len(pin_in) != 4 or not pin_in.isdigit():
                st.error("Enter a League Code, your Name, and a 4-digit numeric PIN.")
            else:
                def join_mutator(state):
                    p_map = state["players"]
                    if name_in in p_map:
                        stored = str(p_map[name_in].get("pin", ""))
                        if stored and stored != pin_in:
                            return False, "Incorrect 4-digit PIN for this player."
                        if not stored:
                            p_map[name_in]["pin"] = pin_in
                        return True, "Signed in."
                    max_divs = state["rules"].get("num_divisions", 3)
                    chosen_div = div_in if int(div_in.split()[-1]) <= max_divs else "Division 1"
                    p_map[name_in] = {
                        "division": chosen_div,
                        "points": float(state["rules"]["starting_points"]),
                        "wins": 0,
                        "losses": 0,
                        "pushes": 0,
                        "pin": pin_in,
                    }
                    return True, "Joined league."

                ok, msg = save_league_safe(code_in, join_mutator)
                if not ok:
                    if msg == "League not found.":
                        st.error(f"League '{code_in}' does not exist yet. Create it on the right using your Admin PIN.")
                    else:
                        st.error(msg)
                else:
                    st.session_state["active_code"] = code_in
                    st.session_state["logged_player"] = name_in
                    st.rerun()

    with col2:
        st.subheader("Admin: Create a New League Room")
        new_code = st.text_input("New League Invite Code (e.g., BOWLS26, NBA2026)").strip().upper()
        new_sport = st.selectbox("Select Sport", list(SPORT_KEYS.keys()))
        creator_pin = st.text_input("Admin PIN", type="password").strip()

        if st.button("Create League Room"):
            if not new_code:
                st.error("Enter a new invite code.")
            elif creator_pin != DEFAULT_ADMIN_PIN:
                st.error("Invalid Admin PIN.")
            elif load_league(new_code) is not None:
                st.warning(f"League '{new_code}' already exists—sign in on the left.")
            else:
                save_league_direct(new_code, default_league_state(new_code, new_sport))
                st.success(f"Created league '{new_code}' ({new_sport})! Sign in on the left with your name and 4-digit PIN.")
    st.stop()

# --- ACTIVE LEAGUE SESSION ---
code = st.session_state["active_code"]
league = load_league(code)
if league is None:
    st.session_state["active_code"] = ""
    st.rerun()

rules = league["rules"]
players = league["players"]
games = league["games"]
bets = league["bets"]
slate_reqs = league["slate_requirements"]
penalized_slates = league["penalized_slates"]

top_l, top_r = st.columns([4, 1])
with top_l:
    st.title(f"🏆 {code} — {rules['sport']}")
with top_r:
    if st.button("Switch League / Log Out"):
        st.session_state["active_code"] = ""
        st.session_state["logged_player"] = ""
        st.session_state["admin_unlocked"] = False
        st.rerun()

tab_picks, tab_standings, tab_admin = st.tabs(
    ["🎯 Place Picks", "🏆 Division Standings", "🔐 League Leader (Admin)"]
)

# ================= TAB 1: PLACE PICKS =================
with tab_picks:
    if not players:
        st.info("No players in this league yet.")
    else:
        player_names = sorted(players.keys())
        default_idx = player_names.index(st.session_state["logged_player"]) if st.session_state["logged_player"] in player_names else 0
        c1, c2 = st.columns([2, 1])
        with c1:
            selected_player = st.selectbox("Player", player_names, index=default_idx)
        with c2:
            verify_pin = st.text_input("Confirm Your 4-Digit PIN", max_chars=4, type="password", key="pick_pin").strip()

        pdata = players[selected_player]
        stored_pin = str(pdata.get("pin", ""))

        if stored_pin and verify_pin != stored_pin:
            st.warning("Enter your 4-digit PIN above to view your active bets and unlock pick submission.")
        else:
            st.metric("Available Points", f"{pdata['points']:.2f}")
            open_games = {gid: g for gid, g in games.items() if not is_game_locked(g)}

            if not open_games:
                st.info("No unlocked games on the board right now (games lock automatically at kickoff).")
            else:
                st.subheader("Straight Bets")
                for gid, g in open_games.items():
                    with st.expander(f"{g['away']} @ {g['home']} — Slate: {g.get('slate', 'Main')}"):
                        pick_choice = st.radio(
                            "Pick",
                            [
                                f"{g['away']} ({g['away_spread']:+g})",
                                f"{g['home']} ({g['home_spread']:+g})",
                                f"Over {g['total']}",
                                f"Under {g['total']}",
                            ],
                            key=f"choice_{gid}",
                        )
                        wager = st.number_input(
                            "Wager Points",
                            min_value=float(rules["min_bet"]),
                            max_value=float(min(rules["max_bet"], max(rules["min_bet"], pdata["points"]))),
                            value=float(rules["min_bet"]),
                            step=1.0,
                            key=f"wager_{gid}",
                        )
                        if st.button("Submit Straight Bet", key=f"bet_{gid}"):
                            def place_straight(state):
                                g_now = state["games"].get(gid)
                                p_now = state["players"].get(selected_player)
                                if not g_now or is_game_locked(g_now):
                                    return False, "Kickoff has passed—this game is locked."
                                if not p_now or float(p_now["points"]) < wager:
                                    return False, "Insufficient points."
                                conflict = check_straight_conflict(state["bets"], selected_player, gid, pick_choice, g_now)
                                if conflict:
                                    return False, conflict
                                p_now["points"] = round(float(p_now["points"]) - wager, 2)
                                state["bets"].append(
                                    {
                                        "id": f"{selected_player}_{gid}_{int(datetime.now(timezone.utc).timestamp()*1000)}",
                                        "player": selected_player,
                                        "game_id": gid,
                                        "is_parlay": False,
                                        "matchup": f"{g_now['away']} @ {g_now['home']}",
                                        "slate": g_now.get("slate", "Main"),
                                        "selection": pick_choice,
                                        "wager": wager,
                                        "status": "Pending",
                                        "payout": 0.0,
                                    }
                                )
                                return True, f"Locked in {pick_choice} for {wager:.2f} pts!"

                            ok, msg = save_league_safe(code, place_straight)
                            if ok:
                                st.success(msg)
                                st.rerun()
                            else:
                                st.error(msg)

                st.subheader("Parlay Builder (2+ Legs)")
                leg_options = {}
                for gid, g in open_games.items():
                    label_base = f"{g['away']} @ {g['home']}"
                    for opt in [
                        f"{g['away']} ({g['away_spread']:+g})",
                        f"{g['home']} ({g['home_spread']:+g})",
                        f"Over {g['total']}",
                        f"Under {g['total']}",
                    ]:
                        leg_options[f"{label_base}: {opt}"] = (gid, opt)

                selected_legs = st.multiselect("Select 2 or more legs", list(leg_options.keys()))
                parlay_wager = st.number_input(
                    "Parlay Wager Points",
                    min_value=float(rules["min_bet"]),
                    max_value=float(min(rules["max_bet"], max(rules["min_bet"], pdata["points"]))),
                    value=float(rules["min_bet"]),
                    step=1.0,
                    key="parlay_wager",
                )
                if st.button("Submit Parlay"):
                    leg_pairs = [leg_options[k] for k in selected_legs]
                    gids_used = [gid for gid, _ in leg_pairs]

                    def place_parlay(state):
                        p_now = state["players"].get(selected_player)
                        if len(leg_pairs) < 2:
                            return False, "Select at least 2 legs."
                        if len(set(gids_used)) != len(gids_used):
                            return False, "Parlay legs must come from different games."
                        if any(is_game_locked(state["games"].get(gid, {})) for gid in gids_used):
                            return False, "One or more selected games locked at kickoff."
                        if not p_now or float(p_now["points"]) < parlay_wager:
                            return False, "Insufficient points."
                        mult = round((float(state["rules"]["win_payout"]) ** len(leg_pairs)), 2)
                        p_now["points"] = round(float(p_now["points"]) - parlay_wager, 2)
                        state["bets"].append(
                            {
                                "id": f"{selected_player}_parlay_{int(datetime.now(timezone.utc).timestamp()*1000)}",
                                "player": selected_player,
                                "game_id": gids_used[0],
                                "legs": [{"game_id": gid, "selection": sel} for gid, sel in leg_pairs],
                                "is_parlay": True,
                                "matchup": " + ".join(selected_legs),
                                "slate": state["games"][gids_used[0]].get("slate", "Main"),
                                "selection": f"{len(leg_pairs)}-Leg Parlay ({mult}x)",
                                "wager": parlay_wager,
                                "status": "Pending",
                                "payout": 0.0,
                            }
                        )
                        return True, f"Parlay locked for {parlay_wager:.2f} pts!"

                    ok, msg = save_league_safe(code, place_parlay)
                    if ok:
                        st.success(msg)
                        st.rerun()
                    else:
                        st.error(msg)

            st.subheader("My Active & Graded Bets")
            my_bets = [b for b in bets if b["player"] == selected_player]
            if my_bets:
                st.dataframe(pd.DataFrame(my_bets)[["slate", "matchup", "selection", "wager", "status", "payout"]], use_container_width=True)
                cancelable = [b for b in my_bets if is_bet_cancelable(b, games)]
                if cancelable:
                    st.caption("Need to change a pick before kickoff? Cancel it for a 100% point refund and submit your new pick:")
                    chosen_cancel = st.selectbox(
                        "Select an unlocked pending bet to cancel & refund",
                        cancelable,
                        format_func=lambda b: f"{b['matchup']} — {b['selection']} ({b['wager']} pts)",
                    )
                    if st.button("Cancel & Refund Bet"):
                        def cancel_mutator(state):
                            target_id = chosen_cancel.get("id")
                            idx = next(
                                (
                                    i for i, b in enumerate(state["bets"])
                                    if b["player"] == selected_player
                                    and (
                                        (target_id and b.get("id") == target_id)
                                        or (
                                            not target_id
                                            and b["matchup"] == chosen_cancel["matchup"]
                                            and b["selection"] == chosen_cancel["selection"]
                                            and b["status"] == "Pending"
                                        )
                                    )
                                ),
                                None,
                            )
                            if idx is None:
                                return False, "Bet already canceled or graded."
                            bet_obj = state["bets"][idx]
                            if not is_bet_cancelable(bet_obj, state["games"]):
                                return False, "Too late—kickoff has already passed."
                            removed = state["bets"].pop(idx)
                            p_now = state["players"].get(selected_player)
                            if p_now:
                                p_now["points"] = round(float(p_now["points"]) + float(removed["wager"]), 2)
                            return True, f"Canceled and refunded {removed['wager']:.2f} pts!"

                        ok, msg = save_league_safe(code, cancel_mutator)
                        if ok:
                            st.success(msg)
                            st.rerun()
                        else:
                            st.error(msg)
            else:
                st.caption("No bets placed yet.")

# ================= TAB 2: DIVISION STANDINGS =================
with tab_standings:
    if not players:
        st.info("No players registered yet.")
    else:
        rows = []
        for pname, p in players.items():
            rows.append(
                {
                    "Division": p["division"],
                    "Player": pname,
                    "Points": round(float(p["points"]), 2),
                    "Record": f"{p.get('wins',0)}-{p.get('losses',0)}-{p.get('pushes',0)}",
                }
            )
        df = pd.DataFrame(rows).sort_values(["Division", "Points"], ascending=[True, False])
        for div_name, group in df.groupby("Division"):
            st.subheader(div_name)
            st.dataframe(group.drop(columns=["Division"]).reset_index(drop=True), use_container_width=True)

        if rules.get("show_championship_picks", False) and bets:
            st.subheader("Championship Round Public Picks")
            locked_public_bets = [
                b for b in bets
                if b.get("is_parlay") or is_game_locked(games.get(b.get("game_id", ""), {}))
            ]
            if locked_public_bets:
                st.dataframe(pd.DataFrame(locked_public_bets)[["player", "slate", "matchup", "selection", "wager", "status"]], use_container_width=True)
            else:
                st.caption("Picks appear once games kick off.")

# ================= TAB 3: ADMIN =================
with tab_admin:
    if not st.session_state["admin_unlocked"]:
        pin_try = st.text_input("Enter League Admin PIN", type="password")
        if st.button("Unlock Admin"):
            if pin_try == rules.get("admin_pin", DEFAULT_ADMIN_PIN):
                st.session_state["admin_unlocked"] = True
                st.rerun()
            else:
                st.error("Wrong Admin PIN.")
    else:
        st.success(f"Admin Unlocked for {code}")

        if bets or players:
            backup_df = pd.DataFrame(bets) if bets else pd.DataFrame([{"player": k, **v} for k, v in players.items()])
            st.download_button(
                "⬇️ Download Full Bet & Score Backup (CSV)",
                data=backup_df.to_csv(index=False),
                file_name=f"{code}_backup.csv",
                mime="text/csv",
            )

        st.subheader("1. Custom League Rules & Sport")
        r1, r2, r3 = st.columns(3)
        with r1:
            sport_sel = st.selectbox("Sport", list(SPORT_KEYS.keys()), index=list(SPORT_KEYS.keys()).index(rules["sport"]))
            start_pts = st.number_input("Starting Points", value=float(rules["starting_points"]))
            win_mult = st.number_input("Win Payout Multiplier", value=float(rules["win_payout"]))
        with r2:
            min_b = st.number_input("Min Bet", value=float(rules["min_bet"]))
            max_b = st.number_input("Max Bet", value=float(rules["max_bet"]))
            penalty = st.number_input("Penalty / Missed Game", value=float(rules["missed_penalty"]))
        with r3:
            num_divs = st.number_input("Divisions", min_value=1, max_value=6, value=int(rules["num_divisions"]))
            top_n = st.number_input("Playoff Top N / Div", min_value=1, max_value=10, value=int(rules["playoff_top_n"]))
            reset_pts = st.number_input("Playoff Reset Points", value=float(rules["playoff_reset_pts"]))

        show_champ = st.checkbox("Show Public Picks (Championship / Final Rounds)", value=bool(rules.get("show_championship_picks", False)))

        if st.button("Save League Rules"):
            rules.update(
                {
                    "sport": sport_sel,
                    "starting_points": start_pts,
                    "win_payout": win_mult,
                    "min_bet": min_b,
                    "max_bet": max_b,
                    "missed_penalty": penalty,
                    "num_divisions": int(num_divs),
                    "playoff_top_n": int(top_n),
                    "playoff_reset_pts": reset_pts,
                    "show_championship_picks": show_champ,
                }
            )
            save_league_direct(code, league)
            st.success("Rules saved!")

        st.divider()
        st.subheader("2. Roster Controls, Divisions & PIN Resets")
        div_choices = [f"Division {i}" for i in range(1, int(rules["num_divisions"]) + 1)]
        with st.expander("➕ Add Player Manually"):
            add_name = st.text_input("New Player Name").strip()
            add_div = st.selectbox("Initial Division", div_choices, key="add_div")
            add_pin = st.text_input("Initial 4-Digit PIN", value="1234", max_chars=4, key="add_pin").strip()
            if st.button("Add Player"):
                if not add_name or len(add_pin) != 4 or not add_pin.isdigit():
                    st.error("Enter a name and a 4-digit PIN.")
                elif add_name in players:
                    st.warning("Player already exists.")
                else:
                    players[add_name] = {
                        "division": add_div,
                        "points": float(rules["starting_points"]),
                        "wins": 0,
                        "losses": 0,
                        "pushes": 0,
                        "pin": add_pin,
                    }
                    save_league_direct(code, league)
                    st.success(f"Added {add_name}.")
                    st.rerun()

        if players:
            edit_p = st.selectbox("Select Player", sorted(players.keys()))
            ep1, ep2, ep3 = st.columns(3)
            with ep1:
                cur_div = players[edit_p].get("division", div_choices[0])
                d_idx = div_choices.index(cur_div) if cur_div in div_choices else 0
                new_div = st.selectbox("Division", div_choices, index=d_idx)
            with ep2:
                new_pts = st.number_input("Points", value=float(players[edit_p]["points"]))
            with ep3:
                new_pin = st.text_input("Player 4-Digit PIN", value=str(players[edit_p].get("pin", "")), max_chars=4)
            u_col, rm_col = st.columns(2)
            with u_col:
                if st.button("Update Player & PIN"):
                    players[edit_p]["division"] = new_div
                    players[edit_p]["points"] = float(new_pts)
                    if len(new_pin) == 4 and new_pin.isdigit():
                        players[edit_p]["pin"] = new_pin
                    save_league_direct(code, league)
                    st.success(f"Updated {edit_p}!")
            with rm_col:
                if st.button("🗑️ Remove Player & Refund Pending"):
                    refund = sum(float(b["wager"]) for b in bets if b["player"] == edit_p and b["status"] == "Pending")
                    league["bets"] = [b for b in bets if b["player"] != edit_p]
                    del players[edit_p]
                    save_league_direct(code, league)
                    st.warning(f"Removed {edit_p} (refunded {refund:.2f} pending pts).")
                    st.rerun()

        st.divider()
        st.subheader("3. Pull Live Odds (Day Before Games)")
        o1, o2, o3 = st.columns(3)
        with o1:
            api_key_in = st.text_input("Odds API Key (blank = uses Streamlit Secret)", type="password")
        with o2:
            book_in = st.selectbox("Sportsbook", ["draftkings", "fanduel", "betmgm"])
        with o3:
            slate_in = st.text_input("Slate Name", value="Week 16")

        if st.button("Pull Upcoming Games & Lines"):
            key = api_key_in.strip() or st.secrets.get("ODDS_API_KEY", "")
            sport_key = SPORT_KEYS[rules["sport"]]
            url = f"https://api.the-odds-api.com/v4/sports/{sport_key}/odds/?apiKey={key}&regions=us&markets=spreads,totals&oddsFormat=american&bookmakers={book_in}"
            resp = requests.get(url, timeout=15)
            if resp.status_code != 200:
                st.error(f"Odds API Error ({resp.status_code}): {resp.text}")
            else:
                added = 0
                s_name = slate_in.strip() or "Main"
                slate_reqs.setdefault(s_name, 1)
                for ev in resp.json():
                    gid = ev["id"]
                    if gid in games:
                        continue
                    bms = ev.get("bookmakers", [])
                    if not bms:
                        continue
                    away_team, home_team = ev["away_team"], ev["home_team"]
                    away_sp, home_sp, tot = 0.0, 0.0, 45.0
                    for m in bms[0].get("markets", []):
                        if m["key"] == "spreads":
                            for out in m["outcomes"]:
                                if out["name"] == away_team:
                                    away_sp = float(out["point"])
                                elif out["name"] == home_team:
                                    home_sp = float(out["point"])
                        elif m["key"] == "totals":
                            for out in m["outcomes"]:
                                if out["name"] == "Over":
                                    tot = float(out["point"])
                    games[gid] = {
                        "away": away_team,
                        "home": home_team,
                        "commence_time": ev.get("commence_time"),
                        "away_spread": away_sp,
                        "home_spread": home_sp,
                        "total": tot,
                        "slate": s_name,
                        "final": False,
                        "away_score": 0,
                        "home_score": 0,
                    }
                    added += 1
                save_league_direct(code, league)
                st.success(f"Pulled {added} new games into '{s_name}'!")

        st.divider()
        st.subheader("4. Grade Final Scores, Slate Penalties, Reset & Playoffs")
        if st.button("🔄 Auto-Pull Completed Scores (1 API Credit)"):
            key = st.secrets.get("ODDS_API_KEY", "")
            sport_key = SPORT_KEYS[rules["sport"]]
            url = f"https://api.the-odds-api.com/v4/sports/{sport_key}/scores/?apiKey={key}&daysFrom=3"
            resp = requests.get(url, timeout=15)
            if resp.status_code != 200:
                st.error(f"Scores API Error ({resp.status_code}): {resp.text}")
            else:
                synced = 0
                for ev in resp.json():
                    gid = ev.get("id")
                    if gid not in games or not ev.get("completed") or not ev.get("scores"):
                        continue
                    g = games[gid]
                    score_map = {s["name"]: int(s["score"]) for s in ev["scores"]}
                    if g["away"] in score_map and g["home"] in score_map:
                        g["away_score"] = score_map[g["away"]]
                        g["home_score"] = score_map[g["home"]]
                        synced += 1
                save_league_direct(code, league)
                st.success(f"Synced {synced} completed game scores. Review and tap Mark Final below.")
                st.rerun()

        for gid, g in games.items():
            gc1, gc2, gc3, gc4 = st.columns([3, 1, 1, 1])
            with gc1:
                st.write(f"**{g['away']} @ {g['home']}** ({g.get('slate','')}) {'✅' if g.get('final') else ''}")
            with gc2:
                a_sc = st.number_input("Away", value=int(g.get("away_score", 0)), key=f"as_{gid}")
            with gc3:
                h_sc = st.number_input("Home", value=int(g.get("home_score", 0)), key=f"hs_{gid}")
            with gc4:
                if st.button("Mark Final", key=f"fin_{gid}"):
                    for b in bets:
                        if not b.get("is_parlay") and b["game_id"] == gid:
                            reverse_bet_payout(b, players)

                    g["away_score"] = int(a_sc)
                    g["home_score"] = int(h_sc)
                    g["final"] = True

                    for b in bets:
                        if b.get("is_parlay"):
                            if any(lg.get("game_id") == gid for lg in b.get("legs", [])):
                                grade_parlay_if_ready(b, games, players, float(rules["win_payout"]))
                            continue

                        if b["game_id"] == gid:
                            sel = b["selection"]
                            w = float(b["wager"])
                            won = None
                            if sel.startswith(g["away"]):
                                diff = (a_sc + g["away_spread"]) - h_sc
                                won = True if diff > 0 else (None if diff == 0 else False)
                            elif sel.startswith(g["home"]):
                                diff = (h_sc + g["home_spread"]) - a_sc
                                won = True if diff > 0 else (None if diff == 0 else False)
                            elif sel.startswith("Over"):
                                tot_sc = a_sc + h_sc
                                won = True if tot_sc > g["total"] else (None if tot_sc == g["total"] else False)
                            elif sel.startswith("Under"):
                                tot_sc = a_sc + h_sc
                                won = True if tot_sc < g["total"] else (None if tot_sc == g["total"] else False)

                            p_obj = players.get(b["player"])
                            if won is True:
                                pay = round(w * float(rules["win_payout"]), 2)
                                b["status"], b["payout"] = "Won", pay
                                if p_obj:
                                    p_obj["points"] = round(float(p_obj["points"]) + pay, 2)
                                    p_obj["wins"] = p_obj.get("wins", 0) + 1
                            elif won is None:
                                b["status"], b["payout"] = "Push", w
                                if p_obj:
                                    p_obj["points"] = round(float(p_obj["points"]) + w, 2)
                                    p_obj["pushes"] = p_obj.get("pushes", 0) + 1
                            else:
                                b["status"], b["payout"] = "Lost", 0.0
                                if p_obj:
                                    p_obj["losses"] = p_obj.get("losses", 0) + 1

                    save_league_direct(code, league)
                    st.success(f"Graded {g['away']} {a_sc} - {g['home']} {h_sc}!")
                    st.rerun()

        slates = sorted({g.get("slate", "Main") for g in games.values()} | set(slate_reqs.keys()))
        if slates:
            sa1, sa2 = st.columns([2, 1])
            with sa1:
                audit_slate = st.selectbox("Select Slate to Audit Penalties", slates)
            with sa2:
                req_picks = st.number_input(
                    "Required Picks on Slate",
                    min_value=0,
                    max_value=20,
                    value=int(slate_reqs.get(audit_slate, 1)),
                )
            if audit_slate in penalized_slates:
                st.caption(f"'{audit_slate}' already penalized.")
            elif st.button("Deduct Missed-Game Penalties"):
                slate_reqs[audit_slate] = int(req_picks)
                per_miss = float(rules["missed_penalty"])
                summary = []
                for pname, p in players.items():
                    placed = sum(1 for b in bets if b["player"] == pname and b.get("slate", "Main") == audit_slate)
                    shortfall = max(0, int(req_picks) - placed)
                    if shortfall > 0:
                        dock = round(shortfall * per_miss, 2)
                        p["points"] = round(float(p["points"]) - dock, 2)
                        summary.append(f"{pname}: -{dock:.2f}")
                penalized_slates.append(audit_slate)
                save_league_direct(code, league)
                st.success("Applied penalties: " + (", ".join(summary) if summary else "none needed."))
                st.rerun()

        pr_col, rs_col = st.columns(2)
        with pr_col:
            if st.button("🏆 Trigger Playoff Reset"):
                survivors = {}
                by_div = {}
                for pname, p in players.items():
                    by_div.setdefault(p["division"], []).append((pname, p))
                for div_name, plist in by_div.items():
                    plist.sort(key=lambda x: x[1]["points"], reverse=True)
                    for pname, p in plist[: int(rules["playoff_top_n"])]:
                        p["points"] = float(rules["playoff_reset_pts"])
                        survivors[pname] = p
                league["players"] = survivors
                save_league_direct(code, league)
                st.success("Playoff reset complete!")
                st.rerun()
        with rs_col:
            wipe_roster = st.checkbox("Also clear all players & PINs")
            if st.button("🔄 Full Season Reset"):
                fresh = default_league_state(code, rules["sport"])
                fresh["rules"] = dict(rules)
                if not wipe_roster:
                    for pname, p in players.items():
                        fresh["players"][pname] = {
                            "division": p["division"],
                            "points": float(rules["starting_points"]),
                            "wins": 0,
                            "losses": 0,
                            "pushes": 0,
                            "pin": p.get("pin", ""),
                        }
                save_league_direct(code, fresh)
                st.success("League reset complete!")
                st.rerun()
