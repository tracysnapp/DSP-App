import datetime
import html

import pandas as pd
import streamlit as st
from engine import (
    DISCORD_WEBHOOK_URL,
    get_local_date,
    log_dispatch_action,
    save_weekly_schedule_to_storage,
    save_weekly_targets_storage,
)
from modules.schedule import (
    apply_standing_schedules_to_df,
    auto_generate_pattern_weekly_schedule,
    generate_discord_schedule,
    send_discord_webhook,
)
from modules.schedule.rotation import find_locked_day_score_warnings
from views.scheduler.common import (
    DAY_PREFIXES,
    DEFAULT_EXPECTED_ROUTES,
    ROUTE_DRIVER_CODES,
    SHIFT_OPTIONS,
    WORK_CODES,
    build_pto_date_lookup,
    cached_generate_schedule_pdf,
    cached_load_week_schedule,
    format_rule_basis_from_constraints,
    get_active_driver_names,
    get_amazon_week_details,
    get_saved_targets_for_week,
    invalidate_scheduler_caches,
)
from views.scheduler.roster_1730 import render_1730_roster_expander


def _render_color_coded_schedule_matrix(
    sched_df: pd.DataFrame,
    day_headers: list,
    constraints_lookup: dict,
):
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
        basis_txt = format_rule_basis_from_constraints(c_info)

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

            is_fixed_rule = d_prefix in fixed_map and fixed_map[d_prefix] == val and val != ""
            is_quota_rule = val in quota_shifts and val != ""
            is_standing_shift = is_fixed_rule or is_quota_rule
            is_blocked_day = d_prefix in blocked_set

            cell_bg, cell_color, font_weight, font_style = bg_row, "#111827", "400", "normal"
            border_css = "1px solid #e5e7eb"
            display_val = html.escape(val) if val else "&mdash;"

            if val == "🚫 Off" or (is_blocked_day and val in ["", "Off", "🚫 Off"]):
                cell_bg, cell_color, font_weight, display_val = "#fef2f2", "#b91c1c", "700", "🚫 Off"
            elif is_blocked_day and val in WORK_CODES + ["On-Call"]:
                cell_bg, cell_color, font_weight = "#fef3c7", "#92400e", "800"
                border_css = "2px dashed #d97706"
                display_val = f"✋ {html.escape(val)}"
            elif val == "ORE":
                cell_bg, cell_color, font_weight = "#f3e8ff", "#6b21a8", "700"
            elif val == "ORE - Rider":
                cell_bg, cell_color, font_weight = "#ede9fe", "#4c1d95", "700"
            elif val in ["OPS-AM", "OPS-PM"]:
                cell_bg, cell_color = "#eef2ff", "#1e3a8a"
            elif val == "Sweeper":
                cell_bg, cell_color = "#fef3c7", "#92400e"
            elif val == "Helper":
                cell_bg, cell_color = "#ecfdf5", "#065f46"
            elif val == "Rqst Off":
                cell_bg, cell_color, font_style = "#f3f4f6", "#6b7280", "italic"

            if is_standing_shift and not is_blocked_day:
                font_weight, border_css = "800", "2px solid #2563eb"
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


