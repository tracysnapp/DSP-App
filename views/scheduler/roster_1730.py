import datetime
import hashlib
import io
import math

import pandas as pd
import streamlit as st
from engine import (
    get_1730_roster_path,
    get_local_date,
    log_dispatch_action,
    save_1730_roster_to_storage,
    save_weekly_targets_storage,
)
from modules.roster import _normalize_person_name, get_driver_bounce_back_history
from modules.schedule import send_discord_webhook
from views.scheduler.common import (
    DEFAULT_EXPECTED_ROUTES,
    DEFAULT_WAVE_TIMES,
    DISCORD_MAX_CHARS,
    WAVE_ROUTE_COUNT_OPTIONS,
    WAVE_TIME_OPTIONS,
    WEBHOOK_STORAGE_KEY,
    WORK_CODES,
    invalidate_scheduler_caches,
)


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
        cnt = min(15, max(1, base_per_wave + (1 if i < remainder else 0)))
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

        rows.append({"Wave": f"Wave {i + 1}", "Wave Time": w_time, "Routes": cnt})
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
                rt_cnt = min(15, max(1, int(float(row.get("Routes", 1)))))
            except Exception:
                rt_cnt = 1

            if not raw_time or raw_time.lower() in ["nan", "none"]:
                continue

            dt = pd.to_datetime(raw_time, format="mixed", errors="coerce")
            if pd.isna(dt):
                dt = pd.to_datetime(f"{local_today_str} {raw_time}", errors="coerce")
            if pd.notna(dt):
                w_str = dt.strftime("%I:%M %p").lstrip("0")
                s_str = (dt - pd.Timedelta(minutes=30)).strftime("%I:%M %p").lstrip("0")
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


def _compute_1730_roster_plan(
    week_sched_df: pd.DataFrame,
    target_day_header: str,
    day_headers: list,
    wave_specs: list,
    confirmed_routes: int,
    drivers_df: pd.DataFrame,
    constraints_lookup: dict,
    att_penalties: dict,
    bounce_history: dict = None,
) -> pd.DataFrame:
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
            if dh != target_day_header and str(row.get(dh, "")).strip() in WORK_CODES
        )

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
            "_is_rule_locked": 1 if is_locked else 0,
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

        # Compute merit-only rank (ignoring _is_locked) to flag locked drivers who would lose a route
        merit_df = cand_df.sort_values(
            by=["_bounce_prot", "Effective Score", "Other Shifts", "Driver Name"],
            ascending=[False, False, True, True],
        ).reset_index(drop=True)
        merit_rank_map = {
            row["Driver Name"]: idx + 1 for idx, row in merit_df.iterrows()
        }
        cand_df["Merit Rank"] = cand_df["Driver Name"].map(merit_rank_map)

        cand_df = cand_df.sort_values(
            by=[
                "_is_locked",
                "_bounce_prot",
                "Effective Score",
                "Other Shifts",
                "Driver Name",
            ],
            ascending=[False, False, False, True, True],
        ).reset_index(drop=True)

        wave_slot_assignments = [
            (ws["wave_time"], ws["show_time"])
            for ws in wave_specs
            for _ in range(ws["routes"])
        ]

        new_statuses, assigned_waves, assigned_shows = [], [], []
        for idx in range(len(cand_df)):
            orig_status = str(cand_df.at[idx, "Current Status"]).strip()
            is_rule_locked = int(cand_df.at[idx, "_is_rule_locked"]) == 1
            m_rank = int(cand_df.at[idx, "Merit Rank"])

            if is_rule_locked and m_rank > confirmed_routes:
                warn_tag = f"⚠️ Locked Override (Merit #{m_rank} — Would Lose Day)"
                existing_reason = str(cand_df.at[idx, "Priority Reason"]).strip()
                cand_df.at[idx, "Priority Reason"] = (
                    f"{warn_tag}, {existing_reason}" if existing_reason else warn_tag
                )

            if idx < confirmed_routes:
                new_statuses.append("ORE" if orig_status == "ORE" else "Driver")
                w_val, s_val = (
                    wave_slot_assignments[idx]
                    if idx < len(wave_slot_assignments)
                    else (first_wave_time, first_wave_show)
                )
            elif idx < confirmed_routes + sweeper_cap:
                new_statuses.append("Sweeper")
                w_val, s_val = first_wave_time, first_wave_show
            else:
                new_statuses.append("Helper")
                w_val, s_val = first_wave_time, first_wave_show
            assigned_waves.append(w_val)
            assigned_shows.append(s_val)

        cand_df["Proposed Shift"] = new_statuses
        cand_df["Wave Time"] = assigned_waves
        cand_df["Show Time"] = assigned_shows
    else:
        cand_df = pd.DataFrame()

    if ore_rider_candidates:
        rider_df = pd.DataFrame(ore_rider_candidates).sort_values(by=["Driver Name"]).reset_index(drop=True)
        rider_df["Merit Rank"] = None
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


