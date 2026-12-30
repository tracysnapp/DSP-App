import datetime
import pandas as pd
import streamlit as st
from engine import (
    get_local_now,
    get_local_today,
    load_local_attendance_log,
    load_local_schedule,
)
from modules.fleet import _clean_id_str
from modules.roster import get_prioritized_reserve_drivers
from modules.week_utils import get_current_amazon_week_info


def get_fleet_cols(df: pd.DataFrame):
    """Returns (van_name_col, size_bracket_col, vehicle_type_col) for a fleet DataFrame."""
    if df is None or df.empty:
        return "Van Bumper", None, None

    name_col = next(
        (
            c
            for c in df.columns
            if str(c).strip().lower() in ["van bumper", "vehiclename", "bumper"]
        ),
        df.columns[0],
    )
    st_col = next(
        (
            c
            for c in df.columns
            if str(c).strip().lower() in ["size bracket", "st", "servicetype"]
        ),
        None,
    )
    type_col = next(
        (
            c
            for c in df.columns
            if str(c).strip().lower() in ["type_clean", "vehicle type"]
        ),
        None,
    )
    return name_col, st_col, type_col


def get_active_phone_map(phones_df: pd.DataFrame) -> dict:
    """Returns {device_clean: number_clean} strictly for ACTIVE phones with .0 artifacts stripped."""
    if phones_df is None or phones_df.empty:
        return {}
    p_active = (
        phones_df[phones_df["status_clean"].astype(str).str.upper() == "ACTIVE"]
        if "status_clean" in phones_df.columns
        else phones_df
    )
    return {
        _clean_id_str(row["device_clean"]): _clean_id_str(row["number_clean"])
        for _, row in p_active.iterrows()
        if _clean_id_str(row["device_clean"])
    }


def format_van_with_recency_and_size(van_bumper, fleet_df, last_driven_map):
    bmp = str(van_bumper).strip()
    st_val = "M"
    v_type = ""

    if fleet_df is not None and not fleet_df.empty:
        name_col, st_c, type_c = get_fleet_cols(fleet_df)
        match = fleet_df[fleet_df[name_col].astype(str).str.strip() == bmp]
        if not match.empty:
            if st_c:
                st_val = str(match.iloc[0].get(st_c, "M")).strip()
            if type_c:
                v_type = str(match.iloc[0].get(type_c, "")).strip()

    recency_str = "Never driven / No history"
    if bmp in last_driven_map:
        last_date = last_driven_map[bmp]
        days_ago = (get_local_today() - last_date).days
        if days_ago == 0:
            recency_str = "Driven today"
        elif days_ago == 1:
            recency_str = "Last driven yesterday (1 day ago)"
        else:
            recency_str = f"Last driven {days_ago} days ago"

    type_part = f" ({v_type} - {st_val})" if v_type else f" ({st_val})"
    return f"{bmp}{type_part} | {recency_str}"


def get_today_schedule_df():
    """Loads the current operating week's schedule from session state or GCS."""
    curr_op_year, curr_amazon_week = get_current_amazon_week_info()
    curr_week_key = f"{int(curr_op_year)}-W{int(curr_amazon_week):02d}"

    if (
        st.session_state.get("loaded_week_key") == curr_week_key
        and "schedule_df" in st.session_state
        and st.session_state["schedule_df"] is not None
        and not st.session_state["schedule_df"].empty
    ):
        return st.session_state["schedule_df"], curr_week_key

    loaded_sch = load_local_schedule(int(curr_op_year), int(curr_amazon_week))
    if loaded_sch is not None and not loaded_sch.empty:
        st.session_state["schedule_df"] = loaded_sch
        st.session_state["loaded_week_key"] = curr_week_key
    return loaded_sch, curr_week_key


def get_today_col_in_schedule(sch_df: pd.DataFrame):
    if sch_df is None or sch_df.empty:
        return None
    today_abbr = get_local_now().strftime("%a").lower()
    for c in sch_df.columns:
        if str(c).strip().lower().startswith(today_abbr):
            return c
    return None


def get_active_routed_names() -> list:
    """Extracts all Driver and Helper names currently on the interactive dispatch roster."""
    roster_df = st.session_state.get("current_roster")
    if roster_df is None or roster_df.empty:
        return []

    routed = []
    if "Driver" in roster_df.columns:
        routed.extend(roster_df["Driver"].dropna().astype(str).str.strip().tolist())
    if "Helper" in roster_df.columns:
        routed.extend(roster_df["Helper"].dropna().astype(str).str.strip().tolist())
    return [
        n
        for n in routed
        if n
        and n.lower() not in ["nan", "none", "null", "unassigned", "unassigned sweeper"]
    ]


