import datetime
import io

import pandas as pd
import streamlit as st
from engine import (
    DISCORD_WEBHOOK_URL,
    get_local_date,
    load_local_attendance_log,
    load_local_schedule,
    load_long_range_pto_storage,
    load_standing_schedules_storage,
    load_weekly_targets_storage,
)
from modules.schedule import (
    generate_schedule_pdf,
    get_driver_rule_constraints,
    normalize_standing_rules,
)

SHIFT_OPTIONS = [
    "",
    "Driver",
    "ORE",
    "ORE - Rider",
    "Sweeper",
    "Helper",
    "OPS-AM",
    "OPS-PM",
    "On-Call",
    "Off",
    "🚫 Off",
    "Rqst Off",
]
DAY_PREFIXES = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
DEFAULT_EXPECTED_ROUTES = 40
WORK_CODES = ["Driver", "ORE", "ORE - Rider", "Sweeper", "Helper", "OPS-AM", "OPS-PM"]
ROUTE_DRIVER_CODES = ["Driver", "ORE"]
WEBHOOK_STORAGE_KEY = "__discord_1730_webhook__"
DISCORD_MAX_CHARS = 2000

# 5-minute wave time options from 7:00 AM to 2:55 PM
WAVE_TIME_OPTIONS = [
    (datetime.datetime(2026, 1, 1, 7, 0) + datetime.timedelta(minutes=5 * i))
    .strftime("%I:%M %p")
    .lstrip("0")
    for i in range(96)
]
WAVE_ROUTE_COUNT_OPTIONS = list(range(1, 16))
DEFAULT_WAVE_TIMES = ["10:40 AM", "10:55 AM", "11:00 AM", "11:15 AM"]


@st.cache_data(ttl=30, show_spinner=False)
def cached_load_scheduler_metadata():
    """Caches PTO, standing rules, weekly targets, and attendance log to avoid repeated GCS reads per click."""
    pto_df = load_long_range_pto_storage()
    standing_rules = normalize_standing_rules(load_standing_schedules_storage())
    weekly_targets = load_weekly_targets_storage()
    att_df = load_local_attendance_log()
    return pto_df, standing_rules, weekly_targets, att_df


@st.cache_data(ttl=30, show_spinner=False)
def cached_load_week_schedule(yr: int, wk_num: int):
    """Caches weekly schedule GCS/disk lookup for 30s; cleared immediately on save."""
    return load_local_schedule(year=yr, week_num=wk_num)


@st.cache_data(ttl=300, show_spinner=False)
def cached_generate_schedule_pdf(
    sched_json: str,
    day_dates_tuple: tuple,
    day_headers_tuple: tuple,
    week_num: int,
    revision_label: str,
) -> bytes:
    """Caches ReportLab PDF rendering keyed by schedule content hash."""
    df = pd.read_json(io.StringIO(sched_json), orient="split") if sched_json else pd.DataFrame()
    return generate_schedule_pdf(
        schedule_df=df,
        day_dates=list(day_dates_tuple),
        day_headers=list(day_headers_tuple),
        week_num=week_num,
        revision_label=revision_label,
    )


def invalidate_scheduler_caches():
    cached_load_scheduler_metadata.clear()
    cached_load_week_schedule.clear()
    cached_generate_schedule_pdf.clear()


def get_active_driver_names(drivers_df: pd.DataFrame) -> list:
    """Returns unique active driver names (excluding any row marked Inactive)."""
    if drivers_df is None or drivers_df.empty or "Driver Name" not in drivers_df.columns:
        return []
    if "Status" in drivers_df.columns:
        active_mask = drivers_df["Status"].astype(str).str.strip().str.upper() != "INACTIVE"
        filtered = drivers_df.loc[active_mask, "Driver Name"]
    else:
        filtered = drivers_df["Driver Name"]
    return (
        filtered.dropna()
        .astype(str)
        .str.strip()
        .loc[lambda s: s != ""]
        .unique()
        .tolist()
    )


