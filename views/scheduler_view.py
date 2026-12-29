import datetime
import hashlib
import html
import io
import math
import uuid
import pandas as pd
import streamlit as st
from engine import (
    DISCORD_WEBHOOK_URL,
    get_1730_roster_path,
    get_local_date,
    load_1730_roster_from_storage,
    load_local_attendance_log,
    load_local_drivers,
    load_local_schedule,
    load_long_range_pto_storage,
    load_standing_schedules_storage,
    load_weekly_targets_storage,
    log_dispatch_action,
    save_1730_roster_to_storage,
    save_long_range_pto_storage,
    save_standing_schedules_storage,
    save_weekly_schedule_to_storage,
    save_weekly_targets_storage,
)
from modules.roster import _normalize_person_name, get_driver_bounce_back_history
from modules.schedule import (
    apply_standing_schedules_to_df,
    auto_generate_pattern_weekly_schedule,
    generate_discord_schedule,
    generate_schedule_pdf,
    get_driver_rule_constraints,
    normalize_standing_rules,
    send_discord_webhook,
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
def _cached_load_scheduler_metadata():
    """Caches PTO, standing rules, weekly targets, and attendance log to avoid repeated GCS reads per click."""
    pto_df = load_long_range_pto_storage()
    standing_rules = normalize_standing_rules(load_standing_schedules_storage())
    weekly_targets = load_weekly_targets_storage()
    att_df = load_local_attendance_log()
    return pto_df, standing_rules, weekly_targets, att_df


@st.cache_data(ttl=30, show_spinner=False)
def _cached_load_week_schedule(yr: int, wk_num: int):
    """Caches weekly schedule GCS/disk lookup for 30s; cleared immediately on save."""
    return load_local_schedule(year=yr, week_num=wk_num)


@st.cache_data(ttl=300, show_spinner=False)
def _cached_generate_schedule_pdf(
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


def _invalidate_scheduler_caches():
    _cached_load_scheduler_metadata.clear()
    _cached_load_week_schedule.clear()
    _cached_generate_schedule_pdf.clear()


def _get_active_driver_names(drivers_df: pd.DataFrame) -> list:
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


def _get_amazon_week_details(ref_date: datetime.date = None):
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
    amazon_year, week_num, _, _, _ = _get_amazon_week_details(ref_date)
    return amazon_year, week_num


def _get_saved_targets_for_week(weekly_targets: dict, yr: int, wk_num: int) -> dict:
    """Retrieves saved route targets with a one-time fallback to the legacy (wk_num - 1) key."""
    week_key = f"{yr}_W{wk_num:02d}"
    if week_key in weekly_targets and isinstance(weekly_targets[week_key], dict):
        return weekly_targets[week_key]
    if wk_num > 1:
        legacy_key = f"{yr}_W{wk_num - 1:02d}"
        if legacy_key in weekly_targets and isinstance(weekly_targets[legacy_key], dict):
            return weekly_targets[legacy_key]
    return {}


def _build_default_wave_table(total_routes: int, num_waves: int = 4) -> pd.DataFrame:
    total_routes = max(1, int(total_routes))
    num_waves = max(1, int(num_waves))
    min_waves_needed = int(math.ceil(total_routes / 15.0))
    if num_waves < min_waves_needed:
        num_waves = min_waves_needed

    base_per_wave = total_routes // num_waves
    remainder = total_routes % num_waves

    last_default_dt = datetime.datetime(2026, 1, 1, 11, 15)
    rows = []
    for i in range(num_waves):
        cnt = base_per_wave + (1 if i < remainder else 0)
        cnt = min(15, max(1, cnt))
        if i < len(DEFAULT_WAVE_TIMES):
            w_time = DEFAULT_WAVE_TIMES[i]
        else:
            extra_idx = i - len(DEFAULT_WAVE_TIMES) + 1
            w_time = (
                (last_default_dt + datetime.timedelta(minutes=15 * extra_idx))
                .strftime("%I:%M %p")
                .lstrip("0")
            )
            if w_time not in WAVE_TIME_OPTIONS:
                w_time = "11:15 AM"

        rows.append(
            {
                "Wave": f"Wave {i + 1}",
                "Wave Time": w_time,
                "Routes": cnt,
            }
        )
    return pd.DataFrame(rows)


def _parse_wave_config_df(wave_cfg_df: pd.DataFrame):
    wave_specs = []
    wave_to_show = {}
    total_allocated_routes = 0
    local_today_str = get_local_date().strftime("%Y-%m-%d")

    if wave_cfg_df is not None and not wave_cfg_df.empty:
        for idx, row in wave_cfg_df.iterrows():
            raw_time = str(row.get("Wave Time", "")).strip()
            try:
                rt_cnt = int(float(row.get("Routes", 1)))
            except Exception:
                rt_cnt = 1
            rt_cnt = min(15, max(1, rt_cnt))

            if not raw_time or raw_time.lower() in ["nan", "none"]:
                continue

            dt = pd.to_datetime(raw_time, format="mixed", errors="coerce")
            if pd.isna(dt):
                dt = pd.to_datetime(
                    f"{local_today_str} {raw_time}",
                    errors="coerce",
                )
            if pd.notna(dt):
                w_str = dt.strftime("%I:%M %p").lstrip("0")
                s_dt = dt - pd.Timedelta(minutes=30)
                s_str = s_dt.strftime("%I:%M %p").lstrip("0")
                w_label = str(row.get("Wave", "")).strip() or f"Wave {idx + 1}"

                wave_specs.append(
                    {
                        "wave_label": w_label,
                        "wave_time": w_str,
                        "show_time": s_str,
                        "routes": rt_cnt,
                    }
                )
                wave_to_show[w_str] = s_str
                total_allocated_routes += rt_cnt

    if not wave_specs:
        wave_specs = [
            {
                "wave_label": "Wave 1",
                "wave_time": "10:40 AM",
                "show_time": "10:10 AM",
                "routes": 1,
            }
        ]
        wave_to_show = {"10:40 AM": "10:10 AM"}

    return wave_specs, wave_to_show, total_allocated_routes


def _get_30day_attendance_penalties(att_df: pd.DataFrame) -> dict:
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


def _build_constraints_lookup(standing_rules: dict) -> dict:
    """Pre-computes constraints for every driver in standing_rules once per render."""
    lookup = {}
    if not standing_rules:
        return lookup
    for dn_key in standing_rules:
        lookup[dn_key] = get_driver_rule_constraints(standing_rules, dn_key)
    return lookup


def _format_rule_basis_from_constraints(c_info: dict) -> str:
    """Builds a compact badge string from pre-computed constraint info."""
    if not c_info:
        return "⚡ Auto / Manual"
    parts = []
    if c_info.get("fixed_shifts"):
        days_str = "/".join(
            [d for d in DAY_PREFIXES if d in c_info["fixed_shifts"]]
        )
        parts.append(f"🔒 Fixed ({days_str})")
    if c_info.get("quota_rules"):
        q_str = ", ".join(
            [f"{q['days_per_week']}d {q['shift']}" for q in c_info["quota_rules"]]
        )
        parts.append(f"🔒 Quota ({q_str})")
    if c_info.get("blocked_days"):
        blk_str = "/".join(
            [d for d in DAY_PREFIXES if d in c_info["blocked_days"]]
        )
        parts.append(f"🚫 Off ({blk_str})")
    return " | ".join(parts) if parts else "⚡ Auto / Manual"


def _build_pto_date_lookup(pto_df: pd.DataFrame, day_dates: list) -> dict:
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


def _render_color_coded_schedule_matrix(
    sched_df: pd.DataFrame,
    day_headers: list,
    constraints_lookup: dict,
):
    """
    Renders a visual HTML matrix that distinguishes:
      - Standing Rule Shifts (bold indigo border/font with 🔒)
      - Standing Blackout Days (red '🚫 Off', or warning badge if manually overridden)
      - ORE & ORE - Rider (purple/violet highlight for trainee/trainer pairs)
      - Auto-Scheduled / Manual shifts (clean standard font)
    """
    if sched_df is None or sched_df.empty:
        return

    th_cells = "".join(
        [
            "<th style='padding:6px 8px; background:#1f2937; color:#fff; text-align:left; border:1px solid #374151;'>Driver Name</th>",
            "<th style='padding:6px 8px; background:#1f2937; color:#fff; text-align:left; border:1px solid #374151;'>Rule Basis</th>",
        ]
        + [
            f"<th style='padding:6px 6px; background:#1f2937; color:#fff; text-align:center; border:1px solid #374151;'>{html.escape(dh)}</th>"
            for dh in day_headers
        ]
        + [
            "<th style='padding:6px 6px; background:#1f2937; color:#fff; text-align:center; border:1px solid #374151;'>Shifts</th>"
        ]
    )

    empty_c = {"fixed_shifts": {}, "blocked_days": set(), "quota_rules": []}
    body_rows = []
    for idx, row in sched_df.iterrows():
        d_name = str(row.get("Driver Name", "")).strip()
        c_info = constraints_lookup.get(d_name.lower(), empty_c)
        fixed_map = c_info["fixed_shifts"]
        blocked_set = c_info["blocked_days"]
        quota_shifts = {q["shift"] for q in c_info["quota_rules"]}
        basis_txt = _format_rule_basis_from_constraints(c_info)

        bg_row = "#ffffff" if idx % 2 == 0 else "#f9fafb"
        tds = [
            f"<td style='padding:5px 8px; border:1px solid #e5e7eb; font-weight:600; white-space:nowrap;'>{html.escape(d_name)}</td>",
            f"<td style='padding:5px 8px; border:1px solid #e5e7eb; font-size:11.5px; color:#374151; white-space:nowrap;'>{html.escape(basis_txt)}</td>",
        ]

        shift_cnt = 0
        for dh in day_headers:
            d_prefix = dh.split()[0]
            val = str(row.get(dh, "")).strip()
            if val in WORK_CODES:
                shift_cnt += 1

            is_fixed_rule = (
                d_prefix in fixed_map and fixed_map[d_prefix] == val and val != ""
            )
            is_quota_rule = (val in quota_shifts and val != "")
            is_standing_shift = is_fixed_rule or is_quota_rule
            is_blocked_day = (d_prefix in blocked_set)

            cell_bg = bg_row
            cell_color = "#111827"
            font_weight = "400"
            font_style = "normal"
            border_css = "1px solid #e5e7eb"
            display_val = html.escape(val) if val else "&mdash;"

            if val == "🚫 Off" or (is_blocked_day and val in ["", "Off", "🚫 Off"]):
                cell_bg = "#fef2f2"
                cell_color = "#b91c1c"
                font_weight = "700"
                display_val = "🚫 Off"
            elif is_blocked_day and val in WORK_CODES + ["On-Call"]:
                cell_bg = "#fef3c7"
                cell_color = "#92400e"
                font_weight = "800"
                border_css = "2px dashed #d97706"
                display_val = f"✋ {html.escape(val)}"
            elif val == "ORE":
                cell_bg = "#f3e8ff"
                cell_color = "#6b21a8"
                font_weight = "700"
            elif val == "ORE - Rider":
                cell_bg = "#ede9fe"
                cell_color = "#4c1d95"
                font_weight = "700"
            elif val in ["OPS-AM", "OPS-PM"]:
                cell_bg = "#eef2ff"
                cell_color = "#1e3a8a"
            elif val == "Sweeper":
                cell_bg = "#fef3c7"
                cell_color = "#92400e"
            elif val == "Helper":
                cell_bg = "#ecfdf5"
                cell_color = "#065f46"
            elif val == "Rqst Off":
                cell_bg = "#f3f4f6"
                cell_color = "#6b7280"
                font_style = "italic"

            if is_standing_shift and not is_blocked_day:
                font_weight = "800"
                border_css = "2px solid #2563eb"
                display_val = f"🔒 {display_val}"

            tds.append(
                f"<td style='padding:5px 6px; border:{border_css}; background:{cell_bg};"
                f" color:{cell_color}; font-weight:{font_weight}; font-style:{font_style};"
                f" text-align:center; white-space:nowrap;'>{display_val}</td>"
            )

        tds.append(
            f"<td style='padding:5px 6px; border:1px solid #e5e7eb; font-weight:700; text-align:center;'>{shift_cnt}</td>"
        )
        body_rows.append(f"<tr>{''.join(tds)}</tr>")

    legend_html = (
        "<div style='font-size:12px; margin-bottom:6px; color:#374151;'>"
        "<span style='border:2px solid #2563eb; padding:1px 6px; border-radius:4px; font-weight:800; margin-right:8px;'>🔒 Bold Blue Border = Standing Rule</span>"
        "<span style='border:2px dashed #d97706; background:#fef3c7; color:#92400e; padding:1px 6px; border-radius:4px; font-weight:800; margin-right:8px;'>✋ Dashed Amber = Manual Override on Standing Off</span>"
        "<span style='background:#f3e8ff; color:#6b21a8; padding:1px 6px; border-radius:4px; font-weight:700; margin-right:8px;'>ORE / ORE - Rider = Ride-Along Pair</span>"
        "<span style='background:#fef2f2; color:#b91c1c; padding:1px 6px; border-radius:4px; font-weight:700; margin-right:8px;'>🚫 Off = Standing Day Off</span>"
        "<span>Plain Text = Auto-Scheduled / Manual</span>"
        "</div>"
    )

    table_html = (
        f"{legend_html}"
        "<div style='overflow-x:auto; max-height:520px; border:1px solid #d1d5db; border-radius:6px;'>"
        "<table style='width:100%; border-collapse:collapse; font-family:sans-serif; font-size:12.5px;'>"
        f"<thead><tr>{th_cells}</tr></thead>"
        f"<tbody>{''.join(body_rows)}</tbody>"
        "</table></div>"
    )
    st.markdown(table_html, unsafe_allow_html=True)


def _compute_1730_roster_plan(
    week_sched_df: pd.DataFrame,
    target_day_header: str,
    day_headers: list,
    wave_specs: list,
    wave_to_show: dict,
    confirmed_routes: int,
    drivers_df: pd.DataFrame,
    constraints_lookup: dict,
    att_penalties: dict,
    bounce_history: dict = None,
) -> pd.DataFrame:
    """
    Ranks scheduled Driver/ORE/ORE - Rider/Sweeper/Helper/On-Call pool for `target_day_header`.
    Honors manual overrides on standing 'Cannot Work' days whenever the driver is explicitly
    scheduled onto an active work/standby code in the weekly schedule grid.
    """
    sweeper_cap = int(round(confirmed_routes * 0.10))
    bounce_history = bounce_history or {}

    score_map = {}
    if drivers_df is not None and not drivers_df.empty and "Driver Name" in drivers_df.columns:
        for _, r in drivers_df.iterrows():
            nm = str(r.get("Driver Name", "")).strip().lower()
            try:
                sc = float(r.get("Overall Score", 100.0))
            except Exception:
                sc = 100.0
            score_map[nm] = sc

    day_prefix = target_day_header.split()[0]
    route_pool_candidates = []
    ore_rider_candidates = []
    empty_c = {"blocked_days": set(), "fixed_shifts": {}}

    for _, row in week_sched_df.iterrows():
        name = str(row.get("Driver Name", "")).strip()
        if not name:
            continue
        curr_code = str(row.get(target_day_header, "")).strip()
        if curr_code not in ["Driver", "ORE", "ORE - Rider", "Sweeper", "Helper", "On-Call"]:
            continue

        nm_lower = name.lower()
        norm_nm = _normalize_person_name(name)
        constraints = constraints_lookup.get(nm_lower, empty_c)
        is_manual_override_of_blocked = day_prefix in constraints["blocked_days"]

        is_locked = (
            not is_manual_override_of_blocked
            and day_prefix in constraints["fixed_shifts"]
            and constraints["fixed_shifts"][day_prefix]
            in ["Driver", "ORE", "ORE - Rider", "Sweeper", "Helper"]
        )

        other_shifts = sum(
            1
            for dh in day_headers
            if dh != target_day_header
            and str(row.get(dh, "")).strip() in WORK_CODES
        )
        needs_min_shifts = 1 if other_shifts < 2 else 0

        b_info = bounce_history.get(norm_nm, {})
        consec_cuts = int(b_info.get("consecutive_cuts", 0))
        is_bounce_protected = bool(b_info.get("is_protected", False))
        bounce_boost = float(b_info.get("boost_points", 0.0))
        bounce_ineligible = bool(b_info.get("ineligible", False))

        base_score = score_map.get(nm_lower, 100.0)
        att_pen = att_penalties.get(nm_lower, 0)
        effective_score = round(base_score - att_pen + bounce_boost, 1)

        reasons = []
        if is_manual_override_of_blocked:
            reasons.append("Manual Override (Standing Off)")
        if curr_code == "ORE":
            reasons.append("ORE Trainee Route")
        elif curr_code == "ORE - Rider":
            reasons.append("ORE Driver-Trainer Ride-Along")
        if is_locked:
            reasons.append("Locked Standing Rule")
        if needs_min_shifts:
            reasons.append(f"Protects 2-Day Min ({other_shifts} other shifts)")
        if is_bounce_protected:
            reasons.append(f"Protected: {consec_cuts}x Consecutive Non-Route")
        elif bounce_boost > 0 and consec_cuts == 1:
            reasons.append(f"Bounce-Back (+{int(bounce_boost)}pt: 1 prior non-route)")
        elif consec_cuts >= 1 and bounce_ineligible:
            reasons.append("Bounce-Back Held (30d NCNS/Call-Outs)")
        if att_pen > 0:
            reasons.append(f"-{att_pen}pt 30d Attendance")

        rec = {
            "Driver Name": name,
            "Current Status": curr_code,
            "Other Shifts": other_shifts,
            "Base Score": base_score,
            "30d Att Penalty": att_pen,
            "Effective Score": effective_score,
            "_is_locked": 1 if (is_locked or curr_code == "ORE") else 0,
            "_needs_min": needs_min_shifts,
            "_bounce_prot": 1 if is_bounce_protected else 0,
            "Priority Reason": ", ".join(reasons) if reasons else "Performance Rank",
        }
        if curr_code == "ORE - Rider":
            ore_rider_candidates.append(rec)
        else:
            route_pool_candidates.append(rec)

    if not route_pool_candidates and not ore_rider_candidates:
        return pd.DataFrame()

    first_wave_time = wave_specs[0]["wave_time"]
    first_wave_show = wave_specs[0]["show_time"]

    if route_pool_candidates:
        cand_df = pd.DataFrame(route_pool_candidates)
        cand_df = cand_df.sort_values(
            by=[
                "_is_locked",
                "_needs_min",
                "_bounce_prot",
                "Effective Score",
                "Other Shifts",
                "Driver Name",
            ],
            ascending=[False, False, False, False, True, True],
        ).reset_index(drop=True)

        wave_slot_assignments = []
        for ws in wave_specs:
            for _ in range(ws["routes"]):
                wave_slot_assignments.append((ws["wave_time"], ws["show_time"]))

        new_statuses = []
        assigned_waves = []
        assigned_shows = []

        for idx in range(len(cand_df)):
            orig_status = str(cand_df.at[idx, "Current Status"]).strip()
            if idx < confirmed_routes:
                new_statuses.append("ORE" if orig_status == "ORE" else "Driver")
                if idx < len(wave_slot_assignments):
                    w_val, s_val = wave_slot_assignments[idx]
                else:
                    w_val, s_val = first_wave_time, first_wave_show
                assigned_waves.append(w_val)
                assigned_shows.append(s_val)
            elif idx < confirmed_routes + sweeper_cap:
                new_statuses.append("Sweeper")
                assigned_waves.append(first_wave_time)
                assigned_shows.append(first_wave_show)
            else:
                new_statuses.append("Helper")
                assigned_waves.append(first_wave_time)
                assigned_shows.append(first_wave_show)

        cand_df["Proposed Shift"] = new_statuses
        cand_df["Wave Time"] = assigned_waves
        cand_df["Show Time"] = assigned_shows
    else:
        cand_df = pd.DataFrame()

    if ore_rider_candidates:
        rider_df = pd.DataFrame(ore_rider_candidates).sort_values(by=["Driver Name"]).reset_index(drop=True)
        rider_df["Proposed Shift"] = "ORE - Rider"
        rider_df["Wave Time"] = first_wave_time
        rider_df["Show Time"] = first_wave_show
        combined_df = pd.concat([cand_df, rider_df], ignore_index=True)
    else:
        combined_df = cand_df

    combined_df["Rank"] = combined_df.index + 1

    return combined_df[
        [
            "Rank",
            "Driver Name",
            "Current Status",
            "Proposed Shift",
            "Wave Time",
            "Show Time",
            "Other Shifts",
            "Base Score",
            "30d Att Penalty",
            "Effective Score",
            "Priority Reason",
        ]
    ]


def _sync_1730_plan_rows(plan_df: pd.DataFrame, wave_specs: list, wave_to_show: dict) -> pd.DataFrame:
    """
    Ensures Show Time (-30m) always matches each row's Proposed Shift and Wave Time:
      - Sweepers, Helpers & ORE - Rider -> Wave 1 Time & Wave 1 Show Time
      - Drivers & ORE                   -> Selected Wave Time & (Wave Time - 30 min)
      - On-Call / Off                   -> Blank Wave & Show Time
    """
    first_wave_time = wave_specs[0]["wave_time"] if wave_specs else "10:40 AM"
    first_wave_show = wave_specs[0]["show_time"] if wave_specs else "10:10 AM"

    synced = plan_df.copy()
    for idx_p, r_p in synced.iterrows():
        sh_code = str(r_p.get("Proposed Shift", "")).strip()
        w_val = str(r_p.get("Wave Time", "")).strip()
        if sh_code in ["Sweeper", "Helper", "ORE - Rider"]:
            synced.at[idx_p, "Wave Time"] = first_wave_time
            synced.at[idx_p, "Show Time"] = first_wave_show
        elif sh_code in ["Driver", "ORE"]:
            if not w_val or w_val not in wave_to_show:
                w_val = first_wave_time
                synced.at[idx_p, "Wave Time"] = w_val
            synced.at[idx_p, "Show Time"] = wave_to_show[w_val]
        else:
            synced.at[idx_p, "Wave Time"] = ""
            synced.at[idx_p, "Show Time"] = ""
    return synced


def _build_1730_discord_notice(
    plan_df: pd.DataFrame, target_day_label: str, wave_specs: list, wave_to_show: dict
) -> str:
    """
    Formats the 17:30 Confirmed Roster notice within Discord's 2,000-character limit.
    Shows Driver, ORE, ORE - Rider, Sweeper, and Helper in the Confirmed Drivers wave list
    (placing Sweepers, Helpers, and ORE - Riders on Wave 1's showtime).
    """
    first_wave_time = wave_specs[0]["wave_time"] if wave_specs else "10:40 AM"
    first_wave_show = wave_specs[0]["show_time"] if wave_specs else "10:10 AM"

    active_drivers_df = plan_df[
        plan_df["Proposed Shift"].isin(["Driver", "ORE", "ORE - Rider", "Sweeper", "Helper"])
    ].copy()
    if not active_drivers_df.empty:
        is_w1_support = active_drivers_df["Proposed Shift"].isin(["Sweeper", "Helper", "ORE - Rider"])
        active_drivers_df.loc[is_w1_support, "Wave Time"] = first_wave_time
        active_drivers_df.loc[is_w1_support, "Show Time"] = first_wave_show

    oncalls = sorted(
        plan_df[plan_df["Proposed Shift"] == "On-Call"]["Driver Name"].tolist(),
        key=lambda n: n.split()[0].upper() if n else "",
    )
    offs = sorted(
        plan_df[plan_df["Proposed Shift"] == "Off"]["Driver Name"].tolist(),
        key=lambda n: n.split()[0].upper() if n else "",
    )

    def _render_notice(inline_names: bool = False) -> str:
        lines = [
            "@everyone",
            f"📋 **FINALIZED ROSTER — {target_day_label.upper()}**",
            "",
            "🚐 **CONFIRMED DRIVERS:**",
        ]

        if not active_drivers_df.empty:
            active_drivers_df["_first_name"] = (
                active_drivers_df["Driver Name"]
                .astype(str)
                .str.strip()
                .str.split()
                .str[0]
                .str.upper()
            )
            seen_waves = set()

            for ws in wave_specs:
                w_time = ws["wave_time"]
                s_time = ws["show_time"]
                w_lbl = ws["wave_label"]
                sub = active_drivers_df[active_drivers_df["Wave Time"] == w_time].sort_values(
                    by="_first_name"
                )
                if not sub.empty:
                    seen_waves.add(w_time)
                    names = [str(n).strip() for n in sub["Driver Name"].tolist()]
                    lines.append(f"**{w_lbl} ({w_time}) — Show: `{s_time}`**")
                    if inline_names:
                        lines.append(", ".join(names))
                    else:
                        lines.extend([f"• {n}" for n in names])

            leftover = active_drivers_df[
                ~active_drivers_df["Wave Time"].isin(seen_waves)
            ].sort_values(by="_first_name")
            if not leftover.empty:
                for _, r in leftover.iterrows():
                    s_val = str(r.get("Show Time", first_wave_show)).strip()
                    tag = f" (`{s_val}`)" if s_val else ""
                    lines.append(f"• {str(r['Driver Name']).strip()}{tag}")
        else:
            lines.append("• None")

        if oncalls:
            lines.append("")
            lines.append("📲 **ON-CALL STANDBY — Keep Phone Available 08:30–11:00 AM:**")
            if inline_names:
                lines.append(", ".join([str(o).strip() for o in oncalls]))
            else:
                lines.extend([f"• {str(o).strip()}" for o in oncalls])

        if offs:
            lines.append("")
            lines.append("🏠 **RELEASED / OFF:**")
            if inline_names:
                lines.append(", ".join([str(x).strip() for x in offs]))
            else:
                lines.extend([f"• {str(x).strip()}" for x in offs])

        return "\n".join(lines)

    msg = _render_notice(inline_names=False)
    if len(msg) > DISCORD_MAX_CHARS:
        msg = _render_notice(inline_names=True)

    if len(msg) > DISCORD_MAX_CHARS:
        msg = msg[: DISCORD_MAX_CHARS - 25].rstrip() + "\n*(Truncated at 2000 chars)*"

    return msg


def render_scheduler_tab():
    st.subheader("📅 Weekly Shift Scheduler, Standing Rules & PTO")

    sub_nav = st.segmented_control(
        "Scheduling Section",
        options=["📆 Weekly Shift Builder", "🏖️ Long-Range PTO & Standing Schedules"],
        default="📆 Weekly Shift Builder",
        label_visibility="collapsed",
        key="scheduler_sub_nav",
    )
    if not sub_nav:
        sub_nav = "📆 Weekly Shift Builder"

    drivers_df = st.session_state.get("drivers_df")
    if drivers_df is None or drivers_df.empty:
        drivers_df = load_local_drivers()
        st.session_state["drivers_df"] = drivers_df

    pto_df, standing_rules, weekly_targets, att_df = _cached_load_scheduler_metadata()
    constraints_lookup = _build_constraints_lookup(standing_rules)
    att_penalties = _get_30day_attendance_penalties(att_df)

    saved_1730_webhook = str(
        weekly_targets.get(WEBHOOK_STORAGE_KEY, DISCORD_WEBHOOK_URL) or ""
    ).strip()
    if "discord_1730_webhook_saved" not in st.session_state:
        st.session_state["discord_1730_webhook_saved"] = saved_1730_webhook

    # ---------------------------------------------------------
    # 1. WEEKLY SHIFT BUILDER
    # ---------------------------------------------------------
    if sub_nav == "📆 Weekly Shift Builder":
        nav_c1, nav_c2, nav_c3 = st.columns([1, 2, 1])
        if "sched_anchor_date" not in st.session_state:
            st.session_state["sched_anchor_date"] = get_local_date()

        with nav_c1:
            if st.button("⬅️ Previous Week", use_container_width=True):
                st.session_state["sched_anchor_date"] -= datetime.timedelta(days=7)
                st.rerun()
        with nav_c2:
            picked_date = st.date_input(
                "Week Anchor Date",
                value=st.session_state["sched_anchor_date"],
                label_visibility="collapsed",
            )
            if picked_date != st.session_state["sched_anchor_date"]:
                st.session_state["sched_anchor_date"] = picked_date
                st.rerun()
        with nav_c3:
            if st.button("Next Week ➡️", use_container_width=True):
                st.session_state["sched_anchor_date"] += datetime.timedelta(days=7)
                st.rerun()

        yr, wk_num, day_dates, day_headers, range_str = _get_amazon_week_details(
            st.session_state["sched_anchor_date"]
        )
        week_key = f"{yr}_W{wk_num:02d}"

        st.markdown(f"### Amazon Week {wk_num} ({yr}) &bull; `{range_str}`")

        # Expected Daily Route Targets
        with st.expander("🎯 Expected Daily Route Targets (1-Week Forecast)", expanded=False):
            saved_wk_targets = _get_saved_targets_for_week(weekly_targets, yr, wk_num)
            t_cols = st.columns(7)
            new_targets = {}
            for i, dh in enumerate(day_headers):
                with t_cols[i]:
                    default_val = int(
                        saved_wk_targets.get(
                            dh, saved_wk_targets.get(DAY_PREFIXES[i], DEFAULT_EXPECTED_ROUTES)
                        )
                    )
                    new_targets[dh] = st.number_input(
                        dh,
                        min_value=0,
                        max_value=150,
                        value=default_val,
                        step=1,
                        key=f"tgt_{week_key}_{i}",
                    )
            if st.button("💾 Save Route Targets", type="primary"):
                weekly_targets[week_key] = new_targets
                if save_weekly_targets_storage(weekly_targets):
                    _invalidate_scheduler_caches()
                    st.toast("Weekly route targets saved!", icon="🎯")
                    st.rerun()
                else:
                    st.error("Failed to save weekly route targets.")

        saved_wk_targets = _get_saved_targets_for_week(weekly_targets, yr, wk_num)
        expected_routes_dict = {
            dh: int(
                saved_wk_targets.get(
                    dh, saved_wk_targets.get(DAY_PREFIXES[i], DEFAULT_EXPECTED_ROUTES)
                )
            )
            for i, dh in enumerate(day_headers)
        }

        # Load or Initialize Week Schedule (cached for 30s)
        raw_sched = _cached_load_week_schedule(yr, wk_num)
        active_drivers = _get_active_driver_names(drivers_df)

        sched_rows = []
        existing_lookup = {}
        if raw_sched is not None and not raw_sched.empty and "Driver Name" in raw_sched.columns:
            for _, r in raw_sched.iterrows():
                existing_lookup[str(r["Driver Name"]).strip().lower()] = r

        # Strictly use active drivers so Inactive members are removed immediately
        all_names = sorted(
            set(active_drivers),
            key=lambda n: n.split()[0].upper() if n else "",
        )

        pto_lookup = _build_pto_date_lookup(pto_df, day_dates)

        for name in all_names:
            if not name:
                continue
            dn_low = name.lower()
            row_dict = {"Driver Name": name}
            src_row = existing_lookup.get(dn_low)
            pto_day_indices = pto_lookup.get(dn_low, set())

            for i, dh in enumerate(day_headers):
                if i in pto_day_indices:
                    row_dict[dh] = "Rqst Off"
                    continue

                prefix = DAY_PREFIXES[i]
                val = ""
                if src_row is not None:
                    if dh in src_row and pd.notna(src_row[dh]):
                        val = str(src_row[dh]).strip()
                    elif prefix in src_row and pd.notna(src_row[prefix]):
                        val = str(src_row[prefix]).strip()
                if val.lower() in ["nan", "none"]:
                    val = ""
                row_dict[dh] = val
            sched_rows.append(row_dict)

        week_sched_df = pd.DataFrame(sched_rows)
        if not week_sched_df.empty:
            week_sched_df = apply_standing_schedules_to_df(
                week_sched_df,
                day_headers,
                standing_rules,
                overwrite_existing=False,
                expected_routes_dict=expected_routes_dict,
            )

        # ---------------------------------------------------------
        # 17:30 SOFT-FINALIZED ROUTE REDUCTION, WAVE SHOWTIMES & SWEEPER ROSTER TOOL
        # ---------------------------------------------------------
        if not week_sched_df.empty:
            with st.expander(
                "🌆 17:30 Soft-Finalized Route Reduction, Wave Show Times & Sweeper Roster",
                expanded=False,
            ):
                enable_1730 = st.toggle(
                    "Enable 17:30 Roster Calculation (turn off while editing the weekly grid for fastest response)",
                    value=False,
                    key=f"enable_1730_{week_key}",
                )

                if enable_1730:
                    st.caption(
                        "Enter tomorrow's 17:30 finalized route count and number of waves (default 4 waves:"
                        " 10:40 AM, 10:55 AM, 11:00 AM, 11:15 AM). Show Times automatically calculate"
                        " 30 minutes prior to each wave, Sweepers (+10%), ORE - Riders, and remaining Helpers match Wave 1's show time,"
                        " and On-Call remains available for manual selection."
                        " Bounce-back rotation checks who actually drove a solo route on prior days (including call-out backfills)."
                    )
                    tomorrow_dt = get_local_date() + datetime.timedelta(days=1)
                    default_day_idx = 0
                    for idx_d, d_obj in enumerate(day_dates):
                        if d_obj == tomorrow_dt:
                            default_day_idx = idx_d
                            break

                    rc1, rc2 = st.columns([1.2, 2.8])
                    with rc1:
                        target_dh = st.selectbox(
                            "Target Operating Day",
                            options=day_headers,
                            index=default_day_idx,
                            key=f"cut_day_{week_key}",
                        )
                        target_day_idx = day_headers.index(target_dh)
                        target_date_obj = day_dates[target_day_idx]
                        target_date_iso = target_date_obj.strftime("%Y-%m-%d")

                        default_rt_cnt = int(
                            expected_routes_dict.get(target_dh, DEFAULT_EXPECTED_ROUTES)
                        )
                        input_1730_routes = st.number_input(
                            "17:30 Finalized Route Count",
                            min_value=1,
                            max_value=120,
                            value=max(1, default_rt_cnt),
                            step=1,
                            key=f"final_rt_cnt_{week_key}_{target_dh}",
                        )
                        num_waves_sel = st.selectbox(
                            "Number of Waves",
                            options=list(range(1, 9)),
                            index=3,
                            key=f"num_waves_{week_key}_{target_dh}",
                        )

                    wave_state_key = f"wave_cfg_state_{week_key}_{target_dh}"
                    sig_key = f"wave_cfg_sig_{week_key}_{target_dh}"
                    current_sig = (int(input_1730_routes), int(num_waves_sel))

                    if (
                        wave_state_key not in st.session_state
                        or st.session_state.get(sig_key) != current_sig
                    ):
                        st.session_state[wave_state_key] = _build_default_wave_table(
                            int(input_1730_routes), int(num_waves_sel)
                        )
                        st.session_state[sig_key] = current_sig

                    with rc2:
                        st.markdown("**Wave Times & Per-Wave Driver Counts (5-Min Increments / 1–15 Drivers):**")
                        edited_wave_cfg = st.data_editor(
                            st.session_state[wave_state_key],
                            num_rows="fixed",
                            column_config={
                                "Wave": st.column_config.TextColumn("Wave", disabled=True, width="small"),
                                "Wave Time": st.column_config.SelectboxColumn(
                                    "Amazon Wave Time",
                                    options=WAVE_TIME_OPTIONS,
                                    default="10:40 AM",
                                    required=True,
                                    width="medium",
                                ),
                                "Routes": st.column_config.SelectboxColumn(
                                    "Drivers / Routes",
                                    options=WAVE_ROUTE_COUNT_OPTIONS,
                                    default=10,
                                    required=True,
                                    width="small",
                                ),
                            },
                            use_container_width=True,
                            hide_index=True,
                            key=f"wave_editor_{week_key}_{target_dh}_{int(input_1730_routes)}_{int(num_waves_sel)}",
                        )

                    wave_specs, wave_to_show, allocated_wave_routes = _parse_wave_config_df(edited_wave_cfg)
                    wave_list = [ws["wave_time"] for ws in wave_specs]
                    first_wave_time = wave_specs[0]["wave_time"]
                    first_wave_show = wave_specs[0]["show_time"]

                    soft_routes = int(input_1730_routes)
                    sweeper_target = int(round(soft_routes * 0.10))

                    if allocated_wave_routes != soft_routes:
                        st.warning(
                            f"⚠️ Per-wave driver sum (**{allocated_wave_routes}**) differs from 17:30 Finalized Route Count (**{soft_routes}**)."
                            f" Adjust wave dropdowns above so they match (**{soft_routes - allocated_wave_routes:+d}**)."
                        )

                    wave_summary_str = " | ".join(
                        [
                            f"{ws['wave_label']} ({ws['wave_time']}, **{ws['routes']}** rts) → Show **{ws['show_time']}**"
                            for ws in wave_specs
                        ]
                    )
                    st.info(
                        f"**17:30 Finalized Routes:** **{soft_routes}** | **Sweepers (+10%):** **{sweeper_target}**"
                        f" (Show: **{first_wave_show}**, same as Wave 1) | **Remaining Pool:** **Helper (Default)**"
                        f" | **On-Call:** **Manual Only**\n\n"
                        f"**Wave Breakdown:** {wave_summary_str}"
                    )

                    plan_state_key = f"plan_1730_df_{target_date_iso}"
                    plan_sig_key = f"plan_1730_sig_{target_date_iso}"
                    wave_cfg_sig = tuple((w["wave_time"], w["routes"]) for w in wave_specs)
                    pool_sig = tuple(
                        (str(r.get("Driver Name", "")).strip(), str(r.get(target_dh, "")).strip())
                        for _, r in week_sched_df.iterrows()
                        if str(r.get(target_dh, "")).strip()
                        in ["Driver", "ORE", "ORE - Rider", "Sweeper", "Helper", "On-Call"]
                    )
                    current_plan_sig = (soft_routes, wave_cfg_sig, pool_sig)

                    ctrl_c1, ctrl_c2 = st.columns([3, 1])
                    with ctrl_c2:
                        reset_1730_btn = st.button(
                            "🔄 Recompute Order of Merit",
                            use_container_width=True,
                            key=f"reset_1730_{target_date_iso}",
                        )

                    if (
                        reset_1730_btn
                        or plan_state_key not in st.session_state
                        or st.session_state.get(plan_sig_key) != current_plan_sig
                    ):
                        bounce_history = get_driver_bounce_back_history(
                            target_date=target_date_obj,
                            attendance_log_df=att_df,
                            live_roster_df=st.session_state.get("current_roster"),
                        )
                        computed_df = _compute_1730_roster_plan(
                            week_sched_df=week_sched_df,
                            target_day_header=target_dh,
                            day_headers=day_headers,
                            wave_specs=wave_specs,
                            wave_to_show=wave_to_show,
                            confirmed_routes=soft_routes,
                            drivers_df=drivers_df,
                            constraints_lookup=constraints_lookup,
                            att_penalties=att_penalties,
                            bounce_history=bounce_history,
                        )
                        if not computed_df.empty:
                            computed_df = _sync_1730_plan_rows(computed_df, wave_specs, wave_to_show)
                            save_1730_roster_to_storage(computed_df, target_date_iso)
                        st.session_state[plan_state_key] = computed_df
                        st.session_state[plan_sig_key] = current_plan_sig
                        if reset_1730_btn:
                            st.toast(f"Recomputed & saved 17:30 roster for {target_dh}!", icon="🔄")

                    base_plan_df = st.session_state.get(plan_state_key, pd.DataFrame())

                    if not base_plan_df.empty:
                        with ctrl_c1:
                            st.caption(
                                f"💾 Standalone 17:30 document: `{get_1730_roster_path(target_date_iso)}`"
                                " (Weekly schedule grid is never overwritten)."
                            )

                        m1, m2, m3, m4, m5, m6 = st.columns(6)
                        m1.metric("Scheduled Pool", len(base_plan_df))
                        m2.metric(
                            "Drivers / ORE",
                            int(base_plan_df["Proposed Shift"].isin(["Driver", "ORE"]).sum()),
                        )
                        m3.metric("Sweepers (+10%)", int((base_plan_df["Proposed Shift"] == "Sweeper").sum()))
                        m4.metric("Helpers (Default)", int((base_plan_df["Proposed Shift"] == "Helper").sum()))
                        m5.metric("ORE - Riders", int((base_plan_df["Proposed Shift"] == "ORE - Rider").sum()))
                        m6.metric("On-Call (Manual)", int((base_plan_df["Proposed Shift"] == "On-Call").sum()))

                        wave_cfg_hash = hashlib.md5(
                            str([(w["wave_time"], w["routes"]) for w in wave_specs]).encode("utf-8")
                        ).hexdigest()[:8]

                        edited_plan = st.data_editor(
                            base_plan_df,
                            column_config={
                                "Rank": st.column_config.NumberColumn("Rank", disabled=True, width="small"),
                                "Driver Name": st.column_config.TextColumn("Driver Name", disabled=True, width="medium"),
                                "Current Status": st.column_config.TextColumn("Was", disabled=True, width="small"),
                                "Proposed Shift": st.column_config.SelectboxColumn(
                                    "17:30 Assignment",
                                    options=[
                                        "Driver",
                                        "ORE",
                                        "ORE - Rider",
                                        "Sweeper",
                                        "Helper",
                                        "On-Call",
                                        "Off",
                                    ],
                                    width="small",
                                ),
                                "Wave Time": st.column_config.SelectboxColumn(
                                    "Wave Time",
                                    options=[""] + wave_list,
                                    width="small",
                                ),
                                "Show Time": st.column_config.TextColumn(
                                    "Show Time (-30m)",
                                    disabled=True,
                                    width="small",
                                ),
                                "Other Shifts": st.column_config.NumberColumn("Other Days", disabled=True, width="small"),
                                "Base Score": st.column_config.NumberColumn("Score", disabled=True, width="small"),
                                "30d Att Penalty": st.column_config.NumberColumn("Att Pen", disabled=True, width="small"),
                                "Effective Score": st.column_config.NumberColumn("Net Rank", disabled=True, width="small"),
                                "Priority Reason": st.column_config.TextColumn("Priority Basis", disabled=True, width="large"),
                            },
                            use_container_width=True,
                            hide_index=True,
                            key=f"plan_editor_{week_key}_{target_dh}_{soft_routes}_{wave_cfg_hash}",
                        )

                        synced_plan = _sync_1730_plan_rows(edited_plan, wave_specs, wave_to_show)
                        if not synced_plan.equals(base_plan_df):
                            st.session_state[plan_state_key] = synced_plan
                            save_1730_roster_to_storage(synced_plan, target_date_iso)
                            st.rerun()

                        assigned_drivers_only = synced_plan[
                            synced_plan["Proposed Shift"].isin(["Driver", "ORE"])
                        ]
                        wave_imbalances = []
                        for ws in wave_specs:
                            w_time = ws["wave_time"]
                            w_lbl = ws["wave_label"]
                            target_cnt = int(ws["routes"])
                            actual_cnt = int((assigned_drivers_only["Wave Time"] == w_time).sum())
                            diff = actual_cnt - target_cnt
                            if diff != 0:
                                wave_imbalances.append(
                                    f"**{w_lbl} ({w_time})**: **{actual_cnt} / {target_cnt}** drivers ({diff:+d})"
                                )

                        if wave_imbalances:
                            st.warning(
                                "⚠️ **Wave Capacity Alert — Over/Under Configured Route Count:** "
                                + " | ".join(wave_imbalances)
                            )

                        wh_c1, wh_c2 = st.columns([3.5, 1])
                        with wh_c1:
                            wh_1730_input = st.text_input(
                                "17:30 Roster Discord Webhook URL",
                                value=st.session_state.get("discord_1730_webhook_saved", ""),
                                placeholder="https://discord.com/api/webhooks/...",
                                type="password",
                                key="wh_1730_url_input",
                            )
                        with wh_c2:
                            st.markdown("<div style='height: 28px;'></div>", unsafe_allow_html=True)
                            if st.button(
                                "💾 Save Webhook",
                                use_container_width=True,
                                key=f"save_wh_1730_{week_key}",
                            ):
                                clean_wh = str(wh_1730_input).strip()
                                st.session_state["discord_1730_webhook_saved"] = clean_wh
                                weekly_targets[WEBHOOK_STORAGE_KEY] = clean_wh
                                if save_weekly_targets_storage(weekly_targets):
                                    _invalidate_scheduler_caches()
                                    st.toast("17:30 Discord webhook saved!", icon="💾")
                                else:
                                    st.error("Failed to save webhook URL.")

                        b_save_doc, b_discord = st.columns(2)
                        with b_save_doc:
                            if st.button(
                                f"💾 Save Standalone 17:30 Roster ({target_date_iso})",
                                type="primary",
                                use_container_width=True,
                                key=f"save_1730_doc_{week_key}",
                            ):
                                if save_1730_roster_to_storage(synced_plan, target_date_iso):
                                    log_dispatch_action(
                                        f"Saved standalone 17:30 roster for {target_dh} ({target_date_iso}):"
                                        f" {soft_routes} routes across {len(wave_specs)} waves, {sweeper_target} sweepers.",
                                        username=st.session_state.get("user_name"),
                                    )
                                    st.toast(
                                        f"Saved standalone 17:30 roster to {get_1730_roster_path(target_date_iso)}!",
                                        icon="💾",
                                    )
                                else:
                                    st.error("Failed to save standalone 17:30 roster.")

                        discord_1730_msg = _build_1730_discord_notice(
                            synced_plan, target_dh, wave_specs, wave_to_show
                        )
                        msg_hash = hashlib.md5(discord_1730_msg.encode("utf-8")).hexdigest()[:10]

                        with b_discord:
                            if st.button(
                                "🚀 Post 17:30 Roster & Show Times to Discord",
                                use_container_width=True,
                                key=f"post_1730_discord_{week_key}",
                            ):
                                active_wh = str(
                                    wh_1730_input
                                    or st.session_state.get("discord_1730_webhook_saved", "")
                                ).strip()
                                if not active_wh:
                                    st.error("Paste a Discord Webhook URL above before posting.")
                                else:
                                    if active_wh != st.session_state.get("discord_1730_webhook_saved", ""):
                                        st.session_state["discord_1730_webhook_saved"] = active_wh
                                        weekly_targets[WEBHOOK_STORAGE_KEY] = active_wh
                                        save_weekly_targets_storage(weekly_targets)
                                        _invalidate_scheduler_caches()

                                    save_1730_roster_to_storage(synced_plan, target_date_iso)
                                    final_msg_to_post = st.session_state.get(
                                        f"txt_1730_{week_key}_{msg_hash}", discord_1730_msg
                                    )
                                    if len(final_msg_to_post) > DISCORD_MAX_CHARS:
                                        st.error(
                                            f"Message is {len(final_msg_to_post)} characters (Discord limit is {DISCORD_MAX_CHARS})."
                                        )
                                    else:
                                        ok, msg = send_discord_webhook(active_wh, final_msg_to_post)
                                        if ok:
                                            st.toast("Posted 17:30 roster & show times to Discord!", icon="📣")
                                        else:
                                            st.error(msg)

                        with st.expander("📋 Preview / Copy 17:30 Discord Roster Text", expanded=False):
                            st.caption(f"Character Count: **{len(discord_1730_msg)} / {DISCORD_MAX_CHARS}**")
                            st.text_area(
                                "17:30 Roster Message",
                                value=discord_1730_msg,
                                height=260,
                                key=f"txt_1730_{week_key}_{msg_hash}",
                            )
                    else:
                        st.warning(
                            f"No drivers are currently scheduled as Driver, ORE, ORE - Rider, Sweeper, Helper, or On-Call on {target_dh}."
                        )

        # KPI Summary Bar
        total_shifts = (
            sum(week_sched_df[dh].isin(WORK_CODES).sum() for dh in day_headers)
            if not week_sched_df.empty
            else 0
        )
        total_drivers_wk = (
            sum(week_sched_df[dh].isin(ROUTE_DRIVER_CODES).sum() for dh in day_headers)
            if not week_sched_df.empty
            else 0
        )
        total_ore_wk = (
            sum((week_sched_df[dh] == "ORE").sum() for dh in day_headers)
            if not week_sched_df.empty
            else 0
        )
        total_rider_wk = (
            sum((week_sched_df[dh] == "ORE - Rider").sum() for dh in day_headers)
            if not week_sched_df.empty
            else 0
        )
        total_req_wk = sum(expected_routes_dict.values())
        ot_drivers = 0
        if not week_sched_df.empty:
            ot_drivers = int(
                (week_sched_df[day_headers].isin(WORK_CODES).sum(axis=1) > 4).sum()
            )

        sk1, sk2, sk3, sk4, sk5 = st.columns(5)
        sk1.metric("Rostered Team Size", len(week_sched_df))
        sk2.metric("Weekly Drivers vs. Req", f"{int(total_drivers_wk)} / {int(total_req_wk)}")
        sk3.metric("Total Work Shifts", int(total_shifts))
        sk4.metric("ORE / Trainer Shifts", f"{int(total_ore_wk)} / {int(total_rider_wk)}")
        sk5.metric("Overtime Risk (>4 Shifts)", ot_drivers)

        # Daily Breakdown: Scheduled Drivers (incl. ORE) vs. Required + Role Breakdown
        if not week_sched_df.empty:
            st.markdown("#### 📊 Daily Coverage & Shift Breakdown")
            cov_cols = st.columns(7)
            breakdown_rows = []
            for i, dh in enumerate(day_headers):
                day_series = week_sched_df[dh].fillna("").astype(str).str.strip()
                req_cnt = int(expected_routes_dict.get(dh, DEFAULT_EXPECTED_ROUTES))
                std_drv_cnt = int((day_series == "Driver").sum())
                ore_cnt = int((day_series == "ORE").sum())
                rider_cnt = int((day_series == "ORE - Rider").sum())
                drv_cnt = std_drv_cnt + ore_cnt
                swp_cnt = int((day_series == "Sweeper").sum())
                hlp_cnt = int((day_series == "Helper").sum())
                ops_am_cnt = int((day_series == "OPS-AM").sum())
                ops_pm_cnt = int((day_series == "OPS-PM").sum())
                oncall_cnt = int((day_series == "On-Call").sum())
                off_cnt = int(day_series.isin(["Off", "🚫 Off", "Rqst Off"]).sum())
                delta_cnt = drv_cnt - req_cnt

                with cov_cols[i]:
                    if req_cnt == 0:
                        st.metric(
                            label=f"{dh} Drivers",
                            value="0 / 0" if drv_cnt == 0 else f"{drv_cnt} / 0",
                            delta="Closed" if drv_cnt == 0 else f"+{drv_cnt} on 0-route day",
                            delta_color="off" if drv_cnt == 0 else "inverse",
                        )
                    else:
                        st.metric(
                            label=f"{dh} Drivers",
                            value=f"{drv_cnt} / {req_cnt}",
                            delta=f"{delta_cnt:+d}" if delta_cnt != 0 else "On Target",
                            delta_color="normal" if delta_cnt >= 0 else "inverse",
                        )
                    ore_tag = f" | ORE: **{ore_cnt}**/**{rider_cnt}**" if (ore_cnt or rider_cnt) else ""
                    st.caption(
                        f"Swp: **{swp_cnt}** | Hlp: **{hlp_cnt}**{ore_tag}"
                    )

                breakdown_rows.append(
                    {
                        "Day": dh,
                        "Drivers (Sched / Req)": f"{drv_cnt} / {req_cnt}",
                        "Driver Delta": "Closed" if (req_cnt == 0 and drv_cnt == 0) else (f"{delta_cnt:+d}" if delta_cnt != 0 else "0"),
                        "ORE (Trainee)": ore_cnt,
                        "ORE - Rider (Trainer)": rider_cnt,
                        "Sweepers": swp_cnt,
                        "On-Call": oncall_cnt,
                        "Helpers": hlp_cnt,
                        "OPS-AM": ops_am_cnt,
                        "OPS-PM": ops_pm_cnt,
                        "Off / PTO": off_cnt,
                    }
                )

            with st.expander("📋 Detailed Daily Role Count Table", expanded=False):
                st.dataframe(
                    pd.DataFrame(breakdown_rows),
                    use_container_width=True,
                    hide_index=True,
                )

        # Action Bar
        act1, act2, act3, act4 = st.columns([1.1, 1.1, 1, 1])
        with act1:
            if st.button("⚡ Auto-Fill Schedule", use_container_width=True):
                prev_date = st.session_state["sched_anchor_date"] - datetime.timedelta(days=7)
                p_yr, p_wk, _, _, _ = _get_amazon_week_details(prev_date)
                prev_df = _cached_load_week_schedule(p_yr, p_wk)

                auto_df = auto_generate_pattern_weekly_schedule(
                    schedule_df=week_sched_df,
                    day_headers=day_headers,
                    expected_routes_dict=expected_routes_dict,
                    drivers_df=drivers_df,
                    prev_week_schedule_df=prev_df,
                    standing_rules_dict=standing_rules,
                    attendance_log_df=att_df,
                )
                if save_weekly_schedule_to_storage(auto_df, year=yr, week_num=wk_num):
                    _invalidate_scheduler_caches()
                    st.toast("Auto-generated weekly schedule (+20% Driver buffer, prior-week continuity)!", icon="⚡")
                    st.rerun()
                else:
                    st.error("Failed to save auto-generated weekly schedule.")
        with act2:
            if st.button("🧹 Clear Non-PTO Shifts", use_container_width=True):
                cleared = week_sched_df.copy()
                for dh in day_headers:
                    cleared[dh] = cleared[dh].apply(lambda v: v if v == "Rqst Off" else "")
                if save_weekly_schedule_to_storage(cleared, year=yr, week_num=wk_num):
                    _invalidate_scheduler_caches()
                    st.toast("Cleared non-PTO shifts.", icon="🧹")
                    st.rerun()
                else:
                    st.error("Failed to clear non-PTO shifts.")
        with act3:
            save_sched_btn = st.button(
                "💾 Save Weekly Schedule", type="primary", use_container_width=True
            )
        pdf_btn_placeholder = act4.empty()

        if not week_sched_df.empty:
            week_sched_df["Rule Basis"] = week_sched_df["Driver Name"].apply(
                lambda n: _format_rule_basis_from_constraints(constraints_lookup.get(str(n).strip().lower()))
            )
            week_sched_df["Total Shifts"] = week_sched_df[day_headers].isin(WORK_CODES).sum(axis=1)
            week_sched_df["OT Alert"] = week_sched_df["Total Shifts"].apply(
                lambda cnt: "⚠️ OT (>40h)" if cnt > 4 else ""
            )

            display_cols = ["Driver Name", "Rule Basis"] + day_headers + ["Total Shifts", "OT Alert"]
            editor_df = week_sched_df[display_cols].copy()

            col_cfg = {
                "Driver Name": st.column_config.TextColumn("Driver Name", disabled=True, width="medium"),
                "Rule Basis": st.column_config.TextColumn("Rule Basis", disabled=True, width="medium"),
                "Total Shifts": st.column_config.NumberColumn("Shifts", disabled=True, width="small"),
                "OT Alert": st.column_config.TextColumn("Status", disabled=True, width="small"),
            }
            for dh in day_headers:
                col_cfg[dh] = st.column_config.SelectboxColumn(dh, options=SHIFT_OPTIONS, width="small")

            edited_sched = st.data_editor(
                editor_df,
                column_config=col_cfg,
                use_container_width=True,
                hide_index=True,
                key=f"sched_editor_{week_key}",
            )

            # Informational notice for any manual override scheduled on a driver's Standing 'Cannot Work' day
            blackout_overrides = []
            for _, r_chk in edited_sched.iterrows():
                d_nm = str(r_chk.get("Driver Name", "")).strip()
                c_info = constraints_lookup.get(d_nm.lower())
                if not c_info or not c_info["blocked_days"]:
                    continue
                blk_days = c_info["blocked_days"]
                for dh in day_headers:
                    d_pref = dh.split()[0]
                    val_chk = str(r_chk.get(dh, "")).strip()
                    if d_pref in blk_days and val_chk in WORK_CODES + ["On-Call"]:
                        blackout_overrides.append(f"**{d_nm}** on **{dh}** ({val_chk})")

            if blackout_overrides:
                st.info(
                    "✋ **Manual Override on Standing Day Off Active:** "
                    + ", ".join(blackout_overrides)
                    + " — included in daily coverage and the 17:30 Roster."
                )

            with st.expander("🎨 Color-Coded Schedule Matrix (Standing Rules vs. Auto-Assigned & ORE)", expanded=False):
                _render_color_coded_schedule_matrix(edited_sched, day_headers, constraints_lookup)

            # On-demand cached PDF generation (avoids running ReportLab on every grid cell edit)
            pdf_filename = (
                f"Week {wk_num:02d} Schedule "
                f"{day_dates[0].strftime('%d')}-{day_dates[6].strftime('%d %b').upper()}.pdf"
            )
            pdf_ready_key = f"pdf_ready_{week_key}"
            with pdf_btn_placeholder:
                if st.session_state.get(pdf_ready_key):
                    try:
                        sched_json = edited_sched[["Driver Name"] + day_headers].to_json(orient="split")
                        pdf_bytes = _cached_generate_schedule_pdf(
                            sched_json=sched_json,
                            day_dates_tuple=tuple(day_dates),
                            day_headers_tuple=tuple(day_headers),
                            week_num=wk_num,
                            revision_label=f"Week {wk_num:02d} ({yr})",
                        )
                        st.download_button(
                            label="📥 Download PDF",
                            data=pdf_bytes,
                            file_name=pdf_filename,
                            mime="application/pdf",
                            use_container_width=True,
                        )
                    except ImportError as e:
                        st.button(
                            "📄 Export to PDF",
                            disabled=True,
                            help=str(e),
                            use_container_width=True,
                        )
                else:
                    if st.button("📄 Prepare PDF", use_container_width=True, key=f"prep_pdf_{week_key}"):
                        st.session_state[pdf_ready_key] = True
                        st.rerun()

            if save_sched_btn:
                save_cols = ["Driver Name"] + day_headers
                if save_weekly_schedule_to_storage(edited_sched[save_cols], year=yr, week_num=wk_num):
                    _invalidate_scheduler_caches()
                    log_dispatch_action(
                        f"Saved weekly schedule for {week_key}.",
                        username=st.session_state.get("user_name"),
                    )
                    st.toast(f"Schedule for Week {wk_num} saved!", icon="💾")
                    st.rerun()
                else:
                    st.error("Failed to save weekly schedule.")

            with st.expander("📣 Discord Schedule Announcement Generator", expanded=False):
                if st.toggle("Generate Discord Schedule Text", value=False, key=f"gen_disc_{week_key}"):
                    discord_txt = generate_discord_schedule(edited_sched, week_str=range_str)
                    edited_discord = st.text_area("Discord Message Preview", value=discord_txt, height=260)
                    wh_url = st.text_input(
                        "Discord Webhook URL",
                        value=st.session_state.get("discord_1730_webhook_saved", DISCORD_WEBHOOK_URL),
                        type="password",
                    )
                    if st.button("🚀 Publish Schedule to Discord", type="primary"):
                        ok, msg = send_discord_webhook(wh_url, edited_discord)
                        if ok:
                            st.toast(msg, icon="📅")
                        else:
                            st.error(msg)

    # ---------------------------------------------------------
    # 2. LONG-RANGE PTO & STANDING SCHEDULES
    # ---------------------------------------------------------
    elif sub_nav == "🏖️ Long-Range PTO & Standing Schedules":
        c_left, c_right = st.columns(2)
        active_driver_dropdown = sorted(_get_active_driver_names(drivers_df))

        with c_left:
            st.markdown("### 🏖️ Long-Range Time-Off / PTO Tracker")
            with st.form("add_pto_form", clear_on_submit=True):
                pto_driver = (
                    st.selectbox("Driver Name", options=active_driver_dropdown)
                    if active_driver_dropdown
                    else st.text_input("Driver Name")
                )
                d1, d2 = st.columns(2)
                with d1:
                    s_date = st.date_input("Start Date", value=get_local_date())
                with d2:
                    e_date = st.date_input("End Date", value=get_local_date())
                pto_cat = st.selectbox(
                    "Category",
                    options=["PTO / Vacation", "Unpaid Time Off", "Medical Leave", "Military"],
                )
                pto_notes = st.text_input("Notes")

                if st.form_submit_button("➕ Add Time-Off Request", type="primary", use_container_width=True):
                    if e_date < s_date:
                        st.error("End Date cannot be earlier than Start Date.")
                    else:
                        new_pto = pd.DataFrame(
                            [
                                {
                                    "Driver Name": str(pto_driver).strip(),
                                    "Start Date": str(s_date),
                                    "End Date": str(e_date),
                                    "Category": pto_cat,
                                    "Reason / Notes": pto_notes,
                                }
                            ]
                        )
                        updated_pto = pd.concat([pto_df, new_pto], ignore_index=True)
                        if save_long_range_pto_storage(updated_pto):
                            _invalidate_scheduler_caches()
                            st.toast("Time-off request saved!", icon="🏖️")
                            st.rerun()
                        else:
                            st.error("Failed to save time-off request.")

            edited_pto = st.data_editor(
                pto_df,
                num_rows="dynamic",
                use_container_width=True,
                hide_index=True,
                key="pto_table_editor",
            )
            if st.button("💾 Save PTO Table Edits", use_container_width=True):
                if save_long_range_pto_storage(edited_pto):
                    _invalidate_scheduler_caches()
                    st.toast("PTO log updated!", icon="💾")
                    st.rerun()
                else:
                    st.error("Failed to update PTO log.")

        with c_right:
            st.markdown("### 🔒 Standing / Fixed Weekly Schedule Rules")
            st.caption(
                "Add multiple recurring rules per team member: fixed days (e.g., Mon/Tue OPS-AM),"
                " weekly shift quotas (e.g., 2 days OPS-AM + 2 days Driver), or 'Cannot Work' blackout days (marked 🚫 Off)."
            )

            rule_driver = (
                st.selectbox("Select Team Member", options=active_driver_dropdown, key="rule_driver_sel")
                if active_driver_dropdown
                else st.text_input("Team Member Name", key="rule_driver_txt")
            )

            rule_shift = st.selectbox(
                "Rule Shift / Constraint Type",
                options=[
                    "Driver",
                    "ORE",
                    "ORE - Rider",
                    "OPS-AM",
                    "OPS-PM",
                    "Sweeper",
                    "Helper",
                    "On-Call",
                    "Cannot Work",
                ],
                key="rule_shift_sel",
            )

            if rule_shift == "Cannot Work":
                rule_mode = "Fixed Days"
                rule_days = st.multiselect(
                    "Days Team Member CANNOT Work (Blackout Days — Marked 🚫 Off)",
                    options=DAY_PREFIXES,
                    key="rule_blocked_days_sel",
                )
                rule_dpw = len(rule_days)
                lock_only = False
            else:
                rule_mode = st.radio(
                    "Schedule Pattern Type",
                    options=[
                        "Weekly Quota (e.g., 2 days/wk)",
                        "Fixed Days (e.g., Mon, Tue)",
                    ],
                    horizontal=True,
                    key="rule_mode_radio",
                )
                if rule_mode.startswith("Fixed Days"):
                    rule_mode = "Fixed Days"
                    rule_days = st.multiselect(
                        "Fixed Working Days",
                        options=DAY_PREFIXES,
                        key="rule_fixed_days_sel",
                    )
                    rule_dpw = len(rule_days)
                    lock_only = st.checkbox(
                        "Lock strictly to fixed days (do not auto-schedule extra days)",
                        value=False,
                        key="rule_lock_only_chk",
                    )
                else:
                    rule_mode = "Weekly Quota"
                    rule_days = []
                    rule_dpw = st.number_input(
                        "Days Per Week for This Role",
                        min_value=1,
                        max_value=6,
                        value=2,
                        step=1,
                        key="rule_dpw_num",
                    )
                    lock_only = False

            if st.button("➕ Add Standing Rule", type="primary", use_container_width=True):
                clean_member = str(rule_driver).strip()
                dn_key = clean_member.lower()
                if not clean_member:
                    st.error("Select or enter a team member.")
                elif rule_mode == "Fixed Days" and not rule_days:
                    st.error("Select at least one day of the week.")
                else:
                    existing_entry = standing_rules.get(
                        dn_key, {"display_name": clean_member, "rules": []}
                    )
                    existing_rules = list(existing_entry.get("rules", []))

                    if rule_mode == "Fixed Days":
                        for r_item in existing_rules:
                            if r_item.get("mode") == "Fixed Days":
                                r_item["days"] = [
                                    d for d in r_item.get("days", []) if d not in rule_days
                                ]
                        existing_rules = [
                            r_item
                            for r_item in existing_rules
                            if not (r_item.get("mode") == "Fixed Days" and not r_item.get("days"))
                        ]
                    elif rule_mode == "Weekly Quota":
                        existing_rules = [
                            r_item
                            for r_item in existing_rules
                            if not (
                                r_item.get("mode") == "Weekly Quota"
                                and r_item.get("shift") == rule_shift
                            )
                        ]

                    existing_rules.append(
                        {
                            "rule_id": uuid.uuid4().hex[:8],
                            "mode": rule_mode,
                            "days": rule_days if rule_mode == "Fixed Days" else [],
                            "days_per_week": int(rule_dpw),
                            "shift": rule_shift,
                            "lock_only_fixed_days": bool(lock_only),
                        }
                    )

                    standing_rules[dn_key] = {
                        "display_name": clean_member,
                        "rules": existing_rules,
                    }
                    if save_standing_schedules_storage(standing_rules):
                        _invalidate_scheduler_caches()
                        log_dispatch_action(
                            f"Added standing rule for {clean_member}: {rule_shift} ({rule_mode}).",
                            username=st.session_state.get("user_name"),
                        )
                        st.toast(f"Added standing rule for {clean_member}!", icon="🔒")
                        st.rerun()
                    else:
                        st.error("Failed to save standing schedule rule.")

            if standing_rules:
                rules_list = []
                for dn_key, entry in sorted(
                    standing_rules.items(),
                    key=lambda kv: kv[1].get("display_name", kv[0]).lower(),
                ):
                    disp_name = entry.get("display_name", dn_key.title())
                    for idx_r, r_item in enumerate(entry.get("rules", [])):
                        r_id = r_item.get("rule_id", f"r_{idx_r}")
                        r_shift = r_item.get("shift", "")
                        r_mode = r_item.get("mode", "Fixed Days")
                        if r_shift == "Cannot Work":
                            pattern_desc = f"🚫 Cannot Work (🚫 Off): {', '.join(r_item.get('days', []))}"
                        elif r_mode == "Fixed Days":
                            lock_tag = " (Locked Only)" if r_item.get("lock_only_fixed_days") else ""
                            pattern_desc = f"Fixed: {', '.join(r_item.get('days', []))}{lock_tag}"
                        else:
                            pattern_desc = f"Quota: {r_item.get('days_per_week', 1)} day(s)/wk"

                        rules_list.append(
                            {
                                "Team Member": disp_name,
                                "Role / Constraint": r_shift,
                                "Rule Pattern": pattern_desc,
                                "_dn_key": dn_key,
                                "_rule_id": r_id,
                                "_del_label": f"{disp_name} — {r_shift} ({pattern_desc})",
                            }
                        )

                if rules_list:
                    rules_df = pd.DataFrame(rules_list)
                    st.dataframe(
                        rules_df[["Team Member", "Role / Constraint", "Rule Pattern"]],
                        use_container_width=True,
                        hide_index=True,
                    )

                    del_options = ["Select rule to delete..."] + [
                        r["_del_label"] for r in rules_list
                    ]
                    del_choice = st.selectbox(
                        "Remove Individual Standing Rule",
                        options=del_options,
                        key="del_standing_rule_sel",
                    )
                    if del_choice != "Select rule to delete..." and st.button(
                        "🗑️ Delete Selected Rule", use_container_width=True
                    ):
                        target_meta = next(
                            (r for r in rules_list if r["_del_label"] == del_choice), None
                        )
                        if target_meta:
                            t_dn = target_meta["_dn_key"]
                            t_rid = target_meta["_rule_id"]
                            if t_dn in standing_rules:
                                remaining_rules = [
                                    r_item
                                    for idx_r, r_item in enumerate(
                                        standing_rules[t_dn].get("rules", [])
                                    )
                                    if r_item.get("rule_id", f"r_{idx_r}") != t_rid
                                ]
                                if remaining_rules:
                                    standing_rules[t_dn]["rules"] = remaining_rules
                                else:
                                    standing_rules.pop(t_dn, None)
                                if save_standing_schedules_storage(standing_rules):
                                    _invalidate_scheduler_caches()
                                    st.toast("Standing rule removed.", icon="🗑️")
                                    st.rerun()
                                else:
                                    st.error("Failed to remove standing rule.")
