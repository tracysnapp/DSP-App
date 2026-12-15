import datetime
import hashlib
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

SHIFT_OPTIONS = ["", "Driver", "Sweeper", "Helper", "OPS-AM", "OPS-PM", "On-Call", "Off", "Rqst Off"]
DAY_PREFIXES = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
DEFAULT_EXPECTED_ROUTES = 40
WORK_CODES = ["Driver", "Sweeper", "Helper", "OPS-AM", "OPS-PM"]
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


def _get_amazon_week_details(ref_date: datetime.date = None):
    """
    Calculates Amazon Sunday-Saturday week year, week number, date list, headers, and range label.
    Amazon counts the partial/opening week containing Jan 1 as Week 1, so the first full
    Sunday-start week of the year is Week 2 (e.g., Dec 06–12, 2026 = Week 50; Dec 27, 2026–Jan 02, 2027 = Week 53;
    Jan 03–09, 2027 = Week 1 of 2027).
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
        # Partial week straddling Dec 31 / Jan 1 belongs to prior year's final week
        prev_year = amazon_year - 1
        prev_year_start = datetime.date(prev_year, 1, 1)
        prev_first_sun = prev_year_start + datetime.timedelta(
            days=(6 - prev_year_start.weekday()) % 7
        )
        amazon_year = prev_year
        prev_base = 1 if prev_year_start.weekday() == 6 else 2
        week_num = ((week_start - prev_first_sun).days // 7) + prev_base
    else:
        # If Jan 1 is Sunday, first_sunday is Week 1; otherwise Jan 1's partial week is Week 1 and first_sunday is Week 2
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
    """
    Creates a wave breakdown for `num_waves` (default 4) summing to `total_routes`
    with default wave times: Wave 1 = 10:40 AM, Wave 2 = 10:55 AM, Wave 3 = 11:00 AM, Wave 4 = 11:15 AM.
    """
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
    """
    Parses the editable Wave Configuration table and returns:
      - wave_specs: list of dicts [{'wave_label': 'Wave 1', 'wave_time': '10:40 AM', 'show_time': '10:10 AM', 'routes': 10}, ...]
      - wave_to_show: dict mapping wave_time -> show_time (30 minutes prior)
      - total_allocated_routes: int sum of wave routes
    """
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
        elif "CALL-OUT" in inf or "CALL OUT" in inf:
            pts = 6
        elif "LATE" in inf:
            pts = 2
        penalties[d_name] = penalties.get(d_name, 0) + pts

    return penalties


def _compute_1730_roster_plan(
    week_sched_df: pd.DataFrame,
    target_day_header: str,
    day_headers: list,
    wave_specs: list,
    wave_to_show: dict,
    confirmed_routes: int,
    drivers_df: pd.DataFrame,
    standing_rules: dict,
    att_penalties: dict,
    bounce_history: dict = None,
) -> pd.DataFrame:
    """
    Ranks scheduled Driver/Sweeper/Helper/On-Call pool for `target_day_header` using:
      - Standing rule locks, 2-day weekly minimum protection, and Option 1 Consecutive Cut Bounce-Back
        (verified against actual solo routes driven, including morning call-out backfills).
      - Ranks 1..confirmed_routes            -> Driver (allocated to each wave's exact route count; Show = Wave - 30m)
      - Next round(routes * 0.10)            -> Sweeper (assigned Wave 1 Show Time = Wave 1 - 30m)
      - All remaining scheduled drivers      -> Helper (assigned Wave 1 Show Time; On-Call remains manual-only)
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

    for _, row in week_sched_df.iterrows():
        name = str(row.get("Driver Name", "")).strip()
        if not name:
            continue
        curr_code = str(row.get(target_day_header, "")).strip()
        if curr_code not in ["Driver", "Sweeper", "Helper", "On-Call"]:
            continue

        nm_lower = name.lower()
        norm_nm = _normalize_person_name(name)
        constraints = get_driver_rule_constraints(standing_rules, nm_lower)
        if day_prefix in constraints["blocked_days"]:
            continue

        is_locked = (
            day_prefix in constraints["fixed_shifts"]
            and constraints["fixed_shifts"][day_prefix] in ["Driver", "Sweeper", "Helper"]
        )

        other_shifts = sum(
            1
            for dh in day_headers
            if dh != target_day_header
            and str(row.get(dh, "")).strip() in WORK_CODES
        )
        needs_min_shifts = 1 if other_shifts < 2 else 0

        # Option 1 Bounce-Back evaluation (based on actual solo routes driven prior days)
        b_info = bounce_history.get(norm_nm, {})
        consec_cuts = int(b_info.get("consecutive_cuts", 0))
        is_bounce_protected = bool(b_info.get("is_protected", False))
        bounce_boost = float(b_info.get("boost_points", 0.0))
        bounce_ineligible = bool(b_info.get("ineligible", False))

        base_score = score_map.get(nm_lower, 100.0)
        att_pen = att_penalties.get(nm_lower, 0)
        effective_score = round(base_score - att_pen + bounce_boost, 1)

        reasons = []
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

        route_pool_candidates.append(
            {
                "Driver Name": name,
                "Current Status": curr_code,
                "Other Shifts": other_shifts,
                "Base Score": base_score,
                "30d Att Penalty": att_pen,
                "Effective Score": effective_score,
                "_is_locked": 1 if is_locked else 0,
                "_needs_min": needs_min_shifts,
                "_bounce_prot": 1 if is_bounce_protected else 0,
                "Priority Reason": ", ".join(reasons) if reasons else "Performance Rank",
            }
        )

    if not route_pool_candidates:
        return pd.DataFrame()

    first_wave_time = wave_specs[0]["wave_time"]
    first_wave_show = wave_specs[0]["show_time"]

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
        if idx < confirmed_routes:
            new_statuses.append("Driver")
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
            # Default all remaining scheduled drivers to Helper (On-Call remains available for manual selection)
            new_statuses.append("Helper")
            assigned_waves.append(first_wave_time)
            assigned_shows.append(first_wave_show)

    cand_df["Proposed Shift"] = new_statuses
    cand_df["Wave Time"] = assigned_waves
    cand_df["Show Time"] = assigned_shows
    cand_df["Rank"] = cand_df.index + 1

    return cand_df[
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
      - Sweepers & Helpers -> Wave 1 Time & Wave 1 Show Time
      - Drivers            -> Selected Wave Time & (Wave Time - 30 min)
      - On-Call / Off      -> Blank Wave & Show Time
    """
    first_wave_time = wave_specs[0]["wave_time"] if wave_specs else "10:40 AM"
    first_wave_show = wave_specs[0]["show_time"] if wave_specs else "10:10 AM"

    synced = plan_df.copy()
    for idx_p, r_p in synced.iterrows():
        sh_code = str(r_p.get("Proposed Shift", "")).strip()
        w_val = str(r_p.get("Wave Time", "")).strip()
        if sh_code in ["Sweeper", "Helper"]:
            synced.at[idx_p, "Wave Time"] = first_wave_time
            synced.at[idx_p, "Show Time"] = first_wave_show
        elif sh_code == "Driver":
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
    Tags @everyone, omits headcounts, and shows all Sweepers and Helpers as regular
    Drivers on Wave 1's showtime so only dispatch sees their internal designation.
    Includes ON-CALL STANDBY only when a dispatcher manually sets someone to On-Call.
    """
    first_wave_time = wave_specs[0]["wave_time"] if wave_specs else "10:40 AM"
    first_wave_show = wave_specs[0]["show_time"] if wave_specs else "10:10 AM"

    # Merge Driver, Sweeper, and Helper into the public driver list; place Sweepers/Helpers in Wave 1
    active_drivers_df = plan_df[
        plan_df["Proposed Shift"].isin(["Driver", "Sweeper", "Helper"])
    ].copy()
    if not active_drivers_df.empty:
        is_swp_or_hlp = active_drivers_df["Proposed Shift"].isin(["Sweeper", "Helper"])
        active_drivers_df.loc[is_swp_or_hlp, "Wave Time"] = first_wave_time
        active_drivers_df.loc[is_swp_or_hlp, "Show Time"] = first_wave_show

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

    # Try clean bulleted layout first; fall back to compact inline layout if > 2000 chars
    msg = _render_notice(inline_names=False)
    if len(msg) > DISCORD_MAX_CHARS:
        msg = _render_notice(inline_names=True)

    # Final hard safety guard so Discord never rejects a message for exceeding 2000 chars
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

    pto_df = load_long_range_pto_storage()
    standing_rules = normalize_standing_rules(load_standing_schedules_storage())
    weekly_targets = load_weekly_targets_storage()
    att_df = load_local_attendance_log()
    att_penalties = _get_30day_attendance_penalties(att_df)

    # Load persisted 17:30 Discord Webhook URL (falls back to engine DISCORD_WEBHOOK_URL)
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

        # Load or Initialize Week Schedule
        raw_sched = load_local_schedule(year=yr, week_num=wk_num)
        active_drivers = (
            drivers_df[drivers_df["Status"].astype(str).str.upper() != "INACTIVE"][
                "Driver Name"
            ]
            .dropna()
            .astype(str)
            .str.strip()
            .unique()
            .tolist()
            if drivers_df is not None and not drivers_df.empty
            else []
        )

        sched_rows = []
        existing_lookup = {}
        if raw_sched is not None and not raw_sched.empty and "Driver Name" in raw_sched.columns:
            for _, r in raw_sched.iterrows():
                existing_lookup[str(r["Driver Name"]).strip().lower()] = r

        all_names = sorted(
            set(active_drivers + [str(r["Driver Name"]).strip() for _, r in raw_sched.iterrows()])
            if raw_sched is not None and not raw_sched.empty
            else set(active_drivers),
            key=lambda n: n.split()[0].upper() if n else "",
        )

        for name in all_names:
            if not name:
                continue
            row_dict = {"Driver Name": name}
            src_row = existing_lookup.get(name.lower())
            for i, dh in enumerate(day_headers):
                prefix = DAY_PREFIXES[i]
                val = ""
                if src_row is not None:
                    if dh in src_row and pd.notna(src_row[dh]):
                        val = str(src_row[dh]).strip()
                    elif prefix in src_row and pd.notna(src_row[prefix]):
                        val = str(src_row[prefix]).strip()
                if val.lower() in ["nan", "none"]:
                    val = ""

                # Overlay approved Long-Range PTO
                if pto_df is not None and not pto_df.empty:
                    d_pto = pto_df[
                        pto_df["Driver Name"].astype(str).str.strip().str.lower() == name.lower()
                    ]
                    for _, p_row in d_pto.iterrows():
                        try:
                            s_dt = pd.to_datetime(p_row["Start Date"]).date()
                            e_dt = pd.to_datetime(p_row["End Date"]).date()
                            if s_dt <= day_dates[i] <= e_dt:
                                val = "Rqst Off"
                                break
                        except Exception:
                            continue

                row_dict[dh] = val
            sched_rows.append(row_dict)

        week_sched_df = pd.DataFrame(sched_rows)
        if not week_sched_df.empty:
            week_sched_df = apply_standing_schedules_to_df(
                week_sched_df, day_headers, standing_rules, overwrite_existing=False
            )

        # ---------------------------------------------------------
        # 17:30 SOFT-FINALIZED ROUTE REDUCTION, WAVE SHOWTIMES & SWEEPER ROSTER TOOL
        # ---------------------------------------------------------
        if not week_sched_df.empty:
            with st.expander(
                "🌆 17:30 Soft-Finalized Route Reduction, Wave Show Times & Sweeper Roster",
                expanded=False,
            ):
                st.caption(
                    "Enter tomorrow's 17:30 finalized route count and number of waves (default 4 waves:"
                    " 10:40 AM, 10:55 AM, 11:00 AM, 11:15 AM). Show Times automatically calculate"
                    " 30 minutes prior to each wave, Sweepers (+10%) and remaining Helpers match Wave 1's show time"
                    " (and post as Wave 1 Drivers on Discord), and On-Call remains available for manual selection."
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
                        index=3,  # Defaults to 4 waves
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
                total_active_needed = soft_routes + sweeper_target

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

                # Stateful 17:30 Plan management (supports wave reassignment + standalone auto-save)
                plan_state_key = f"plan_1730_df_{target_date_iso}"
                plan_sig_key = f"plan_1730_sig_{target_date_iso}"
                wave_cfg_sig = tuple((w["wave_time"], w["routes"]) for w in wave_specs)
                pool_sig = tuple(
                    (str(r.get("Driver Name", "")).strip(), str(r.get(target_dh, "")).strip())
                    for _, r in week_sched_df.iterrows()
                    if str(r.get(target_dh, "")).strip() in ["Driver", "Sweeper", "Helper", "On-Call"]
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
                        live_roster_df=st.session_state.get("roster_df"),
                    )
                    computed_df = _compute_1730_roster_plan(
                        week_sched_df=week_sched_df,
                        target_day_header=target_dh,
                        day_headers=day_headers,
                        wave_specs=wave_specs,
                        wave_to_show=wave_to_show,
                        confirmed_routes=soft_routes,
                        drivers_df=drivers_df,
                        standing_rules=standing_rules,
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
                            f"💾 Auto-saved standalone 17:30 document: `{get_1730_roster_path(target_date_iso)}`"
                            " (Weekly schedule grid is never overwritten)."
                        )

                    m1, m2, m3, m4, m5, m6 = st.columns(6)
                    m1.metric("Scheduled Pool", len(base_plan_df))
                    m2.metric("Drivers", int((base_plan_df["Proposed Shift"] == "Driver").sum()))
                    m3.metric("Sweepers (+10%)", int((base_plan_df["Proposed Shift"] == "Sweeper").sum()))
                    m4.metric("Helpers (Default)", int((base_plan_df["Proposed Shift"] == "Helper").sum()))
                    m5.metric("On-Call (Manual)", int((base_plan_df["Proposed Shift"] == "On-Call").sum()))
                    m6.metric("Released / Off", int((base_plan_df["Proposed Shift"] == "Off").sum()))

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
                                options=["Driver", "Sweeper", "Helper", "On-Call", "Off"],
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

                    # Sync Show Times after any manual shift or wave reassignment, and auto-save standalone file
                    synced_plan = _sync_1730_plan_rows(edited_plan, wave_specs, wave_to_show)
                    if not synced_plan.equals(base_plan_df):
                        st.session_state[plan_state_key] = synced_plan
                        save_1730_roster_to_storage(synced_plan, target_date_iso)
                        st.rerun()

                    # Per-wave over/under capacity warning check (Drivers assigned vs. configured routes)
                    assigned_drivers_only = synced_plan[synced_plan["Proposed Shift"] == "Driver"]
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

                    # Persistent Discord Webhook input & save block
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
                        f"No drivers are currently scheduled as Driver, Sweeper, Helper, or On-Call on {target_dh}."
                    )

        # KPI Summary Bar
        total_shifts = (
            sum(week_sched_df[dh].isin(WORK_CODES).sum() for dh in day_headers)
            if not week_sched_df.empty
            else 0
        )
        total_drivers_wk = (
            sum((week_sched_df[dh] == "Driver").sum() for dh in day_headers)
            if not week_sched_df.empty
            else 0
        )
        total_req_wk = sum(expected_routes_dict.values())
        ot_drivers = 0
        if not week_sched_df.empty:
            for _, r in week_sched_df.iterrows():
                if sum(str(r.get(dh, "")).strip() in WORK_CODES for dh in day_headers) > 4:
                    ot_drivers += 1

        sk1, sk2, sk3, sk4 = st.columns(4)
        sk1.metric("Rostered Team Size", len(week_sched_df))
        sk2.metric("Weekly Drivers vs. Req", f"{int(total_drivers_wk)} / {int(total_req_wk)}")
        sk3.metric("Total Work Shifts", int(total_shifts))
        sk4.metric("Overtime Risk (>4 Shifts)", ot_drivers)

        # Daily Breakdown: Scheduled Drivers vs. Required + Role Breakdown
        if not week_sched_df.empty:
            st.markdown("#### 📊 Daily Coverage & Shift Breakdown")
            cov_cols = st.columns(7)
            breakdown_rows = []
            for i, dh in enumerate(day_headers):
                day_series = week_sched_df[dh].fillna("").astype(str).str.strip()
                req_cnt = int(expected_routes_dict.get(dh, DEFAULT_EXPECTED_ROUTES))
                drv_cnt = int((day_series == "Driver").sum())
                swp_cnt = int((day_series == "Sweeper").sum())
                hlp_cnt = int((day_series == "Helper").sum())
                ops_am_cnt = int((day_series == "OPS-AM").sum())
                ops_pm_cnt = int((day_series == "OPS-PM").sum())
                oncall_cnt = int((day_series == "On-Call").sum())
                off_cnt = int(day_series.isin(["Off", "Rqst Off"]).sum())
                delta_cnt = drv_cnt - req_cnt

                with cov_cols[i]:
                    st.metric(
                        label=f"{dh} Drivers",
                        value=f"{drv_cnt} / {req_cnt}",
                        delta=f"{delta_cnt:+d}" if delta_cnt != 0 else "On Target",
                        delta_color="normal" if delta_cnt >= 0 else "inverse",
                    )
                    st.caption(
                        f"Swp: **{swp_cnt}** | OC: **{oncall_cnt}** | Hlp: **{hlp_cnt}**"
                    )

                breakdown_rows.append(
                    {
                        "Day": dh,
                        "Drivers (Sched / Req)": f"{drv_cnt} / {req_cnt}",
                        "Driver Delta": f"{delta_cnt:+d}" if delta_cnt != 0 else "0",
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
                prev_df = load_local_schedule(year=p_yr, week_num=p_wk)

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
                    st.toast("Auto-generated weekly schedule (+20% Driver buffer)!", icon="⚡")
                    st.rerun()
                else:
                    st.error("Failed to save auto-generated weekly schedule.")
        with act2:
            if st.button("🧹 Clear Non-PTO Shifts", use_container_width=True):
                cleared = week_sched_df.copy()
                for dh in day_headers:
                    cleared[dh] = cleared[dh].apply(lambda v: v if v == "Rqst Off" else "")
                if save_weekly_schedule_to_storage(cleared, year=yr, week_num=wk_num):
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
            week_sched_df["Total Shifts"] = week_sched_df.apply(
                lambda r: sum(str(r.get(dh, "")).strip() in WORK_CODES for dh in day_headers),
                axis=1,
            )
            week_sched_df["OT Alert"] = week_sched_df["Total Shifts"].apply(
                lambda cnt: "⚠️ OT (>40h)" if cnt > 4 else ""
            )

            col_cfg = {
                "Driver Name": st.column_config.TextColumn("Driver Name", disabled=True, width="medium"),
                "Total Shifts": st.column_config.NumberColumn("Shifts", disabled=True, width="small"),
                "OT Alert": st.column_config.TextColumn("Status", disabled=True, width="small"),
            }
            for dh in day_headers:
                col_cfg[dh] = st.column_config.SelectboxColumn(dh, options=SHIFT_OPTIONS, width="small")

            edited_sched = st.data_editor(
                week_sched_df,
                column_config=col_cfg,
                use_container_width=True,
                hide_index=True,
                key=f"sched_editor_{week_key}",
            )

            pdf_filename = (
                f"Week {wk_num:02d} Schedule "
                f"{day_dates[0].strftime('%d')}-{day_dates[6].strftime('%d %b').upper()}.pdf"
            )
            try:
                pdf_bytes = generate_schedule_pdf(
                    schedule_df=edited_sched,
                    day_dates=day_dates,
                    day_headers=day_headers,
                    week_num=wk_num,
                    revision_label=f"Week {wk_num:02d} ({yr})",
                )
                pdf_btn_placeholder.download_button(
                    label="📄 Export to PDF",
                    data=pdf_bytes,
                    file_name=pdf_filename,
                    mime="application/pdf",
                    use_container_width=True,
                )
            except ImportError as e:
                pdf_btn_placeholder.button(
                    "📄 Export to PDF",
                    disabled=True,
                    help=str(e),
                    use_container_width=True,
                )

            if save_sched_btn:
                save_cols = ["Driver Name"] + day_headers
                if save_weekly_schedule_to_storage(edited_sched[save_cols], year=yr, week_num=wk_num):
                    log_dispatch_action(
                        f"Saved weekly schedule for {week_key}.",
                        username=st.session_state.get("user_name"),
                    )
                    st.toast(f"Schedule for Week {wk_num} saved!", icon="💾")
                    st.rerun()
                else:
                    st.error("Failed to save weekly schedule.")

            with st.expander("📣 Discord Schedule Announcement Generator", expanded=False):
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

        with c_left:
            st.markdown("### 🏖️ Long-Range Time-Off / PTO Tracker")
            with st.form("add_pto_form", clear_on_submit=True):
                driver_names = (
                    sorted(drivers_df["Driver Name"].dropna().unique().tolist())
                    if drivers_df is not None and not drivers_df.empty
                    else []
                )
                pto_driver = (
                    st.selectbox("Driver Name", options=driver_names)
                    if driver_names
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
                    st.toast("PTO log updated!", icon="💾")
                    st.rerun()
                else:
                    st.error("Failed to update PTO log.")

        with c_right:
            st.markdown("### 🔒 Standing / Fixed Weekly Schedule Rules")
            st.caption(
                "Add multiple recurring rules per team member: fixed days (e.g., Mon/Tue OPS-AM),"
                " weekly shift quotas (e.g., 2 days OPS-AM + 2 days Driver), or 'Cannot Work' blackout days."
            )

            driver_names = (
                sorted(drivers_df["Driver Name"].dropna().unique().tolist())
                if drivers_df is not None and not drivers_df.empty
                else []
            )
            rule_driver = (
                st.selectbox("Select Team Member", options=driver_names, key="rule_driver_sel")
                if driver_names
                else st.text_input("Team Member Name", key="rule_driver_txt")
            )

            rule_shift = st.selectbox(
                "Rule Shift / Constraint Type",
                options=[
                    "Driver",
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
                    "Days Team Member CANNOT Work (Blackout Days)",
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

                    # Prevent duplicate identical Fixed Days / Cannot Work entries on overlapping days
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
                        # Update existing quota rule for the same shift if present, otherwise append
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
                            pattern_desc = f"🚫 Cannot Work: {', '.join(r_item.get('days', []))}"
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
                                    st.toast("Standing rule removed.", icon="🗑️")
                                    st.rerun()
                                else:
                                    st.error("Failed to remove standing rule.")