def get_amazon_week_details(ref_date: datetime.date = None):
    """
    Calculates Amazon Sunday-Saturday week year, week number, date list, headers, and range label.
    Amazon counts the partial/opening week containing Jan 1 as Week 1, so the first full
    Sunday-start week of the year is Week 2.
    """
    if ref_date is None:
        ref_date = get_local_date()
    elif isinstance(ref_date, pd.Timestamp):
        ref_date = ref_date.date()

    days_since_sunday = (ref_date.weekday() + 1) % 7
    week_start = ref_date - datetime.timedelta(days=days_since_sunday)
    week_end = week_start + datetime.timedelta(days=6)

    amazon_year = week_start.year
    year_start = datetime.date(amazon_year, 1, 1)
    first_sun_offset = (6 - year_start.weekday()) % 7
    first_sunday = year_start + datetime.timedelta(days=first_sun_offset)

    if week_start < first_sunday:
        prev_year = amazon_year - 1
        prev_year_start = datetime.date(prev_year, 1, 1)
        prev_first_sun = prev_year_start + datetime.timedelta(
            days=(6 - prev_year_start.weekday()) % 7
        )
        amazon_year = prev_year
        prev_base = 1 if prev_year_start.weekday() == 6 else 2
        week_num = ((week_start - prev_first_sun).days // 7) + prev_base
    else:
        base_week = 1 if year_start.weekday() == 6 else 2
        week_num = ((week_start - first_sunday).days // 7) + base_week

    day_dates = [week_start + datetime.timedelta(days=i) for i in range(7)]
    day_headers = [d.strftime("%a %d %b") for d in day_dates]
    range_str = f"{week_start.strftime('%d-%b')} to {week_end.strftime('%d-%b')}"
    return amazon_year, week_num, day_dates, day_headers, range_str


def get_current_amazon_week_info(ref_date: datetime.date = None):
    """Returns (amazon_year, week_num) for external callers such as dispatch_roster.py."""
    amazon_year, week_num, _, _, _ = get_amazon_week_details(ref_date)
    return amazon_year, week_num


def get_saved_targets_for_week(weekly_targets: dict, yr: int, wk_num: int) -> dict:
    """Retrieves saved route targets with a one-time fallback to the legacy (wk_num - 1) key."""
    week_key = f"{yr}_W{wk_num:02d}"
    if week_key in weekly_targets and isinstance(weekly_targets[week_key], dict):
        return weekly_targets[week_key]
    if wk_num > 1:
        legacy_key = f"{yr}_W{wk_num - 1:02d}"
        if legacy_key in weekly_targets and isinstance(weekly_targets[legacy_key], dict):
            return weekly_targets[legacy_key]
    return {}


def get_30day_attendance_penalties(att_df: pd.DataFrame) -> dict:
    """Returns {driver_name_lower: penalty_points} over the trailing 30 days."""
    penalties = {}
    if att_df is None or att_df.empty or "Driver Name" not in att_df.columns:
        return penalties

    cutoff = get_local_date() - datetime.timedelta(days=30)
    for _, row in att_df.iterrows():
        d_name = str(row.get("Driver Name", "")).strip().lower()
        if not d_name:
            continue
        try:
            dt = pd.to_datetime(row.get("Date")).date()
            if dt < cutoff:
                continue
        except Exception:
            pass

        inf = str(row.get("Infraction Type", "")).upper()
        pts = 0
        if "NCNS" in inf or "NO-CALL" in inf:
            pts = 15
        elif "CALL-OUT" in inf or "CALL OUT" in inf or "CALLOUT" in inf:
            pts = 6
        elif "LATE" in inf:
            pts = 2
        penalties[d_name] = penalties.get(d_name, 0) + pts

    return penalties


def build_constraints_lookup(standing_rules: dict) -> dict:
    """Pre-computes constraints for every driver in standing_rules once per render."""
    lookup = {}
    if not standing_rules:
        return lookup
    for dn_key in standing_rules:
        lookup[dn_key] = get_driver_rule_constraints(standing_rules, dn_key)
    return lookup


def format_rule_basis_from_constraints(c_info: dict) -> str:
    """Builds a compact badge string from pre-computed constraint info."""
    if not c_info:
        return "⚡ Auto / Manual"
    parts = []
    if c_info.get("fixed_shifts"):
        days_str = "/".join([d for d in DAY_PREFIXES if d in c_info["fixed_shifts"]])
        parts.append(f"🔒 Fixed ({days_str})")
    if c_info.get("quota_rules"):
        q_str = ", ".join(
            [f"{q['days_per_week']}d {q['shift']}" for q in c_info["quota_rules"]]
        )
        parts.append(f"🔒 Quota ({q_str})")
    if c_info.get("blocked_days"):
        blk_str = "/".join([d for d in DAY_PREFIXES if d in c_info["blocked_days"]])
        parts.append(f"🚫 Off ({blk_str})")
    return " | ".join(parts) if parts else "⚡ Auto / Manual"


def build_pto_date_lookup(pto_df: pd.DataFrame, day_dates: list) -> dict:
    """Pre-indexes PTO ranges into {driver_lower: set_of_day_indices} in a single pass."""
    pto_lookup = {}
    if pto_df is None or pto_df.empty or "Driver Name" not in pto_df.columns:
        return pto_lookup

    week_start = day_dates[0]
    week_end = day_dates[-1]
    for _, p_row in pto_df.iterrows():
        dn = str(p_row.get("Driver Name", "")).strip().lower()
        if not dn:
            continue
        try:
            s_dt = pd.to_datetime(p_row["Start Date"]).date()
            e_dt = pd.to_datetime(p_row["End Date"]).date()
        except Exception:
            continue
        if e_dt < week_start or s_dt > week_end:
            continue
        day_set = pto_lookup.setdefault(dn, set())
        for i, d_obj in enumerate(day_dates):
            if s_dt <= d_obj <= e_dt:
                day_set.add(i)
    return pto_lookup


def get_saved_1730_webhook(weekly_targets: dict) -> str:
    return str(weekly_targets.get(WEBHOOK_STORAGE_KEY, DISCORD_WEBHOOK_URL) or "").strip()
