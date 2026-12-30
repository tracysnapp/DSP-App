import datetime
import math
import pandas as pd
from engine import get_local_now
from modules.roster import _normalize_person_name, get_driver_bounce_back_history

from .common import (
    BACK_HALF_INDICES,
    DAY_ORDER,
    FRONT_HALF_INDICES,
    ROUTE_DRIVER_SHIFTS,
    WORK_SHIFTS,
    _find_day_column,
)
from .standing_rules import (
    apply_standing_schedules_to_df,
    get_driver_rule_constraints,
    normalize_standing_rules,
)


def _get_trailing_work_streak(driver_name_lower, prev_week_df, work_shifts):
    if prev_week_df is None or prev_week_df.empty or "Driver Name" not in prev_week_df.columns:
        return 0
    match = prev_week_df[
        prev_week_df["Driver Name"].astype(str).str.strip().str.lower() == driver_name_lower
    ]
    if match.empty:
        return 0
    row = match.iloc[0]
    streak = 0
    for d in reversed(DAY_ORDER):
        col = _find_day_column(prev_week_df.columns, d)
        if not col:
            break
        if str(row.get(col, "")).strip() in work_shifts:
            streak += 1
        else:
            break
    return streak


def _get_prior_week_worked_days(driver_name_lower, prev_week_df, work_shifts):
    if prev_week_df is None or prev_week_df.empty or "Driver Name" not in prev_week_df.columns:
        return set()
    match = prev_week_df[
        prev_week_df["Driver Name"].astype(str).str.strip().str.lower() == driver_name_lower
    ]
    if match.empty:
        return set()
    row = match.iloc[0]
    return {
        d
        for d in DAY_ORDER
        if (col := _find_day_column(prev_week_df.columns, d))
        and str(row.get(col, "")).strip() in work_shifts
    }


def _would_exceed_consecutive_limit(
    row,
    day_headers,
    candidate_idx,
    work_shifts,
    trailing_prev_streak=0,
    max_consecutive=5,
):
    worked = [str(row.get(dh, "")).strip() in work_shifts for dh in day_headers]
    worked[candidate_idx] = True
    streak = trailing_prev_streak
    for is_working in worked:
        if is_working:
            streak += 1
            if streak > max_consecutive:
                return True
        else:
            streak = 0
    return False


def _compute_attendance_penalty_map(attendance_log_df=None):
    """Computes trailing 30-day attendance penalty points per driver (ignoring excused call-outs & VTO)."""
    if attendance_log_df is None:
        try:
            from engine import load_local_attendance_log
            attendance_log_df = load_local_attendance_log()
        except Exception:
            attendance_log_df = pd.DataFrame()

    penalties = {}
    if attendance_log_df is None or attendance_log_df.empty or "Driver Name" not in attendance_log_df.columns:
        return penalties

    cutoff = get_local_now().date() - datetime.timedelta(days=30)
    for _, row in attendance_log_df.iterrows():
        dn = str(row.get("Driver Name", "")).strip().lower()
        if not dn:
            continue
        try:
            if pd.to_datetime(row.get("Date")).date() < cutoff:
                continue
        except Exception:
            pass

        inf = str(row.get("Infraction Type", "")).upper()
        if "EXCUSED" in inf or "VTO" in inf:
            continue

        if "NCNS" in inf or "NO-CALL" in inf or "NO-SHOW" in inf:
            pts = 15.0
        elif "CALL-OUT" in inf or "CALL OUT" in inf or "CALLOUT" in inf:
            pts = 6.0
        elif "LATE" in inf:
            pts = 2.0
        else:
            pts = 0.0
        penalties[dn] = penalties.get(dn, 0.0) + pts

    return penalties