def _generate_merit_list_pdf(plan_df: pd.DataFrame, target_date_obj: datetime.date) -> bytes:
    """
    Generates a management Merit List PDF matching the manual layout:
      Columns: Rank | Driver Name | Current Status | Proposed Shift | Wave Time | Show Time
      Sorting:
        1. Assigned Waves (ORE -> ORE - Rider -> Driver) ordered by Wave Time, then Rank
        2. Sweepers (Wave Time blank) ordered by Rank
        3. Helpers / On-Call / Standby (Wave Time blank) ordered by Rank
    """
    try:
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import letter
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.lib.units import inch
        from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    except ImportError as exc:
        raise ImportError(
            "PDF export requires `reportlab`. Install it via `pip install reportlab`."
        ) from exc

    pdf_df = plan_df.copy()
    # Exclude explicitly released/off rows if any
    pdf_df = pdf_df[pdf_df["Proposed Shift"].astype(str).str.strip().str.upper() != "OFF"].copy()

    def _group_order(shift_val: str) -> int:
        s = str(shift_val).strip().upper()
        if s in ["ORE", "ORE - RIDER", "DRIVER"]:
            return 0
        if s == "SWEEPER":
            return 1
        if s == "HELPER":
            return 2
        if s in ["ON-CALL", "ON CALL", "STANDBY"]:
            return 3
        return 4

    def _wave_role_order(shift_val: str) -> int:
        s = str(shift_val).strip().upper()
        if s == "ORE":
            return 0
        if s == "ORE - RIDER":
            return 1
        if s == "DRIVER":
            return 2
        return 3

    def _wave_dt_key(wave_str: str):
        dt = pd.to_datetime(str(wave_str).strip(), format="%I:%M %p", errors="coerce")
        if pd.isna(dt):
            return pd.Timestamp.max
        return dt

    pdf_df["_grp"] = pdf_df["Proposed Shift"].apply(_group_order)
    pdf_df["_w_dt"] = pdf_df.apply(
        lambda r: _wave_dt_key(r["Wave Time"]) if r["_grp"] == 0 else pd.Timestamp.max,
        axis=1,
    )
    pdf_df["_w_role"] = pdf_df["Proposed Shift"].apply(_wave_role_order)
    pdf_df["_rank_num"] = pd.to_numeric(pdf_df["Rank"], errors="coerce").fillna(9999)

    pdf_df = pdf_df.sort_values(
        by=["_grp", "_w_dt", "_w_role", "_rank_num", "Driver Name"],
        ascending=[True, True, True, True, True],
    ).reset_index(drop=True)

    # Format display rows (blank out Wave Time for Sweepers / Helpers / On-Call)
    headers = ["Rank", "Driver Name", "Current Status", "Proposed Shift", "Wave Time", "Show Time"]
    table_data = [headers]
    group_divider_rows = []
    prev_grp_key = None

    for i, r in pdf_df.iterrows():
        grp = int(r["_grp"])
        wave_display = str(r.get("Wave Time", "")).strip() if grp == 0 else ""
        show_display = str(r.get("Show Time", "")).strip()
        rank_display = str(int(r["_rank_num"])) if pd.notna(r["_rank_num"]) and r["_rank_num"] < 9999 else ""

        curr_grp_key = (grp, wave_display if grp == 0 else "")
        if prev_grp_key is not None and curr_grp_key != prev_grp_key:
            group_divider_rows.append(i + 1)  # +1 for header row offset
        prev_grp_key = curr_grp_key

        table_data.append(
            [
                rank_display,
                str(r.get("Driver Name", "")).strip(),
                str(r.get("Current Status", "")).strip(),
                str(r.get("Proposed Shift", "")).strip(),
                wave_display,
                show_display,
            ]
        )

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=letter,
        leftMargin=0.45 * inch,
        rightMargin=0.45 * inch,
        topMargin=0.4 * inch,
        bottomMargin=0.4 * inch,
        title=f"Merit List {target_date_obj.strftime('%d%b%y').upper()}",
    )

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "MeritTitle",
        parent=styles["Heading2"],
        fontName="Helvetica-Bold",
        fontSize=12,
        leading=14,
        spaceAfter=4,
        alignment=1,
    )
    subtitle_style = ParagraphStyle(
        "MeritSubtitle",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=8.5,
        leading=10,
        textColor=colors.HexColor("#4b5563"),
        spaceAfter=8,
        alignment=1,
    )

    date_str = target_date_obj.strftime("%d%b%y").upper()
    elements = [
        Paragraph(f"Merit List — {target_date_obj.strftime('%A, %B %d, %Y')}", title_style),
        Paragraph(f"Management Copy ({date_str}) &bull; Total Rostered Pool: {len(pdf_df)}", subtitle_style),
        Spacer(1, 2),
    ]

    # Fit cleanly on one letter page regardless of pool size
    col_widths = [0.55 * inch, 2.55 * inch, 1.15 * inch, 1.15 * inch, 1.05 * inch, 1.05 * inch]
    row_count = len(table_data)
    font_size = 7.5 if row_count <= 58 else 6.8
    v_pad = 2.2 if row_count <= 58 else 1.5

    tbl = Table(table_data, colWidths=col_widths, repeatRows=1)
    style_cmds = [
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1f2937")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, 0), 8),
        ("BOTTOMPADDING", (0, 0), (-1, 0), 4),
        ("TOPPADDING", (0, 0), (-1, 0), 4),
        ("FONTNAME", (0, 1), (-1, -1), "Helvetica"),
        ("FONTSIZE", (0, 1), (-1, -1), font_size),
        ("TOPPADDING", (0, 1), (-1, -1), v_pad),
        ("BOTTOMPADDING", (0, 1), (-1, -1), v_pad),
        ("ALIGN", (0, 0), (0, -1), "CENTER"),
        ("ALIGN", (2, 0), (-1, -1), "CENTER"),
        ("ALIGN", (1, 0), (1, -1), "LEFT"),
        ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#d1d5db")),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f9fafb")]),
    ]
    for r_idx in group_divider_rows:
        style_cmds.append(("LINEABOVE", (0, r_idx), (-1, r_idx), 1.1, colors.HexColor("#374151")))

    tbl.setStyle(TableStyle(style_cmds))
    elements.append(tbl)

    doc.build(elements)
    return buf.getvalue()


