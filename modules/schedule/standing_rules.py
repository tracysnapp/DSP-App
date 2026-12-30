from .common import DAY_ORDER, _find_day_column


def normalize_standing_rules(standing_rules_dict):
    if not standing_rules_dict or not isinstance(standing_rules_dict, dict):
        return {}

    normalized = {}
    for raw_key, val in standing_rules_dict.items():
        if not isinstance(val, dict):
            continue
        dn_key = str(raw_key).strip().lower()
        if not dn_key:
            continue

        disp_name = str(val.get("display_name", raw_key)).strip()
        raw_rules = val.get("rules")

        if isinstance(raw_rules, list):
            clean_rules = []
            for idx, r in enumerate(raw_rules):
                if not isinstance(r, dict):
                    continue
                shift = str(r.get("shift", "")).strip()
                if not shift:
                    continue
                mode = str(r.get("mode", "")).strip()
                days = [str(d).strip() for d in r.get("days", []) if str(d).strip() in DAY_ORDER]
                try:
                    dpw = int(r.get("days_per_week", 0))
                except Exception:
                    dpw = 0

                if not mode:
                    mode = "Fixed Days" if days else "Weekly Quota"
                if mode == "Fixed Days" and not days:
                    continue
                if mode == "Weekly Quota" and dpw <= 0:
                    continue

                clean_rules.append(
                    {
                        "rule_id": str(r.get("rule_id") or f"r_{idx}"),
                        "mode": mode,
                        "days": days if mode == "Fixed Days" else [],
                        "days_per_week": dpw if mode == "Weekly Quota" else len(days),
                        "shift": shift,
                        "lock_only_fixed_days": bool(r.get("lock_only_fixed_days", False)),
                    }
                )
            if clean_rules:
                normalized[dn_key] = {"display_name": disp_name, "rules": clean_rules}
        else:
            days = [str(d).strip() for d in val.get("days", []) if str(d).strip() in DAY_ORDER]
            shift = str(val.get("shift", "")).strip()
            if days and shift:
                normalized[dn_key] = {
                    "display_name": disp_name,
                    "rules": [
                        {
                            "rule_id": "legacy_0",
                            "mode": "Fixed Days",
                            "days": days,
                            "days_per_week": len(days),
                            "shift": shift,
                            "lock_only_fixed_days": bool(val.get("lock_only_fixed_days", True)),
                        }
                    ],
                }

    return normalized


def get_driver_rule_constraints(standing_rules_dict, driver_name):
    norm = normalize_standing_rules(standing_rules_dict)
    entry = norm.get(str(driver_name).strip().lower(), {})
    rules = entry.get("rules", [])

    blocked_days = set()
    fixed_shifts = {}
    quota_rules = []
    lock_only = False

    for r in rules:
        shift = r.get("shift", "")
        mode = r.get("mode", "Fixed Days")
        if shift == "Cannot Work":
            for d in r.get("days", []):
                blocked_days.add(d)
        elif mode == "Fixed Days":
            for d in r.get("days", []):
                fixed_shifts[d] = shift
            if r.get("lock_only_fixed_days", False):
                lock_only = True
        elif mode == "Weekly Quota":
            dpw = int(r.get("days_per_week", 0))
            if dpw > 0 and shift:
                quota_rules.append({"shift": shift, "days_per_week": dpw})

    return {
        "blocked_days": blocked_days,
        "fixed_shifts": fixed_shifts,
        "quota_rules": quota_rules,
        "lock_only_fixed_days": lock_only,
    }


def apply_standing_schedules_to_df(
    schedule_df,
    day_headers,
    standing_rules_dict,
    overwrite_existing=False,
    expected_routes_dict=None,
):
    if (
        schedule_df is None
        or schedule_df.empty
        or not standing_rules_dict
        or "Driver Name" not in schedule_df.columns
    ):
        return schedule_df

    norm_rules = normalize_standing_rules(standing_rules_dict)
    if not norm_rules:
        return schedule_df

    df = schedule_df.copy()
    day_prefix_to_header = {
        d_prefix: matched
        for d_prefix in DAY_ORDER
        if (matched := _find_day_column(day_headers, d_prefix))
    }

    closed_headers = set()
    if expected_routes_dict:
        for dh in day_headers:
            try:
                if int(expected_routes_dict.get(dh, 1)) <= 0:
                    closed_headers.add(dh)
            except Exception:
                pass

    for idx, row in df.iterrows():
        dn_lower = str(row.get("Driver Name", "")).strip().lower()
        if dn_lower not in norm_rules:
            continue

        constraints = get_driver_rule_constraints(norm_rules, dn_lower)
        blocked_days = constraints["blocked_days"]
        fixed_shifts = constraints["fixed_shifts"]

        for d_prefix, fixed_shift in fixed_shifts.items():
            if d_prefix in blocked_days:
                continue
            dh = day_prefix_to_header.get(d_prefix)
            if not dh or dh not in df.columns or dh in closed_headers:
                continue
            curr_val = str(df.at[idx, dh]).strip()
            if curr_val == "Rqst Off":
                continue
            if overwrite_existing or curr_val in ["", "None", "nan", "NaN"]:
                df.at[idx, dh] = fixed_shift

        for d_prefix in blocked_days:
            dh = day_prefix_to_header.get(d_prefix)
            if not dh or dh not in df.columns:
                continue
            curr_val = str(df.at[idx, dh]).strip()
            if curr_val == "Rqst Off":
                continue
            if overwrite_existing or curr_val in ["", "None", "nan", "NaN", "Off", "🚫 Off"]:
                df.at[idx, dh] = "🚫 Off"

    return df