def _ordered_candidate_day_indices(
    df,
    day_headers,
    buffered_targets,
    route_driver_shifts,
    driver_pref,
    allow_overflow,
    prior_worked_prefixes=None,
):
    prior_worked_prefixes = prior_worked_prefixes or set()

    def _day_sort_key(i):
        dh = day_headers[i]
        d_prefix = dh.split()[0]
        is_prior_day = 1 if d_prefix in prior_worked_prefixes else 0
        rem_cap = buffered_targets[dh] - len(df[df[dh].isin(route_driver_shifts)])
        if "Front" in driver_pref:
            is_pref_half = 1 if i in FRONT_HALF_INDICES else 0
        elif "Back" in driver_pref:
            is_pref_half = 1 if i in BACK_HALF_INDICES else 0
        else:
            is_pref_half = 1
        return (is_prior_day, is_pref_half, rem_cap)

    if "Front" in driver_pref:
        base_indices = list(FRONT_HALF_INDICES) + (
            [i for i in range(len(day_headers)) if i not in FRONT_HALF_INDICES]
            if allow_overflow
            else []
        )
    elif "Back" in driver_pref:
        base_indices = list(BACK_HALF_INDICES) + (
            [i for i in range(len(day_headers)) if i not in BACK_HALF_INDICES]
            if allow_overflow
            else []
        )
    else:
        base_indices = list(range(len(day_headers)))

    return sorted(base_indices, key=_day_sort_key, reverse=True)


def find_locked_day_score_warnings(
    schedule_df,
    day_headers,
    expected_routes_dict,
    drivers_df=None,
    standing_rules_dict=None,
    attendance_log_df=None,
):
    """
    Identifies drivers holding a route slot via a Locked Standing Rule (fixed day or quota)
    who would have fallen below the day's buffered route cap (+20%) based on merit score alone.
    """
    if schedule_df is None or schedule_df.empty or not day_headers:
        return []

    norm_rules = normalize_standing_rules(standing_rules_dict)
    if not norm_rules:
        return []

    att_penalties = _compute_attendance_penalty_map(attendance_log_df)

    ref_start_date = None
    try:
        ref_start_date = pd.to_datetime(day_headers[0], format="%a %d %b", errors="coerce").date()
    except Exception:
        ref_start_date = None
    bounce_history = get_driver_bounce_back_history(
        target_date=ref_start_date if ref_start_date else get_local_now().date(),
        attendance_log_df=attendance_log_df,
    )

    score_map = {}
    if drivers_df is not None and not drivers_df.empty and "Driver Name" in drivers_df.columns:
        s_col = next((c for c in drivers_df.columns if "score" in c.lower() or "rank" in c.lower()), None)
        if s_col:
            for _, r in drivers_df.iterrows():
                dn = str(r.get("Driver Name", "")).strip().lower()
                try:
                    score_map[dn] = float(r.get(s_col, 100.0))
                except Exception:
                    score_map[dn] = 100.0

    def _effective_score(raw_name):
        dn = str(raw_name).strip().lower()
        base_sc = score_map.get(dn, 100.0)
        b_info = bounce_history.get(_normalize_person_name(dn), {})
        b_boost = float(b_info.get("boost_points", 0.0)) + (1000.0 if b_info.get("is_protected") else 0.0)
        return round(base_sc - att_penalties.get(dn, 0.0) + b_boost, 1)

    buffered_targets = {
        dh: (
            int(math.ceil(expected_routes_dict.get(dh, 0) * 1.20))
            if expected_routes_dict.get(dh, 0) > 0
            else 0
        )
        for dh in day_headers
    }

    route_driver_shifts = list(ROUTE_DRIVER_SHIFTS)
    warnings = []

    for dh in day_headers:
        cap = buffered_targets.get(dh, 0)
        if cap <= 0:
            continue
        d_prefix = dh.split()[0]

        day_candidates = []
        for _, row in schedule_df.iterrows():
            d_name = str(row.get("Driver Name", "")).strip()
            if not d_name:
                continue
            val = str(row.get(dh, "")).strip()
            if val not in route_driver_shifts:
                continue

            c_info = get_driver_rule_constraints(norm_rules, d_name.lower())
            is_fixed_locked = d_prefix in c_info["fixed_shifts"] and c_info["fixed_shifts"][d_prefix] == val
            quota_shifts = {q["shift"] for q in c_info["quota_rules"]}
            is_quota_locked = val in quota_shifts

            day_candidates.append(
                {
                    "driver_name": d_name,
                    "shift": val,
                    "score": _effective_score(d_name),
                    "is_locked": is_fixed_locked or is_quota_locked,
                }
            )

        if len(day_candidates) <= cap:
            continue

        day_candidates.sort(key=lambda x: (-x["score"], x["driver_name"]))
        cutoff_score = day_candidates[cap - 1]["score"]

        for rank_idx, entry in enumerate(day_candidates, start=1):
            if rank_idx > cap and entry["is_locked"]:
                warnings.append(
                    {
                        "driver_name": entry["driver_name"],
                        "day": dh,
                        "shift": entry["shift"],
                        "rank": rank_idx,
                        "cap": cap,
                        "score": entry["score"],
                        "cutoff_score": cutoff_score,
                    }
                )

    return warnings