def _build_1730_discord_notice(
    plan_df: pd.DataFrame,
    target_day_label: str,
    wave_specs: list,
) -> str:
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
                w_time, s_time, w_lbl = ws["wave_time"], ws["show_time"], ws["wave_label"]
                sub = active_drivers_df[active_drivers_df["Wave Time"] == w_time].sort_values(
                    by="_first_name"
                )
                if not sub.empty:
                    seen_waves.add(w_time)
                    names = [str(n).strip() for n in sub["Driver Name"].tolist()]
                    lines.append(f"**{w_lbl} ({w_time}) — Show: `{s_time}`**")
                    lines.append(", ".join(names)) if inline_names else lines.extend(
                        [f"• {n}" for n in names]
                    )

            leftover = active_drivers_df[
                ~active_drivers_df["Wave Time"].isin(seen_waves)
            ].sort_values(by="_first_name")
            for _, r in leftover.iterrows():
                s_val = str(r.get("Show Time", first_wave_show)).strip()
                tag = f" (`{s_val}`)" if s_val else ""
                lines.append(f"• {str(r['Driver Name']).strip()}{tag}")
        else:
            lines.append("• None")

        if oncalls:
            lines.extend(["", "📲 **ON-CALL STANDBY — Keep Phone Available 08:30–11:00 AM:**"])
            lines.append(", ".join([str(o).strip() for o in oncalls])) if inline_names else lines.extend(
                [f"• {str(o).strip()}" for o in oncalls]
            )
        if offs:
            lines.extend(["", "🏠 **RELEASED / OFF:**"])
            lines.append(", ".join([str(x).strip() for x in offs])) if inline_names else lines.extend(
                [f"• {str(x).strip()}" for x in offs]
            )
        return "\n".join(lines)

    msg = _render_notice(inline_names=False)
    if len(msg) > DISCORD_MAX_CHARS:
        msg = _render_notice(inline_names=True)
    if len(msg) > DISCORD_MAX_CHARS:
        msg = msg[: DISCORD_MAX_CHARS - 25].rstrip() + "\n*(Truncated at 2000 chars)*"
    return msg


