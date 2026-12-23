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

    merged["players"] = raw_data.get("players") if isinstance(raw_data.get("players"), dict) else base["players"]
    merged["games"] = raw_data.get("games") if isinstance(raw_data.get("games"), dict) else {}
    merged["bets"] = raw_data.get("bets") if isinstance(raw_data.get("bets"), list) else []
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