def auto_generate_pattern_weekly_schedule(
    schedule_df,
    day_headers,
    expected_routes_dict,
    drivers_df=None,
    target_shifts_per_driver=4,
    min_shifts_per_driver=2,
    prev_week_schedule_df=None,
    max_consecutive_days=5,
    clear_existing_non_pto=False,
    standing_rules_dict=None,
    attendance_log_df=None,
):
    if schedule_df is None or schedule_df.empty:
        return schedule_df

    df = schedule_df.copy()
    work_shifts = list(WORK_SHIFTS)
    route_driver_shifts = list(ROUTE_DRIVER_SHIFTS)
    protected_statuses = ["Rqst Off", "Off", "🚫 Off", "On-Call"]

    norm_rules = normalize_standing_rules(standing_rules_dict)

    if clear_existing_non_pto:
        for idx, row in df.iterrows():
            for dh in day_headers:
                if str(row.get(dh, "")).strip() not in protected_statuses:
                    df.at[idx, dh] = ""

    if norm_rules:
        df = apply_standing_schedules_to_df(
            df,
            day_headers,
            norm_rules,
            overwrite_existing=clear_existing_non_pto,
            expected_routes_dict=expected_routes_dict,
        )

    pref_map, score_map, role_map = {}, {}, {}
    att_penalties = _compute_attendance_penalty_map(attendance_log_df)

    ref_start_date = None
    if day_headers:
        try:
            ref_start_date = pd.to_datetime(day_headers[0], format="%a %d %b", errors="coerce").date()
        except Exception:
            ref_start_date = None
    bounce_history = get_driver_bounce_back_history(
        target_date=ref_start_date if ref_start_date else get_local_now().date(),
        attendance_log_df=attendance_log_df,
    )

    if drivers_df is not None and not drivers_df.empty and "Driver Name" in drivers_df.columns:
        p_col = next(
            (c for c in drivers_df.columns if "pref" in c.lower() or "shift" in c.lower() or "pattern" in c.lower()),
            None,
        )
        s_col = next((c for c in drivers_df.columns if "score" in c.lower() or "rank" in c.lower()), None)
        r_col = next((c for c in drivers_df.columns if "role" in c.lower()), None)

        for _, r in drivers_df.iterrows():
            d_name = str(r.get("Driver Name", "")).strip().lower()
            b_info = bounce_history.get(_normalize_person_name(d_name), {})
            b_boost = float(b_info.get("boost_points", 0.0)) + (1000.0 if b_info.get("is_protected") else 0.0)
            if p_col:
                pref_map[d_name] = str(r.get(p_col, "Any")).strip()
            if r_col:
                role_map[d_name] = str(r.get(r_col, "Driver Associate")).strip()
            if s_col:
                try:
                    base_sc = float(r.get(s_col, 100.0))
                except Exception:
                    base_sc = 100.0
                score_map[d_name] = base_sc - att_penalties.get(d_name, 0.0) + b_boost

    def _row_priority_score(raw_name):
        dn = str(raw_name).strip().lower()
        if dn in score_map:
            return score_map[dn]
        b_info = bounce_history.get(_normalize_person_name(dn), {})
        b_boost = float(b_info.get("boost_points", 0.0)) + (1000.0 if b_info.get("is_protected") else 0.0)
        return 100.0 - att_penalties.get(dn, 0.0) + b_boost

    df["__temp_score"] = df["Driver Name"].map(_row_priority_score)
    df = df.sort_values(by="__temp_score", ascending=False).reset_index(drop=True)

    buffered_targets = {
        dh: (
            int(math.ceil(expected_routes_dict.get(dh, 0) * 1.20))
            if expected_routes_dict.get(dh, 0) > 0
            else 0
        )
        for dh in day_headers
    }

    trailing_streaks = {
        idx: _get_trailing_work_streak(
            str(row.get("Driver Name", "")).strip().lower(), prev_week_schedule_df, work_shifts
        )
        for idx, row in df.iterrows()
    }
    prior_worked_map = {
        idx: _get_prior_week_worked_days(
            str(row.get("Driver Name", "")).strip().lower(), prev_week_schedule_df, work_shifts
        )
        for idx, row in df.iterrows()
    }

    for idx, row in df.iterrows():
        d_name = str(row.get("Driver Name", "")).strip().lower()
        constraints = get_driver_rule_constraints(norm_rules, d_name)
        quota_rules = constraints["quota_rules"]
        if not quota_rules:
            continue

        blocked_days = constraints["blocked_days"]
        driver_pref = pref_map.get(d_name, "Any").title()
        sorted_quotas = sorted(quota_rules, key=lambda q: 0 if q["shift"] not in ["Driver", "ORE"] else 1)

        for q_rule in sorted_quotas:
            target_shift = q_rule["shift"]
            already_assigned = sum(1 for dh in day_headers if str(df.at[idx, dh]).strip() == target_shift)
            remaining = int(q_rule["days_per_week"]) - already_assigned
            if remaining <= 0:
                continue

            for day_idx in _ordered_candidate_day_indices(
                df, day_headers, buffered_targets, route_driver_shifts, driver_pref, True, prior_worked_map[idx]
            ):
                if remaining <= 0:
                    break
                dh = day_headers[day_idx]
                if dh.split()[0] in blocked_days or buffered_targets[dh] <= 0:
                    continue
                if str(df.at[idx, dh]).strip().lower() not in ["", "none", "nan"]:
                    continue
                if _would_exceed_consecutive_limit(
                    df.loc[idx], day_headers, day_idx, work_shifts, trailing_streaks[idx], max_consecutive_days
                ):
                    continue
                df.at[idx, dh] = target_shift
                remaining -= 1

    strictly_locked_drivers = {
        dn_key
        for dn_key in norm_rules
        if get_driver_rule_constraints(norm_rules, dn_key)["lock_only_fixed_days"]
        or len(get_driver_rule_constraints(norm_rules, dn_key)["quota_rules"]) > 0
    }

    def _assign_shifts_up_to_cap(shift_cap, allow_overflow_for_minimum=False):
        for idx, row in df.iterrows():
            d_name = str(row.get("Driver Name", "")).strip().lower()
            if d_name in strictly_locked_drivers:
                continue
            blocked_days = get_driver_rule_constraints(norm_rules, d_name)["blocked_days"]
            current_shifts = sum(1 for dh in day_headers if str(df.at[idx, dh]).strip() in work_shifts)
            if current_shifts >= shift_cap:
                continue

            driver_pref = pref_map.get(d_name, "Any").title()
            driver_role = role_map.get(d_name, "Driver Associate").lower()

            for day_idx in _ordered_candidate_day_indices(
                df,
                day_headers,
                buffered_targets,
                route_driver_shifts,
                driver_pref,
                allow_overflow_for_minimum,
                prior_worked_map[idx],
            ):
                if current_shifts >= shift_cap:
                    break
                dh = day_headers[day_idx]
                if dh.split()[0] in blocked_days or buffered_targets[dh] <= 0:
                    continue
                if str(df.at[idx, dh]).strip().lower() not in ["", "none", "nan"]:
                    continue
                if len(df[df[dh].isin(route_driver_shifts)]) >= buffered_targets[dh]:
                    continue
                if _would_exceed_consecutive_limit(
                    df.loc[idx], day_headers, day_idx, work_shifts, trailing_streaks[idx], max_consecutive_days
                ):
                    continue

                if "operations manager" in driver_role or "dispatcher" in driver_role:
                    shift_label = "OPS-AM" if len(df[df[dh] == "OPS-AM"]) <= len(df[df[dh] == "OPS-PM"]) else "OPS-PM"
                else:
                    shift_label = "Driver"
                df.at[idx, dh] = shift_label
                current_shifts += 1

    _assign_shifts_up_to_cap(min_shifts_per_driver, allow_overflow_for_minimum=True)
    _assign_shifts_up_to_cap(target_shifts_per_driver, allow_overflow_for_minimum=False)

    df = df.drop(columns=["__temp_score"], errors="ignore")
    sort_cols = [c for c in ["First Name", "Last Name", "Driver Name"] if c in df.columns]
    if sort_cols:
        df = df.sort_values(by=sort_cols, ascending=True).reset_index(drop=True)
    return df


