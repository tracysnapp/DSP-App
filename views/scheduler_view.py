import datetime
import io
import math
import pandas as pd
import streamlit as st

from engine import (
    ATTENDANCE_LOG_PATH,
    SCHEDULE_HISTORY_DIR,
    SCHEDULE_STATE_PATH,
    get_amazon_week_info,
    get_local_today,
    get_week_dates,
    load_local_attendance_log,
    load_local_schedule_by_week,
    load_local_standing_rules,
    load_local_webhook_url,
    save_local_schedule_by_week,
    save_local_standing_rules,
    save_local_webhook_url,
    safe_save_dataframe,
)
from modules.fleet import normalize_person_name, resolve_canonical_driver_name
from modules.schedule import (
    DAY_ORDER,
    REPORTLAB_AVAILABLE,
    apply_standing_schedules_to_df,
    auto_generate_pattern_weekly_schedule,
    calculate_driver_attendance_metrics,
    generate_discord_schedule,
    generate_schedule_pdf,
    normalize_standing_rules,
    send_discord_webhook,
)


def _generate_wave_times():
    """Generates 5-minute interval time strings from 08:30 AM to 01:00 PM."""
    times = []
    curr = datetime.datetime(2026, 1, 1, 8, 30)
    end = datetime.datetime(2026, 1, 1, 13, 0)
    while curr <= end:
        times.append(curr.strftime("%I:%M %p").lstrip("0"))
        curr += datetime.timedelta(minutes=5)
    return times


def _format_showtime(wave_time_str):
    """Calculates driver showtime 30 minutes prior to Amazon wave time."""
    try:
        dt = datetime.datetime.strptime(wave_time_str.strip(), "%I:%M %p")
        show_dt = dt - datetime.timedelta(minutes=30)
        return show_dt.strftime("%I:%M %p").lstrip("0")
    except Exception:
        return wave_time_str


def _build_1730_discord_announcement(
    wave_configs,
    wave_assignments,
    sweeper_names,
    helper_names,
    on_call_names,
    target_date_str,
):
    """
    Builds a sub-2,000-character Discord announcement starting with @everyone.
    Lists sweepers and helpers alongside Wave 1 drivers (no route counts).
    """
    lines = [
        f"@everyone **📋 NEXT-DAY ROUTE & WAVE ASSIGNMENTS ({target_date_str})**",
        "Please check your wave and report at your scheduled showtime (30 mins prior to wave):",
        "",
    ]

    for idx, w_cfg in enumerate(wave_configs):
        w_time = w_cfg["time"]
        show_time = _format_showtime(w_time)
        drivers_in_wave = list(wave_assignments.get(idx, []))

        if idx == 0:
            drivers_in_wave.extend([s for s in sweeper_names if s not in drivers_in_wave])
            drivers_in_wave.extend([h for h in helper_names if h not in drivers_in_wave])

        if not drivers_in_wave:
            continue

        drivers_sorted = sorted(drivers_in_wave, key=lambda n: n.strip().lower())
        lines.append(f"**🌊 Wave {idx + 1} — {w_time} (Showtime: {show_time})**")
        lines.append(", ".join(drivers_sorted))
        lines.append("")

    if on_call_names:
        oc_sorted = sorted(on_call_names, key=lambda n: n.strip().lower())
        lines.append("**🕒 On-Call / Standby (08:30 AM – 11:00 AM)**")
        lines.append(", ".join(oc_sorted))
        lines.append("")

    lines.append("Reply with 👍 to confirm receipt. Drive safe!")
    msg = "\n".join(lines)

    if len(msg) > 1990:
        msg = msg[:1980] + "\n..."
    return msg