def get_smart_backfill_options(
    roster_df: pd.DataFrame,
    today_sch_df: pd.DataFrame,
    drivers_df: pd.DataFrame,
) -> list:
    """
    Builds a ranked Smart Backfill list for morning call-outs/NCNS:
      Tier 1: Rostered Sweepers (already on-site / ready to hot-swap into a route)
      Tier 2: On-Call Standby (capped 17:30 standby bench)
      Tier 3: Off drivers with <= 3 scheduled work shifts this week (avoids OT)
    Ranked within each tier by 30-day attendance reliability & Overall Score.
    Returns list of (display_label, driver_name).
    """
    active_routed = set()
    if roster_df is not None and not roster_df.empty:
        if "Driver" in roster_df.columns:
            active_routed.update(
                roster_df["Driver"].dropna().astype(str).str.strip().str.lower().tolist()
            )
        if "Helper" in roster_df.columns:
            active_routed.update(
                roster_df["Helper"].dropna().astype(str).str.strip().str.lower().tolist()
            )

    score_map = {}
    if drivers_df is not None and not drivers_df.empty and "Driver Name" in drivers_df.columns:
        for _, r in drivers_df.iterrows():
            nm = str(r.get("Driver Name", "")).strip().lower()
            try:
                sc = float(r.get("Overall Score", 100.0))
            except Exception:
                sc = 100.0
            score_map[nm] = sc

    att_df = st.session_state.get("attendance_log_df")
    if att_df is None:
        att_df = load_local_attendance_log()
    att_pen = {}
    cutoff = get_local_today() - datetime.timedelta(days=30)
    if att_df is not None and not att_df.empty and "Driver Name" in att_df.columns:
        for _, r in att_df.iterrows():
            nm = str(r.get("Driver Name", "")).strip().lower()
            try:
                if pd.to_datetime(r.get("Date")).date() < cutoff:
                    continue
            except Exception:
                pass
            inf = str(r.get("Infraction Type", "")).upper()
            pts = (
                15
                if ("NCNS" in inf or "NO-CALL" in inf)
                else (6 if "CALL" in inf else 2)
            )
            att_pen[nm] = att_pen.get(nm, 0) + pts

    results = []
    seen_names = set()

    if today_sch_df is not None and not today_sch_df.empty and "Driver Name" in today_sch_df.columns:
        today_col = get_today_col_in_schedule(today_sch_df)
        day_cols = [c for c in today_sch_df.columns if c != "Driver Name"]
        work_codes = ["Driver", "Sweeper", "Helper", "OPS-AM", "OPS-PM"]

        candidates = []
        for _, row in today_sch_df.iterrows():
            name = str(row.get("Driver Name", "")).strip()
            if not name:
                continue
            nm_l = name.lower()
            if nm_l in active_routed:
                continue

            today_status = str(row.get(today_col, "")).strip() if today_col else ""
            wk_shifts = sum(
                1 for c in day_cols if str(row.get(c, "")).strip() in work_codes
            )

            if today_status == "Sweeper":
                tier = 1
                tag = f"🧹 SWEEPER | {wk_shifts} shifts/wk"
            elif today_status == "On-Call":
                tier = 2
                tag = f"📲 ON-CALL | {wk_shifts} shifts/wk"
            elif today_status in ["Off", ""] and wk_shifts <= 3:
                tier = 3
                tag = f"🟢 OFF (No OT: {wk_shifts} shifts/wk)"
            else:
                continue

            net_score = round(score_map.get(nm_l, 100.0) - att_pen.get(nm_l, 0), 1)
            candidates.append(
                (tier, -net_score, wk_shifts, name, f"[{tag} | Net: {net_score}] {name}")
            )

        candidates.sort(key=lambda x: (x[0], x[1], x[2], x[3]))
        for _, _, _, name, lbl in candidates:
            results.append((lbl, name))
            seen_names.add(name.lower())

    day_name = get_local_now().strftime("%a")
    fallback_reserves = get_prioritized_reserve_drivers(
        roster_df, today_sch_df, drivers_df, day_of_week=day_name
    )
    for lbl, name in fallback_reserves:
        if name.lower() not in seen_names:
            results.append((lbl, name))
            seen_names.add(name.lower())

    return results