def calculate_driver_attendance_metrics(schedule_df, attendance_log_df):
    """Cross-references scheduled shift counts against unexcused attendance infractions."""
    if schedule_df is None or schedule_df.empty:
        return pd.DataFrame(
            columns=[
                "Driver Name",
                "Scheduled Shifts",
                "Late Starts",
                "Call-Outs",
                "No-Shows",
                "Incomplete Shifts",
                "Total Infractions",
                "Reliability Rating",
            ]
        )

    infractions_by_driver = {}
    if attendance_log_df is not None and not attendance_log_df.empty:
        for _, row in attendance_log_df.iterrows():
            d = str(row.get("Driver Name", "")).strip()
            itype = str(row.get("Infraction Type", "")).strip().upper()
            if not d or "EXCUSED" in itype or "VTO" in itype:
                continue
            infractions_by_driver.setdefault(
                d, {"LATE": 0, "CALLOUT": 0, "NOSHOW": 0, "INCOMPLETE": 0}
            )
            if "LATE" in itype:
                infractions_by_driver[d]["LATE"] += 1
            elif "CALL-OUT" in itype or "CALLOUT" in itype or "CALL OUT" in itype:
                infractions_by_driver[d]["CALLOUT"] += 1
            elif "NO-SHOW" in itype or "NOSHOW" in itype or "NCNS" in itype or "NO-CALL" in itype:
                infractions_by_driver[d]["NOSHOW"] += 1
            elif "INCOMPLETE" in itype or "LEFT EARLY" in itype:
                infractions_by_driver[d]["INCOMPLETE"] += 1

    day_cols = [c for d in DAY_ORDER if (c := _find_day_column(schedule_df.columns, d))]
    records = []
    for _, row in schedule_df.iterrows():
        d_name = str(row.get("Driver Name", "")).strip()
        if not d_name:
            continue
        scheduled_cnt = sum(
            1
            for col in day_cols
            if str(row.get(col, "")).strip().upper()
            in [
                "DRIVER", "ORE", "ORE - RIDER", "SWEEPER", "HELPER",
                "OPS-AM", "OPS-PM", "OPS", "ON-CALL", "STANDBY",
            ]
        )
        d_counts = infractions_by_driver.get(
            d_name, {"LATE": 0, "CALLOUT": 0, "NOSHOW": 0, "INCOMPLETE": 0}
        )
        total_inf = sum(d_counts.values())
        if total_inf == 0:
            rating = "⭐⭐⭐⭐⭐ Excellent"
        elif total_inf <= 2:
            rating = "⭐⭐⭐⭐ Good"
        elif total_inf <= 4:
            rating = "⚠️ Needs Improvement"
        else:
            rating = "🚨 Critical Action Required"

        records.append(
            {
                "Driver Name": d_name,
                "Scheduled Shifts": scheduled_cnt,
                "Late Starts": d_counts["LATE"],
                "Call-Outs": d_counts["CALLOUT"],
                "No-Shows": d_counts["NOSHOW"],
                "Incomplete Shifts": d_counts["INCOMPLETE"],
                "Total Infractions": total_inf,
                "Reliability Rating": rating,
            }
        )

    return (
        pd.DataFrame(records)
        .sort_values(by=["Total Infractions", "Driver Name"], ascending=[False, True])
        .reset_index(drop=True)
    )