def render_weekly_grid_tab(
    drivers_df: pd.DataFrame,
    pto_df: pd.DataFrame,
    standing_rules: dict,
    weekly_targets: dict,
    att_df: pd.DataFrame,
    constraints_lookup: dict,
    att_penalties: dict,
):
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

    yr, wk_num, day_dates, day_headers, range_str = get_amazon_week_details(
        st.session_state["sched_anchor_date"]
    )
    week_key = f"{yr}_W{wk_num:02d}"
    st.markdown(f"### Amazon Week {wk_num} ({yr}) &bull; `{range_str}`")

    with st.expander("🎯 Expected Daily Route Targets (1-Week Forecast)", expanded=False):
        saved_wk_targets = get_saved_targets_for_week(weekly_targets, yr, wk_num)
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
                invalidate_scheduler_caches()
                st.toast("Weekly route targets saved!", icon="🎯")
                st.rerun()
            else:
                st.error("Failed to save weekly route targets.")

    saved_wk_targets = get_saved_targets_for_week(weekly_targets, yr, wk_num)
    expected_routes_dict = {
        dh: int(
            saved_wk_targets.get(
                dh, saved_wk_targets.get(DAY_PREFIXES[i], DEFAULT_EXPECTED_ROUTES)
            )
        )
        for i, dh in enumerate(day_headers)
    }

    raw_sched = cached_load_week_schedule(yr, wk_num)
    active_drivers = get_active_driver_names(drivers_df)
    existing_lookup = (
        {
            str(r["Driver Name"]).strip().lower(): r
            for _, r in raw_sched.iterrows()
        }
        if raw_sched is not None and not raw_sched.empty and "Driver Name" in raw_sched.columns
        else {}
    )
    all_names = sorted(set(active_drivers), key=lambda n: n.split()[0].upper() if n else "")
    pto_lookup = build_pto_date_lookup(pto_df, day_dates)

    sched_rows = []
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
            row_dict[dh] = "" if val.lower() in ["nan", "none"] else val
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

    render_1730_roster_expander(
        week_key=week_key,
        week_sched_df=week_sched_df,
        day_dates=day_dates,
        day_headers=day_headers,
        expected_routes_dict=expected_routes_dict,
        drivers_df=drivers_df,
        constraints_lookup=constraints_lookup,
        att_penalties=att_penalties,
        att_df=att_df,
        weekly_targets=weekly_targets,
    )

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
    ot_drivers = (
        int((week_sched_df[day_headers].isin(WORK_CODES).sum(axis=1) > 4).sum())
        if not week_sched_df.empty
        else 0
    )

    sk1, sk2, sk3, sk4, sk5 = st.columns(5)
    sk1.metric("Rostered Team Size", len(week_sched_df))
    sk2.metric("Weekly Drivers vs. Req", f"{int(total_drivers_wk)} / {int(total_req_wk)}")
    sk3.metric("Total Work Shifts", int(total_shifts))
    sk4.metric("ORE / Trainer Shifts", f"{int(total_ore_wk)} / {int(total_rider_wk)}")
    sk5.metric("Overtime Risk (>4 Shifts)", ot_drivers)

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
                st.caption(f"Swp: **{swp_cnt}** | Hlp: **{hlp_cnt}**{ore_tag}")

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
            st.dataframe(pd.DataFrame(breakdown_rows), use_container_width=True, hide_index=True)

    act1, act2, act3, act4 = st.columns([1.1, 1.1, 1, 1])
    with act1:
        if st.button("⚡ Auto-Fill Schedule", use_container_width=True):
            prev_date = st.session_state["sched_anchor_date"] - datetime.timedelta(days=7)
            p_yr, p_wk, _, _, _ = get_amazon_week_details(prev_date)
            prev_df = cached_load_week_schedule(p_yr, p_wk)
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
                invalidate_scheduler_caches()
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
                invalidate_scheduler_caches()
                st.toast("Cleared non-PTO shifts.", icon="🧹")
                st.rerun()
            else:
                st.error("Failed to clear non-PTO shifts.")
    with act3:
        save_sched_btn = st.button("💾 Save Weekly Schedule", type="primary", use_container_width=True)
    pdf_btn_placeholder = act4.empty()

    if week_sched_df.empty:
        return

    week_sched_df["Rule Basis"] = week_sched_df["Driver Name"].apply(
        lambda n: format_rule_basis_from_constraints(constraints_lookup.get(str(n).strip().lower()))
    )
    # Initial counts before editor renders
    week_sched_df["Total Shifts"] = week_sched_df[day_headers].isin(WORK_CODES).sum(axis=1)
    week_sched_df["OT Alert"] = week_sched_df["Total Shifts"].apply(
        lambda cnt: "⚠️ OT (>40h)" if cnt > 4 else ""
    )

    display_cols = ["Driver Name", "Rule Basis"] + day_headers + ["Total Shifts", "OT Alert"]
    col_cfg = {
        "Driver Name": st.column_config.TextColumn("Driver Name", disabled=True, width="medium"),
        "Rule Basis": st.column_config.TextColumn("Rule Basis", disabled=True, width="medium"),
        "Total Shifts": st.column_config.NumberColumn("Shifts", disabled=True, width="small"),
        "OT Alert": st.column_config.TextColumn("Status", disabled=True, width="small"),
    }
    for dh in day_headers:
        col_cfg[dh] = st.column_config.SelectboxColumn(dh, options=SHIFT_OPTIONS, width="small")

    edited_sched = st.data_editor(
        week_sched_df[display_cols].copy(),
        column_config=col_cfg,
        use_container_width=True,
        hide_index=True,
        key=f"sched_editor_{week_key}",
    )

    # Recalculate Total Shifts, OT Alert, and Locked Day Warnings live from edited_sched
    edited_sched = edited_sched.copy()
    edited_sched["Total Shifts"] = edited_sched[day_headers].isin(WORK_CODES).sum(axis=1)
    edited_sched["OT Alert"] = edited_sched["Total Shifts"].apply(
        lambda cnt: "⚠️ OT (>40h)" if cnt > 4 else ""
    )

    locked_score_warnings = find_locked_day_score_warnings(
        schedule_df=edited_sched,
        day_headers=day_headers,
        expected_routes_dict=expected_routes_dict,
        drivers_df=drivers_df,
        standing_rules_dict=standing_rules,
        attendance_log_df=att_df,
    )
    if locked_score_warnings:
        warn_lines = [
            f"• **{w['driver_name']}** on **{w['day']}** ({w['shift']}) — "
            f"Score **{w['score']:.1f}** vs. cutoff **{w['cutoff_score']:.1f}** "
            f"(Merit Rank **#{w['rank']} / {w['cap']}** buffered cap)"
            for w in locked_score_warnings
        ]
        st.warning(
            "⚠️ **Locked Day Score Warning — Would Have Lost Shift on Merit:**\n"
            + "\n".join(warn_lines)
        )

    blackout_overrides = []
    for _, r_chk in edited_sched.iterrows():
        d_nm = str(r_chk.get("Driver Name", "")).strip()
        c_info = constraints_lookup.get(d_nm.lower())
        if not c_info or not c_info["blocked_days"]:
            continue
        for dh in day_headers:
            val_chk = str(r_chk.get(dh, "")).strip()
            if dh.split()[0] in c_info["blocked_days"] and val_chk in WORK_CODES + ["On-Call"]:
                blackout_overrides.append(f"**{d_nm}** on **{dh}** ({val_chk})")

    if blackout_overrides:
        st.info(
            "✋ **Manual Override on Standing Day Off Active:** "
            + ", ".join(blackout_overrides)
            + " — included in daily coverage and the 17:30 Roster."
        )

    with st.expander("🎨 Color-Coded Schedule Matrix (Standing Rules vs. Auto-Assigned & ORE)", expanded=False):
        _render_color_coded_schedule_matrix(edited_sched, day_headers, constraints_lookup)

    pdf_filename = (
        f"Week {wk_num:02d} Schedule "
        f"{day_dates[0].strftime('%d')}-{day_dates[6].strftime('%d %b').upper()}.pdf"
    )
    pdf_ready_key = f"pdf_ready_{week_key}"
    with pdf_btn_placeholder:
        if st.session_state.get(pdf_ready_key):
            try:
                sched_json = edited_sched[["Driver Name"] + day_headers].to_json(orient="split")
                pdf_bytes = cached_generate_schedule_pdf(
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
                st.button("📄 Export to PDF", disabled=True, help=str(e), use_container_width=True)
        else:
            if st.button("📄 Prepare PDF", use_container_width=True, key=f"prep_pdf_{week_key}"):
                st.session_state[pdf_ready_key] = True
                st.rerun()

    if save_sched_btn:
        save_cols = ["Driver Name"] + day_headers
        save_df = edited_sched[save_cols].copy()
        # Preserve intentional manual clears of locked days as "Off" so standing rules don't refill them
        for idx_s, r_s in save_df.iterrows():
            d_nm = str(r_s.get("Driver Name", "")).strip()
            c_info = constraints_lookup.get(d_nm.lower())
            if not c_info:
                continue
            fixed_map = c_info.get("fixed_shifts", {})
            for dh in day_headers:
                d_pref = dh.split()[0]
                if d_pref in fixed_map and str(r_s.get(dh, "")).strip() == "":
                    save_df.at[idx_s, dh] = "Off"

        if save_weekly_schedule_to_storage(save_df, year=yr, week_num=wk_num):
            invalidate_scheduler_caches()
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
                st.toast(msg, icon="📅") if ok else st.error(msg)