def render_scheduler_view(is_admin, save_master_schedule_state):
    st.title("📅 Weekly Master Scheduler & 17:30 Route Cut Tool")

    today = get_local_today()
    cur_year, cur_week, cur_sun, cur_sat = get_amazon_week_info(today)

    # --- Week Selector Bar ---
    wc1, wc2, wc3 = st.columns([1.5, 1.5, 3])
    with wc1:
        sel_year = st.number_input(
            "Schedule Year",
            min_value=2025,
            max_value=2030,
            value=int(cur_year),
            step=1,
            key="sched_year_input",
        )
    with wc2:
        sel_week = st.number_input(
            "Amazon Week #",
            min_value=1,
            max_value=53,
            value=int(cur_week),
            step=1,
            key="sched_week_input",
        )

    day_dates = get_week_dates(int(sel_year), int(sel_week))
    day_headers = [f"{d.strftime('%a')} {d.strftime('%d %b')}" for d in day_dates]
    week_range_label = (
        f"{day_dates[0].strftime('%d-%b')} to {day_dates[6].strftime('%d-%b-%Y')}"
    )

    with wc3:
        st.info(f"**Selected Week {int(sel_week):02d} ({int(sel_year)}):** {week_range_label}")

    week_key = f"{int(sel_year)}_W{int(sel_week):02d}"
    if st.session_state.get("loaded_schedule_week_key") != week_key:
        loaded_df = load_local_schedule_by_week(int(sel_year), int(sel_week))
        drivers_df = st.session_state.get("drivers_df", pd.DataFrame())

        active_drivers = []
        if drivers_df is not None and not drivers_df.empty and "Driver Name" in drivers_df.columns:
            if "Status" in drivers_df.columns:
                active_drivers = (
                    drivers_df[drivers_df["Status"].astype(str).str.upper() == "ACTIVE"]["Driver Name"]
                    .dropna()
                    .astype(str)
                    .str.strip()
                    .tolist()
                )
            else:
                active_drivers = (
                    drivers_df["Driver Name"].dropna().astype(str).str.strip().tolist()
                )

        if loaded_df is None or loaded_df.empty:
            rows = []
            for dn in sorted(list(set(active_drivers)), key=lambda x: x.lower()):
                r = {"Driver Name": dn}
                for dh in day_headers:
                    r[dh] = ""
                rows.append(r)
            loaded_df = pd.DataFrame(rows, columns=["Driver Name"] + day_headers)
        else:
            # Map existing Day columns (e.g. 'Sun' or 'Sun 06 Dec') into current week's headers
            remapped = pd.DataFrame()
            remapped["Driver Name"] = loaded_df["Driver Name"].astype(str).str.strip()
            for i, d_prefix in enumerate(DAY_ORDER):
                target_h = day_headers[i]
                src_c = next(
                    (c for c in loaded_df.columns if str(c).strip().lower().startswith(d_prefix.lower())),
                    None,
                )
                remapped[target_h] = (
                    loaded_df[src_c].fillna("").astype(str).str.strip() if src_c else ""
                )

            # Ensure all active drivers from Master Directory are present
            existing_norms = {normalize_person_name(n) for n in remapped["Driver Name"]}
            new_rows = []
            for dn in active_drivers:
                if normalize_person_name(dn) not in existing_norms:
                    nr = {"Driver Name": dn}
                    for dh in day_headers:
                        nr[dh] = ""
                    new_rows.append(nr)
            if new_rows:
                remapped = pd.concat([remapped, pd.DataFrame(new_rows)], ignore_index=True)

            loaded_df = remapped.sort_values(
                by="Driver Name", key=lambda s: s.str.lower()
            ).reset_index(drop=True)

        st.session_state["schedule_df"] = loaded_df
        st.session_state["loaded_schedule_week_key"] = week_key

    schedule_df = st.session_state.get("schedule_df", pd.DataFrame())
    standing_rules = normalize_standing_rules(load_local_standing_rules())

    tab_grid, tab_1730, tab_rules, tab_att = st.tabs(
        [
            "📆 Weekly Shift Matrix & Auto-Builder",
            "✂️ 17:30 Soft-Finalized Route Cut & Wave Tool",
            "📌 Standing Rules & Blackout Days",
            "📊 Attendance & Reliability Audit",
        ]
    )

    # =========================================================================
    # TAB 1: WEEKLY SHIFT MATRIX & AUTO-BUILDER
    # =========================================================================
    with tab_grid:
        with st.expander("⚙️ Demand-Balanced Auto-Scheduler (+20% Overstrength)", expanded=False):
            st.caption(
                "Enter expected daily Amazon routes. The scheduler builds a +20% overstrength roster "
                "(Drivers only, respecting Standing Rules, PTO, max consecutive days, and trailing 30-day attendance reliability)."
            )
            route_cols = st.columns(7)
            expected_routes = {}
            for i, dh in enumerate(day_headers):
                with route_cols[i]:
                    expected_routes[dh] = st.number_input(
                        dh,
                        min_value=0,
                        max_value=80,
                        value=35,
                        step=1,
                        key=f"exp_routes_{week_key}_{i}",
                    )

            opt1, opt2, opt3, opt4 = st.columns(4)
            with opt1:
                target_shifts = st.number_input(
                    "Target Shifts / Driver", min_value=1, max_value=6, value=4, step=1
                )
            with opt2:
                min_shifts = st.number_input(
                    "Min Shifts / Driver", min_value=0, max_value=5, value=2, step=1
                )
            with opt3:
                max_consec = st.number_input(
                    "Max Consecutive Days", min_value=3, max_value=7, value=5, step=1
                )
            with opt4:
                clear_existing = st.checkbox(
                    "Overwrite Existing Non-PTO Shifts", value=False
                )

            if st.button("🪄 Auto-Generate Weekly Schedule", type="primary"):
                prev_year = int(sel_year) if int(sel_week) > 1 else int(sel_year) - 1
                prev_week = int(sel_week) - 1 if int(sel_week) > 1 else 52
                prev_df = load_local_schedule_by_week(prev_year, prev_week)
                att_df = load_local_attendance_log()
                drivers_df = st.session_state.get("drivers_df", pd.DataFrame())

                generated_df = auto_generate_pattern_weekly_schedule(
                    schedule_df,
                    day_headers,
                    expected_routes,
                    drivers_df=drivers_df,
                    target_shifts_per_driver=int(target_shifts),
                    min_shifts_per_driver=int(min_shifts),
                    prev_week_schedule_df=prev_df,
                    max_consecutive_days=int(max_consec),
                    clear_existing_non_pto=clear_existing,
                    standing_rules_dict=standing_rules,
                    attendance_log_df=att_df,
                )
                st.session_state["schedule_df"] = generated_df
                st.success("Generated demand-balanced schedule! Review below and click Save.")
                st.rerun()

        # Daily Headcount Coverage Summary
        work_codes = ["Driver", "Sweeper", "Helper", "OPS-AM", "OPS-PM"]
        cov_cols = st.columns(7)
        for i, dh in enumerate(day_headers):
            if dh in schedule_df.columns:
                drv_cnt = int((schedule_df[dh] == "Driver").sum())
                swp_cnt = int((schedule_df[dh] == "Sweeper").sum())
                tot_cnt = int(schedule_df[dh].isin(work_codes).sum())
            else:
                drv_cnt = swp_cnt = tot_cnt = 0
            with cov_cols[i]:
                st.metric(
                    label=dh,
                    value=f"{drv_cnt} Drv",
                    delta=f"{swp_cnt} Swp | {tot_cnt} Tot",
                    delta_color="off",
                )

        shift_options = [
            "",
            "Driver",
            "Sweeper",
            "Helper",
            "OPS-AM",
            "OPS-PM",
            "On-Call",
            "Rqst Off",
            "Off",
        ]
        col_cfg = {
            "Driver Name": st.column_config.TextColumn("Driver Name", disabled=True, width="medium")
        }
        for dh in day_headers:
            col_cfg[dh] = st.column_config.SelectboxColumn(
                dh, options=shift_options, width="small"
            )

        edited_sched = st.data_editor(
            schedule_df,
            use_container_width=True,
            hide_index=True,
            key=f"sched_editor_{week_key}",
            column_config=col_cfg,
        )

        if not edited_sched.equals(schedule_df):
            st.session_state["schedule_df"] = edited_sched
            schedule_df = edited_sched

        b1, b2, b3 = st.columns([2, 2, 2])
        with b1:
            if st.button("💾 Save Weekly Schedule", type="primary", use_container_width=True):
                ok_week = save_local_schedule_by_week(int(sel_year), int(sel_week), schedule_df)
                ok_master = save_master_schedule_state(schedule_df)
                if ok_week and ok_master:
                    st.success(f"Saved Week {int(sel_week):02d} schedule to disk & GCS!")
                else:
                    st.error("Failed to save schedule to disk/GCS.")
        with b2:
            if st.button("📌 Apply Standing Rules to Blank Cells", use_container_width=True):
                applied_df = apply_standing_schedules_to_df(
                    schedule_df, day_headers, standing_rules, overwrite_existing=False
                )
                st.session_state["schedule_df"] = applied_df
                st.toast("Applied standing rules to open cells.", icon="📌")
                st.rerun()
        with b3:
            if REPORTLAB_AVAILABLE:
                pdf_bytes = generate_schedule_pdf(
                    schedule_df,
                    day_dates,
                    day_headers,
                    week_num=int(sel_week),
                )
                st.download_button(
                    label="📄 Export Landscape PDF",
                    data=pdf_bytes,
                    file_name=f"JNA_Schedule_W{int(sel_week):02d}_{int(sel_year)}.pdf",
                    mime="application/pdf",
                    use_container_width=True,
                )

        # Discord Weekly Schedule Publisher
        with st.expander("📣 Publish Weekly Schedule to Discord", expanded=False):
            saved_webhook = load_local_webhook_url()
            webhook_input = st.text_input(
                "Discord Webhook URL",
                value=saved_webhook,
                type="password",
                key="sched_discord_webhook",
            )
            if webhook_input != saved_webhook and webhook_input.startswith("http"):
                save_local_webhook_url(webhook_input)

            discord_preview = generate_discord_schedule(schedule_df, week_str=week_range_label)
            st.text_area("Discord Message Preview", value=discord_preview, height=220)
            if st.button("🚀 Send Schedule to Discord", key="btn_send_sched_discord"):
                ok, msg = send_discord_webhook(webhook_input, discord_preview)
                if ok:
                    st.success(msg)
                else:
                    st.error(msg)

    # =========================================================================
    # TAB 2: 17:30 SOFT-FINALIZED ROUTE CUT & WAVE TOOL
    # =========================================================================
    with tab_1730:
        st.subheader("✂️ 17:30 Soft-Finalized Route Reduction & Wave Assignment")
        st.caption(
            "Reconcile tomorrow's scheduled drivers against Amazon's 17:30 route count. "
            "Generates a separate next-day wave document without altering your Master Weekly Schedule."
        )

        default_tomorrow = today + datetime.timedelta(days=1)
        target_date = st.date_input(
            "Target Operating Date",
            value=default_tomorrow,
            key="cut_target_date",
        )
        target_day_prefix = target_date.strftime("%a")
        target_date_formatted = target_date.strftime("%A, %b %d, %Y")

        # Load the schedule corresponding to target_date
        t_year, t_week, _, _ = get_amazon_week_info(target_date)
        t_sched_df = (
            schedule_df
            if (int(t_year) == int(sel_year) and int(t_week) == int(sel_week))
            else load_local_schedule_by_week(int(t_year), int(t_week))
        )

        target_col = (
            next(
                (c for c in t_sched_df.columns if str(c).strip().lower().startswith(target_day_prefix.lower())),
                None,
            )
            if t_sched_df is not None and not t_sched_df.empty
            else None
        )

        sched_drivers = []
        sched_sweepers = []
        sched_helpers = []
        sched_oncall = []

        if target_col and t_sched_df is not None and not t_sched_df.empty:
            for _, r in t_sched_df.iterrows():
                dn = str(r.get("Driver Name", "")).strip()
                sh = str(r.get(target_col, "")).strip().upper()
                if not dn:
                    continue
                if sh == "DRIVER":
                    sched_drivers.append(dn)
                elif sh == "SWEEPER":
                    sched_sweepers.append(dn)
                elif sh == "HELPER":
                    sched_helpers.append(dn)
                elif sh in ["ON-CALL", "ON CALL", "STANDBY"]:
                    sched_oncall.append(dn)

        # Optional: Upload 17:30 Cortex Soft-Finalized Export to auto-match routed drivers
        soft_cortex = st.file_uploader(
            "Optional: Upload 17:30 Soft-Finalized Cortex Export (CSV/Excel) to Auto-Identify Cut Drivers",
            type=["csv", "xlsx", "xls"],
            key="soft_cortex_1730_uploader",
        )
        cortex_routed_set = set()
        if soft_cortex is not None:
            try:
                sc_df = (
                    pd.read_csv(soft_cortex)
                    if soft_cortex.name.lower().endswith(".csv")
                    else pd.read_excel(soft_cortex)
                )
                d_col = next(
                    (c for c in sc_df.columns if "driver" in c.lower() and "name" in c.lower()),
                    None,
                )
                t_col = next((c for c in sc_df.columns if "transporter" in c.lower()), None)
                drivers_df = st.session_state.get("drivers_df", pd.DataFrame())
                if d_col:
                    for _, r in sc_df.iterrows():
                        raw_n = str(r.get(d_col, "")).strip()
                        raw_t = str(r.get(t_col, "")).strip() if t_col else ""
                        if raw_n:
                            canon = resolve_canonical_driver_name(
                                raw_n, drivers_df, transporter_id=raw_t
                            )
                            cortex_routed_set.add(normalize_person_name(canon))
            except Exception as e:
                st.error(f"Could not parse 17:30 Cortex file: {e}")

        c_k1, c_k2, c_k3, c_k4 = st.columns(4)
        c_k1.metric("Scheduled Drivers", len(sched_drivers))
        c_k2.metric("Scheduled Sweepers", len(sched_sweepers))
        c_k3.metric("Scheduled Helpers", len(sched_helpers))
        c_k4.metric("Scheduled On-Call", len(sched_oncall))

        # Wave Configuration (Default 4 waves: 10:40 AM, 10:55 AM, 11:00 AM, 11:15 AM)
        st.markdown("**🌊 Wave Timing & Route Counts**")
        wave_time_options = _generate_wave_times()
        default_wave_times = ["10:40 AM", "10:55 AM", "11:00 AM", "11:15 AM"]
        default_wave_counts = [10, 10, 10, 8]

        wave_configs = []
        w_cols = st.columns(4)
        for w_idx in range(4):
            with w_cols[w_idx]:
                st.markdown(f"**Wave {w_idx + 1}**")
                def_t = default_wave_times[w_idx]
                t_idx = wave_time_options.index(def_t) if def_t in wave_time_options else 0
                wt = st.selectbox(
                    f"Wave {w_idx + 1} Time",
                    options=wave_time_options,
                    index=t_idx,
                    key=f"w1730_time_{w_idx}",
                )
                wc = st.number_input(
                    f"Wave {w_idx + 1} Routes",
                    min_value=0,
                    max_value=25,
                    value=default_wave_counts[w_idx],
                    step=1,
                    key=f"w1730_cnt_{w_idx}",
                )
                wave_configs.append({"time": wt, "count": int(wc)})

        total_wave_routes = sum(w["count"] for w in wave_configs)
        rec_sweepers = round(total_wave_routes * 0.10)
        max_oncall = math.ceil(total_wave_routes * 0.10)
        st.info(
            f"**Total Routes Across Waves:** {total_wave_routes} | "
            f"**Target Sweepers (~10% nearest):** {rec_sweepers} | "
            f"**On-Call Cap (+10%):** {max_oncall}"
        )

        # Driver Disposition Table (Keep on Route vs Cut to Sweeper / On-Call / Off)
        if sched_drivers:
            disp_rows = []
            # Rank drivers by composite score so lowest-ranked are suggested first for cuts
            drivers_df = st.session_state.get("drivers_df", pd.DataFrame())
            score_lookup = {}
            if drivers_df is not None and not drivers_df.empty and "Driver Name" in drivers_df.columns:
                for _, dr in drivers_df.iterrows():
                    dn_n = normalize_person_name(dr.get("Driver Name", ""))
                    try:
                        score_lookup[dn_n] = float(dr.get("Overall Score", 100.0))
                    except Exception:
                        score_lookup[dn_n] = 100.0

            sorted_sched_drivers = sorted(
                sched_drivers,
                key=lambda n: score_lookup.get(normalize_person_name(n), 100.0),
                reverse=True,
            )

            for idx, dn in enumerate(sorted_sched_drivers):
                dn_norm = normalize_person_name(dn)
                if cortex_routed_set:
                    default_action = (
                        "Active Route" if dn_norm in cortex_routed_set else "Cut -> On-Call"
                    )
                else:
                    default_action = (
                        "Active Route" if idx < total_wave_routes else "Cut -> On-Call"
                    )

                disp_rows.append(
                    {
                        "Driver Name": dn,
                        "Score": score_lookup.get(dn_norm, 100.0),
                        "17:30 Assignment": default_action,
                        "Wave": "Wave 1",
                    }
                )

            disp_df = pd.DataFrame(disp_rows)

            # Auto-distribute Active Route drivers across Waves 1..4 based on wave counts
            active_indices = disp_df[disp_df["17:30 Assignment"] == "Active Route"].index.tolist()
            cursor = 0
            for w_idx, w_cfg in enumerate(wave_configs):
                cnt = w_cfg["count"]
                for a_i in active_indices[cursor : cursor + cnt]:
                    disp_df.at[a_i, "Wave"] = f"Wave {w_idx + 1}"
                cursor += cnt

            edited_disp = st.data_editor(
                disp_df,
                use_container_width=True,
                hide_index=True,
                key="disp_1730_editor",
                column_config={
                    "Driver Name": st.column_config.TextColumn("Driver Name", disabled=True),
                    "Score": st.column_config.NumberColumn("DQI Score", disabled=True, format="%.1f"),
                    "17:30 Assignment": st.column_config.SelectboxColumn(
                        "17:30 Assignment",
                        options=[
                            "Active Route",
                            "Cut -> Sweeper",
                            "Cut -> On-Call",
                            "Cut -> VTO / Off",
                        ],
                    ),
                    "Wave": st.column_config.SelectboxColumn(
                        "Wave",
                        options=["Wave 1", "Wave 2", "Wave 3", "Wave 4"],
                    ),
                },
            )

            # Validate Wave Route Counts & Warn on Mismatch
            wave_assignments = {0: [], 1: [], 2: [], 3: []}
            final_sweepers = list(sched_sweepers)
            final_oncall = list(sched_oncall)

            for _, r in edited_disp.iterrows():
                dn = str(r["Driver Name"]).strip()
                act = str(r["17:30 Assignment"]).strip()
                wv = str(r["Wave"]).strip()
                if act == "Active Route":
                    w_num = int(wv.split()[-1]) - 1 if wv.startswith("Wave ") else 0
                    wave_assignments[w_num].append(dn)
                elif act == "Cut -> Sweeper":
                    if dn not in final_sweepers:
                        final_sweepers.append(dn)
                elif act == "Cut -> On-Call":
                    if dn not in final_oncall:
                        final_oncall.append(dn)

            for w_idx, w_cfg in enumerate(wave_configs):
                assigned_cnt = len(wave_assignments[w_idx])
                target_cnt = w_cfg["count"]
                if assigned_cnt != target_cnt:
                    st.warning(
                        f"⚠️ **Wave {w_idx + 1} ({w_cfg['time']}) Route Count Mismatch:** "
                        f"{assigned_cnt} drivers assigned vs {target_cnt} routes configured."
                    )

            # Save Separate 17:30 Wave Document
            if st.button("💾 Save Separate 17:30 Next-Day Wave Roster", type="primary"):
                wave_doc_rows = []
                for w_idx, w_cfg in enumerate(wave_configs):
                    w_time = w_cfg["time"]
                    show_t = _format_showtime(w_time)
                    members = list(wave_assignments[w_idx])
                    if w_idx == 0:
                        for s in final_sweepers:
                            wave_doc_rows.append(
                                {
                                    "Date": target_date.strftime("%Y-%m-%d"),
                                    "Wave": f"Wave 1 ({w_time})",
                                    "Showtime": show_t,
                                    "Role": "Sweeper",
                                    "Driver Name": s,
                                }
                            )
                        for h in sched_helpers:
                            wave_doc_rows.append(
                                {
                                    "Date": target_date.strftime("%Y-%m-%d"),
                                    "Wave": f"Wave 1 ({w_time})",
                                    "Showtime": show_t,
                                    "Role": "Helper",
                                    "Driver Name": h,
                                }
                            )
                    for m in members:
                        wave_doc_rows.append(
                            {
                                "Date": target_date.strftime("%Y-%m-%d"),
                                "Wave": f"Wave {w_idx + 1} ({w_time})",
                                "Showtime": show_t,
                                "Role": "Driver",
                                "Driver Name": m,
                            }
                        )
                for oc in final_oncall:
                    wave_doc_rows.append(
                        {
                            "Date": target_date.strftime("%Y-%m-%d"),
                            "Wave": "On-Call (08:30 AM - 11:00 AM)",
                            "Showtime": "08:30 AM",
                            "Role": "On-Call",
                            "Driver Name": oc,
                        }
                    )
                wave_doc_df = pd.DataFrame(wave_doc_rows)
                out_path = f"{SCHEDULE_HISTORY_DIR}/wave_assignments_{target_date.strftime('%Y-%m-%d')}.xlsx"
                if safe_save_dataframe(wave_doc_df, out_path):
                    st.success(f"Saved separate wave document to `{out_path}` (Master schedule untouched).")
                else:
                    st.error("Failed to save 17:30 wave document.")

            discord_1730_msg = _build_1730_discord_announcement(
                wave_configs,
                wave_assignments,
                final_sweepers,
                sched_helpers,
                final_oncall,
                target_date_formatted,
            )
            st.text_area(
                f"17:30 Discord Announcement ({len(discord_1730_msg)} / 2000 chars)",
                value=discord_1730_msg,
                height=240,
            )
            saved_webhook = load_local_webhook_url()
            if st.button("🚀 Publish 17:30 Wave Roster to Discord", key="btn_post_1730_discord"):
                ok, msg = send_discord_webhook(saved_webhook, discord_1730_msg)
                if ok:
                    st.success(msg)
                else:
                    st.error(msg)
        else:
            st.info(f"No drivers scheduled for {target_date_formatted}.")

    # =========================================================================
    # TAB 3: STANDING RULES & BLACKOUT DAYS
    # =========================================================================
    with tab_rules:
        st.subheader("📌 Standing Driver Rules & Unavailable Days")
        st.caption(
            "Configure multiple standing rules per driver (e.g., Fixed Days, Weekly Quotas, or Cannot Work blackout days)."
        )

        drivers_df = st.session_state.get("drivers_df", pd.DataFrame())
        driver_choices = (
            sorted(drivers_df["Driver Name"].dropna().astype(str).str.strip().unique().tolist())
            if drivers_df is not None and not drivers_df.empty and "Driver Name" in drivers_df.columns
            else []
        )

        if driver_choices:
            rc1, rc2, rc3 = st.columns([2, 1.5, 1.5])
            with rc1:
                rule_driver = st.selectbox("Select Driver", options=driver_choices, key="rule_drv_sel")
            with rc2:
                rule_mode = st.selectbox(
                    "Rule Type",
                    options=["Fixed Days", "Weekly Quota"],
                    key="rule_mode_sel",
                )
            with rc3:
                rule_shift = st.selectbox(
                    "Shift / Constraint",
                    options=[
                        "Driver",
                        "Sweeper",
                        "Helper",
                        "OPS-AM",
                        "OPS-PM",
                        "On-Call",
                        "Cannot Work",
                    ],
                    key="rule_shift_sel",
                )

            if rule_mode == "Fixed Days":
                rule_days = st.multiselect(
                    "Select Days of Week",
                    options=DAY_ORDER,
                    key="rule_days_multi",
                )
                lock_only = st.checkbox(
                    "Lock driver ONLY to these fixed days (do not auto-schedule extra days)",
                    value=False,
                    key="rule_lock_only_chk",
                )
                rule_dpw = len(rule_days)
            else:
                rule_days = []
                lock_only = False
                rule_dpw = st.number_input(
                    "Target Days Per Week",
                    min_value=1,
                    max_value=6,
                    value=2,
                    step=1,
                    key="rule_dpw_num",
                )

            if st.button("➕ Add Standing Rule", type="primary"):
                dn_key = rule_driver.strip().lower()
                raw_rules = load_local_standing_rules()
                norm = normalize_standing_rules(raw_rules)
                entry = norm.get(dn_key, {"display_name": rule_driver.strip(), "rules": []})
                new_r = {
                    "rule_id": f"r_{len(entry['rules'])}_{int(datetime.datetime.now().timestamp())}",
                    "mode": rule_mode,
                    "days": rule_days,
                    "days_per_week": int(rule_dpw),
                    "shift": rule_shift,
                    "lock_only_fixed_days": bool(lock_only),
                }
                entry["rules"].append(new_r)
                norm[dn_key] = entry
                if save_local_standing_rules(norm):
                    st.success(f"Added {rule_mode} rule ({rule_shift}) for {rule_driver}.")
                    st.rerun()
                else:
                    st.error("Failed to save standing rules.")

        st.divider()
        st.markdown("**Active Standing Rules**")
        if standing_rules:
            for dn_key, entry in sorted(standing_rules.items(), key=lambda x: x[1]["display_name"].lower()):
                disp_n = entry["display_name"]
                for r_idx, r in enumerate(entry.get("rules", [])):
                    col_txt, col_del = st.columns([5, 1])
                    if r["mode"] == "Fixed Days":
                        desc = f"**{disp_n}** — Fixed `{r['shift']}` on `{', '.join(r['days'])}`"
                        if r.get("lock_only_fixed_days"):
                            desc += " *(Locked Only)*"
                    else:
                        desc = f"**{disp_n}** — Weekly Quota: `{r['days_per_week']} days/wk` as `{r['shift']}`"
                    col_txt.markdown(desc)
                    if col_del.button("🗑️", key=f"del_rule_{dn_key}_{r_idx}"):
                        entry["rules"].pop(r_idx)
                        if not entry["rules"]:
                            standing_rules.pop(dn_key, None)
                        save_local_standing_rules(standing_rules)
                        st.rerun()
        else:
            st.info("No standing rules configured yet.")

    # =========================================================================
    # TAB 4: ATTENDANCE & RELIABILITY AUDIT
    # =========================================================================
    with tab_att:
        st.subheader("📊 Driver Attendance & Reliability Audit")
        att_log_df = load_local_attendance_log()
        metrics_df = calculate_driver_attendance_metrics(schedule_df, att_log_df)
        if not metrics_df.empty:
            st.dataframe(metrics_df, use_container_width=True, hide_index=True)

        with st.expander("➕ Log New Attendance Infraction", expanded=False):
            ac1, ac2, ac3, ac4 = st.columns([2, 1.5, 2, 2])
            drivers_df = st.session_state.get("drivers_df", pd.DataFrame())
            d_list = (
                sorted(drivers_df["Driver Name"].dropna().astype(str).str.strip().unique().tolist())
                if drivers_df is not None and not drivers_df.empty and "Driver Name" in drivers_df.columns
                else []
            )
            with ac1:
                inf_driver = st.selectbox("Driver", options=d_list, key="att_tab_drv")
            with ac2:
                inf_date = st.date_input("Date", value=today, key="att_tab_date")
            with ac3:
                inf_type = st.selectbox(
                    "Infraction Type",
                    options=[
                        "Call-Out (Same Day)",
                        "No-Call No-Show (NCNS)",
                        "Late Arrival (> 15 mins)",
                        "Incomplete Shift / Left Early",
                    ],
                    key="att_tab_type",
                )
            with ac4:
                inf_notes = st.text_input("Notes", key="att_tab_notes")

            if st.button("Save Attendance Record", type="primary"):
                new_rec = pd.DataFrame(
                    [
                        {
                            "Date": inf_date.strftime("%Y-%m-%d"),
                            "Driver Name": inf_driver,
                            "Infraction Type": inf_type,
                            "Notes": inf_notes,
                            "Logged By": st.session_state.get("current_user", "Ops Manager"),
                        }
                    ]
                )
                combined_att = pd.concat([att_log_df, new_rec], ignore_index=True)
                if safe_save_dataframe(combined_att, ATTENDANCE_LOG_PATH):
                    st.success("Attendance infraction logged.")
                    st.rerun()
                else:
                    st.error("Failed to save attendance log.")