def render_1730_roster_expander(
    week_key: str,
    week_sched_df: pd.DataFrame,
    day_dates: list,
    day_headers: list,
    expected_routes_dict: dict,
    drivers_df: pd.DataFrame,
    constraints_lookup: dict,
    att_penalties: dict,
    att_df: pd.DataFrame,
    weekly_targets: dict,
):
    """Renders the collapsible 17:30 Soft-Finalized Route Reduction & Discord Publisher tool."""
    if week_sched_df.empty:
        return

    with st.expander(
        "🌆 17:30 Soft-Finalized Route Reduction, Wave Show Times & Sweeper Roster",
        expanded=False,
    ):
        enable_1730 = st.toggle(
            "Enable 17:30 Roster Calculation (turn off while editing the weekly grid for fastest response)",
            value=False,
            key=f"enable_1730_{week_key}",
        )
        if not enable_1730:
            return

        st.caption(
            "Enter tomorrow's 17:30 finalized route count and number of waves (default 4 waves:"
            " 10:40 AM, 10:55 AM, 11:00 AM, 11:15 AM). Show Times automatically calculate"
            " 30 minutes prior to each wave, Sweepers (+10%), ORE - Riders, and remaining Helpers match Wave 1's show time,"
            " and On-Call remains available for manual selection."
            " Bounce-back rotation checks who actually drove a solo route on prior days (including call-out backfills)."
        )
        tomorrow_dt = get_local_date() + datetime.timedelta(days=1)
        default_day_idx = next(
            (idx_d for idx_d, d_obj in enumerate(day_dates) if d_obj == tomorrow_dt),
            0,
        )

        rc1, rc2 = st.columns([1.2, 2.8])
        with rc1:
            target_dh = st.selectbox(
                "Target Operating Day",
                options=day_headers,
                index=default_day_idx,
                key=f"cut_day_{week_key}",
            )
            target_date_obj = day_dates[day_headers.index(target_dh)]
            target_date_iso = target_date_obj.strftime("%Y-%m-%d")
            default_rt_cnt = int(expected_routes_dict.get(target_dh, DEFAULT_EXPECTED_ROUTES))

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
        if base_plan_df.empty:
            st.warning(
                f"No drivers are currently scheduled as Driver, ORE, ORE - Rider, Sweeper, Helper, or On-Call on {target_dh}."
            )
            return

        with ctrl_c1:
            st.caption(
                f"💾 Standalone 17:30 document: `{get_1730_roster_path(target_date_iso)}`"
                " (Weekly schedule grid is never overwritten)."
            )

        locked_override_df = base_plan_df[
            base_plan_df["Priority Reason"].astype(str).str.contains("Would Lose Day", na=False)
        ]
        if not locked_override_df.empty:
            flagged_list = ", ".join(
                f"**{r['Driver Name']}** (Net Rank: {r['Effective Score']})"
                for _, r in locked_override_df.iterrows()
            )
            st.warning(
                f"⚠️ **Locked Day Warning — Would Have Lost Route on Score:** {flagged_list}. "
                "These drivers kept a slot solely due to a Locked Standing Rule."
            )

        m1, m2, m3, m4, m5, m6 = st.columns(6)
        m1.metric("Scheduled Pool", len(base_plan_df))
        m2.metric("Drivers / ORE", int(base_plan_df["Proposed Shift"].isin(["Driver", "ORE"]).sum()))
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
                    options=["Driver", "ORE", "ORE - Rider", "Sweeper", "Helper", "On-Call", "Off"],
                    width="small",
                ),
                "Wave Time": st.column_config.SelectboxColumn(
                    "Wave Time",
                    options=[""] + wave_list,
                    width="small",
                ),
                "Show Time": st.column_config.TextColumn("Show Time (-30m)", disabled=True, width="small"),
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

        assigned_drivers_only = synced_plan[synced_plan["Proposed Shift"].isin(["Driver", "ORE"])]
        wave_imbalances = []
        for ws in wave_specs:
            w_time, w_lbl, target_cnt = ws["wave_time"], ws["wave_label"], int(ws["routes"])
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
            if st.button("💾 Save Webhook", use_container_width=True, key=f"save_wh_1730_{week_key}"):
                clean_wh = str(wh_1730_input).strip()
                st.session_state["discord_1730_webhook_saved"] = clean_wh
                weekly_targets[WEBHOOK_STORAGE_KEY] = clean_wh
                if save_weekly_targets_storage(weekly_targets):
                    invalidate_scheduler_caches()
                    st.toast("17:30 Discord webhook saved!", icon="💾")
                else:
                    st.error("Failed to save webhook URL.")

        b_save_doc, b_pdf, b_discord = st.columns(3)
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

        with b_pdf:
            merit_pdf_name = f"Merit List {target_date_obj.strftime('%d%b%y').upper()}.pdf"
            try:
                merit_pdf_bytes = _generate_merit_list_pdf(synced_plan, target_date_obj)
                st.download_button(
                    label="📥 Export Merit List PDF",
                    data=merit_pdf_bytes,
                    file_name=merit_pdf_name,
                    mime="application/pdf",
                    use_container_width=True,
                    key=f"dl_merit_pdf_{target_date_iso}",
                )
            except ImportError as e:
                st.button("📄 Export Merit List PDF", disabled=True, help=str(e), use_container_width=True)

        discord_1730_msg = _build_1730_discord_notice(synced_plan, target_dh, wave_specs)
        msg_hash = hashlib.md5(discord_1730_msg.encode("utf-8")).hexdigest()[:10]

        with b_discord:
            if st.button(
                "🚀 Post 17:30 Roster & Show Times to Discord",
                use_container_width=True,
                key=f"post_1730_discord_{week_key}",
            ):
                active_wh = str(
                    wh_1730_input or st.session_state.get("discord_1730_webhook_saved", "")
                ).strip()
                if not active_wh:
                    st.error("Paste a Discord Webhook URL above before posting.")
                else:
                    if active_wh != st.session_state.get("discord_1730_webhook_saved", ""):
                        st.session_state["discord_1730_webhook_saved"] = active_wh
                        weekly_targets[WEBHOOK_STORAGE_KEY] = active_wh
                        save_weekly_targets_storage(weekly_targets)
                        invalidate_scheduler_caches()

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
                        st.toast("Posted 17:30 roster & show times to Discord!", icon="📣") if ok else st.error(msg)

        with st.expander("📋 Preview / Copy 17:30 Discord Roster Text", expanded=False):
            st.caption(f"Character Count: **{len(discord_1730_msg)} / {DISCORD_MAX_CHARS}**")
            st.text_area(
                "17:30 Roster Message",
                value=discord_1730_msg,
                height=260,
                key=f"txt_1730_{week_key}_{msg_hash}",
            )
