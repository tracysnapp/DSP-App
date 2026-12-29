import os
import pandas as pd
import streamlit as st
from engine import (
    DISCORD_WEBHOOK_URL,
    delete_driver_incident,
    load_local_attendance_log,
    load_local_drivers,
    load_local_incidents_log,
    load_local_scorecards,
    log_dispatch_action,
    save_driver_incident,
    update_driver_incident,
)
from modules.schedule import generate_discord_top_drivers, send_discord_webhook
from modules.scorecards import (
    append_to_master_scorecards_ledger,
    calculate_unified_scorecard,
    format_private_driver_scorecard_message,
    get_all_time_leaderboard,
    get_available_scorecard_months,
    get_driver_historical_trend,
    get_monthly_leaderboard,
    push_weekly_scorecards_to_discord,
)
from modules.utils import get_fleet_van_options, get_prioritized_driver_dropdown

INCIDENT_SEVERITIES = [
    "Minor (-3 pts | 7-Day Recognition Hold)",
    "Moderate (-6 pts | 14-Day Recognition Hold)",
    "Severe (-10 pts | 30-Day Recognition Hold)",
    "Critical (-15 pts | Permanent Disqualification)",
]

INCIDENT_CATEGORIES = [
    "Pad / Parking Lot Safety",
    "Damage to Vehicle",
    "Property Damage",
    "Reckless Driving / Netradyne",
    "Customer Complaint / Escalation",
    "Route Refusal / Package Abandonment",
    "Uniform / Dress Code Violation",
    "Left Trash / Unclean Van",
    "Gross Insubordination / Policy",
    "Other",
]


def _build_dotm_discord_message(month_label: str, winner_row: pd.Series, runners_up_df: pd.DataFrame) -> str:
    winner_name = str(winner_row["Driver Name"]).strip()
    winner_dqi = f"{float(winner_row['Monthly Avg DQI']):.2f}"
    winner_pkgs = f"{int(winner_row['Monthly Packages']):,}"
    winner_fico = float(winner_row.get("Avg FICO", 0))
    fico_part = f" | FICO: **{winner_fico:.0f}**" if winner_fico > 0 else ""

    lines = [
        "@everyone",
        f"🏅 **DRIVER OF THE MONTH — {month_label.upper()}** 🏅",
        "",
        f"Congratulations to **{winner_name}** for leading the JNA Logistics team in **{month_label}**!",
        f"• **Monthly Composite DQI:** **{winner_dqi}**",
        f"• **Packages Delivered:** **{winner_pkgs}**{fico_part}",
    ]

    rescues_perf = int(winner_row.get("Rescues Performed", 0))
    if rescues_perf > 0:
        lines.append(f"• **Team Assists / Rescues Performed:** **{rescues_perf}**")

    if not runners_up_df.empty:
        lines.append("")
        lines.append("⭐ **MONTHLY HONOR ROLL (TOP PERFORMERS):**")
        for idx, r in runners_up_df.iterrows():
            lines.append(
                f"• **#{idx + 2} {str(r['Driver Name']).strip()}** — DQI: **{float(r['Monthly Avg DQI']):.2f}** ({int(r['Monthly Packages']):,} pkgs)"
            )

    lines.append("")
    lines.append("Thank you for setting the standard for safety, quality, and reliability at DDK6! 🚐💨")
    return "\n".join(lines)


def _render_itinerary_validation_report(report: dict):
    if not report or report.get("files_seen", 0) == 0:
        return

    w_start = report.get("week_start")
    w_end = report.get("week_end")
    out_of_week = report.get("out_of_week_files", [])
    missing_dates = report.get("missing_dates", [])
    dup_files = report.get("duplicate_files", [])
    dup_rows = report.get("duplicate_rows_dropped", 0)
    undated = report.get("undated_files", [])

    if out_of_week:
        st.error(
            f"🚫 **Out-of-week itinerary file(s) excluded** (expected `{w_start}` to `{w_end}`): "
            + ", ".join(f"`{x}`" for x in out_of_week)
        )
    if missing_dates:
        missing_str = ", ".join(d.strftime("%a %m/%d") for d in missing_dates)
        st.warning(
            f"⚠️ **Incomplete week:** {len(missing_dates)} of 7 day(s) missing from uploaded itineraries — {missing_str}"
        )
    if dup_files or dup_rows > 0:
        parts = []
        if dup_files:
            parts.append(f"duplicate day-file(s): {', '.join(f'`{x}`' for x in dup_files)}")
        if dup_rows > 0:
            parts.append(f"**{dup_rows}** duplicate route row(s) removed")
        st.info("🧹 **Auto-deduplicated:** " + " | ".join(parts))
    if undated:
        st.caption(
            "ℹ️ Could not detect a date in: " + ", ".join(f"`{x}`" for x in undated)
        )
    if not out_of_week and not missing_dates and w_start and w_end:
        st.success(f"✅ All 7 days verified for Amazon week `{w_start}` to `{w_end}`.")


def render_scorecards_tab():
    st.subheader("📊 Driver Scorecards, Rankings & Incident Management")

    sub_nav = st.segmented_control(
        "Scorecard Section",
        options=[
            "📥 Weekly Upload & Calc",
            "🏆 Weekly Leaderboard",
            "🏅 Monthly Standings",
            "🥇 All-Time Career Rankings",
            "📈 Driver Trend Analytics",
            "⚠️ Incident & Behavior Log",
            "📣 Discord Recognition",
        ],
        default="📥 Weekly Upload & Calc",
        label_visibility="collapsed",
        key="scorecards_sub_nav",
    )
    if not sub_nav:
        sub_nav = "📥 Weekly Upload & Calc"

    st.markdown("---")

    master_sc_df = st.session_state.get("scorecards_df")
    if master_sc_df is None or master_sc_df.empty:
        master_sc_df = load_local_scorecards()
        st.session_state["scorecards_df"] = master_sc_df

    # ---------------------------------------------------------
    # 1. WEEKLY UPLOAD & CALCULATION
    # ---------------------------------------------------------
    if sub_nav == "📥 Weekly Upload & Calc":
        st.markdown("#### Upload Weekly Amazon Scorecard Exports")
        st.caption(
            "Automatically merges CDF, Concessions, Quality RTS, DVIC Audit, optional daily Cortex Itineraries (pace & stem times), Master Incidents, and Rescues into a volume-normalized Unified Composite DQI Score."
        )

        u1, u2 = st.columns(2)
        with u1:
            overview_file = st.file_uploader(
                "1. Primary Overview Scorecard (Required)",
                type=["csv", "xlsx"],
                key="sc_overview_up",
            )
            cdf_file = st.file_uploader(
                "2. Customer Delivery Feedback (CDF) Log",
                type=["csv", "xlsx"],
                key="sc_cdf_up",
            )
            concessions_file = st.file_uploader(
                "3. Delivery Concessions / DNRs",
                type=["csv", "xlsx"],
                key="sc_conc_up",
            )
        with u2:
            rts_file = st.file_uploader(
                "4. Quality RTS Log",
                type=["csv", "xlsx"],
                key="sc_rts_up",
            )
            dvic_file = st.file_uploader(
                "5. DVIC Pre-Trip Inspection Audit",
                type=["csv", "xlsx"],
                key="sc_dvic_up",
            )
            itinerary_files = st.file_uploader(
                "6. Daily Cortex Itineraries (Optional — Multi-File for Pace & Stem)",
                type=["xlsx", "csv"],
                accept_multiple_files=True,
                key="sc_itin_up",
            )

        if st.button("⚡ Calculate & Save Weekly Scorecard", type="primary", use_container_width=True):
            if not overview_file:
                st.error("Please upload the Primary Overview Scorecard file first.")
            else:
                try:
                    with st.spinner("Computing Unified Composite DQI Scores..."):
                        calc_df, itin_report = calculate_unified_scorecard(
                            overview_file=overview_file,
                            cdf_file=cdf_file,
                            concessions_file=concessions_file,
                            rts_file=rts_file,
                            dvic_file=dvic_file,
                            itinerary_files=itinerary_files,
                            return_itinerary_report=True,
                        )
                        updated_master = append_to_master_scorecards_ledger(calc_df)
                        load_local_scorecards.clear()
                        st.session_state["scorecards_df"] = updated_master
                        st.session_state["latest_calc_scorecard"] = calc_df
                        st.session_state["latest_itin_report"] = itin_report
                        log_dispatch_action(
                            f"Processed and saved weekly scorecard ({len(calc_df)} drivers, {len(itinerary_files or [])} itinerary file(s)).",
                            username=st.session_state.get("user_name"),
                        )
                        st.toast(f"Scorecard calculated for {len(calc_df)} drivers!", icon="📊")
                except Exception as e:
                    st.error(f"Error calculating scorecard: {e}")

        if "latest_itin_report" in st.session_state:
            _render_itinerary_validation_report(st.session_state["latest_itin_report"])

        if "latest_calc_scorecard" in st.session_state and not st.session_state["latest_calc_scorecard"].empty:
            st.markdown("#### Latest Calculated Results")
            res_df = st.session_state["latest_calc_scorecard"].sort_values(
                by="Unified_Composite_Score", ascending=False
            )
            st.dataframe(res_df, use_container_width=True, hide_index=True)

    # ---------------------------------------------------------
    # 2. WEEKLY LEADERBOARD
    # ---------------------------------------------------------
    elif sub_nav == "🏆 Weekly Leaderboard":
        if master_sc_df is None or master_sc_df.empty or "Week" not in master_sc_df.columns:
            st.info("No historical scorecards uploaded yet.")
            return

        weeks = sorted(master_sc_df["Week"].dropna().unique().tolist(), reverse=True)
        sel_week = st.selectbox("Select Scorecard Week", options=weeks, key="weekly_lb_week_sel")

        week_df = master_sc_df[master_sc_df["Week"] == sel_week].copy()
        score_col = (
            "Unified_Composite_Score"
            if "Unified_Composite_Score" in week_df.columns
            else "Overall Score"
        )
        week_df[score_col] = pd.to_numeric(week_df[score_col], errors="coerce").fillna(0.0)
        week_df = week_df.sort_values(
            by=[score_col, "Packages Delivered"], ascending=[False, False]
        ).reset_index(drop=True)
        week_df.insert(0, "Rank", week_df.index + 1)

        m1, m2, m3, m4 = st.columns(4)
        m1.metric("Drivers Evaluated", len(week_df))
        m2.metric("Team Avg Composite DQI", f"{week_df[score_col].mean():.2f}")
        m3.metric("Top Score", f"{week_df[score_col].max():.2f}")
        m4.metric("Total Packages", f"{int(week_df['Packages Delivered'].sum()):,}")

        st.dataframe(week_df, use_container_width=True, hide_index=True)

    # ---------------------------------------------------------
    # 3. MONTHLY STANDINGS & DRIVER OF THE MONTH
    # ---------------------------------------------------------
    elif sub_nav == "🏅 Monthly Standings":
        available_months = get_available_scorecard_months(master_sc_df)
        if not available_months:
            st.info("No historical scorecards uploaded yet.")
            return

        month_labels = [lbl for _, lbl in available_months]
        label_to_key = {lbl: key for key, lbl in available_months}

        f1, f2, f3 = st.columns([1.4, 1.4, 1])
        with f1:
            sel_month_lbl = st.selectbox(
                "Select Month",
                options=month_labels,
                key="monthly_lb_month_sel",
            )
            sel_month_key = label_to_key[sel_month_lbl]
        with f2:
            min_month_pkgs = st.number_input(
                "Min Monthly Packages to Qualify",
                min_value=0,
                max_value=15000,
                value=600,
                step=100,
                key="monthly_min_pkgs",
            )
        with f3:
            st.markdown("<div style='height: 28px;'></div>", unsafe_allow_html=True)
            month_active_only = st.checkbox(
                "Active Drivers Only",
                value=True,
                key="monthly_active_only",
            )

        monthly_df, included_weeks = get_monthly_leaderboard(
            master_scorecards_df=master_sc_df,
            month_key=sel_month_key,
            min_monthly_deliveries=min_month_pkgs,
            active_drivers_only=month_active_only,
            drivers_df=st.session_state.get("drivers_df"),
        )

        st.caption(
            f"Aggregating **{len(included_weeks)}** Amazon scorecard week(s) mapped to **{sel_month_lbl}**: "
            f"`{', '.join(included_weeks)}`"
        )

        if monthly_df.empty:
            st.warning(f"No driver records found for {sel_month_lbl}.")
            return

        qualified_eligible = monthly_df[
            (~monthly_df["Monthly Rank"].astype(str).str.startswith("Unranked"))
            & (monthly_df["DOTM Eligibility"] == "✅ Eligible")
        ].reset_index(drop=True)

        if not qualified_eligible.empty:
            winner = qualified_eligible.iloc[0]
            st.success(
                f"🏅 **{sel_month_lbl} Driver of the Month Leader:** **{winner['Driver Name']}** "
                f"— Volume-Weighted DQI: **{winner['Monthly Avg DQI']:.2f}** | "
                f"Packages Delivered: **{int(winner['Monthly Packages']):,}** | "
                f"Weeks Tracked: **{int(winner['Weeks in Month'])}**"
            )
        else:
            st.warning(
                "No driver currently meets both the minimum package threshold and clean eligibility criteria for this month."
            )

        m1, m2, m3, m4 = st.columns(4)
        m1.metric("Drivers Evaluated", len(monthly_df))
        m2.metric("Eligible Contenders", len(qualified_eligible))
        m3.metric("Team Avg Monthly DQI", f"{monthly_df['Monthly Avg DQI'].mean():.2f}")
        m4.metric("Total Monthly Packages", f"{int(monthly_df['Monthly Packages'].sum()):,}")

        st.dataframe(monthly_df, use_container_width=True, hide_index=True)

        if not qualified_eligible.empty:
            with st.expander(f"📣 Announce {sel_month_lbl} Driver of the Month on Discord", expanded=False):
                runners_up = qualified_eligible.iloc[1:4].reset_index(drop=True)
                dotm_msg = _build_dotm_discord_message(
                    sel_month_lbl, qualified_eligible.iloc[0], runners_up
                )
                edited_dotm_msg = st.text_area(
                    "Driver of the Month Discord Message",
                    value=dotm_msg,
                    height=240,
                    key=f"dotm_discord_txt_{sel_month_key}",
                )
                default_wh = st.session_state.get("discord_1730_webhook_saved") or DISCORD_WEBHOOK_URL
                dotm_wh = st.text_input(
                    "Discord Webhook URL",
                    value=default_wh,
                    type="password",
                    key=f"dotm_wh_{sel_month_key}",
                )
                if st.button(
                    f"🚀 Publish {sel_month_lbl} Driver of the Month to Discord",
                    type="primary",
                    key=f"pub_dotm_{sel_month_key}",
                ):
                    ok, status_msg = send_discord_webhook(dotm_wh, edited_dotm_msg)
                    if ok:
                        log_dispatch_action(
                            f"Published {sel_month_lbl} Driver of the Month ({qualified_eligible.iloc[0]['Driver Name']}) to Discord.",
                            username=st.session_state.get("user_name"),
                        )
                        st.toast(status_msg, icon="🏅")
                    else:
                        st.error(status_msg)

    # ---------------------------------------------------------
    # 4. ALL-TIME CAREER RANKINGS
    # ---------------------------------------------------------
    elif sub_nav == "🥇 All-Time Career Rankings":
        if master_sc_df is None or master_sc_df.empty:
            st.info("No historical scorecards uploaded yet.")
            return

        f1, f2 = st.columns([1, 2])
        with f1:
            active_only = st.checkbox("Active Drivers Only", value=True, key="career_active_only")
        with f2:
            min_pkgs = st.number_input(
                "Minimum Lifetime Deliveries for Official Rank",
                min_value=0,
                max_value=50000,
                value=1000,
                step=250,
            )

        leaderboard_df = get_all_time_leaderboard(
            master_scorecards_df=master_sc_df,
            min_lifetime_deliveries=min_pkgs,
            active_drivers_only=active_only,
            drivers_df=st.session_state.get("drivers_df"),
        )
        st.dataframe(leaderboard_df, use_container_width=True, hide_index=True)

    # ---------------------------------------------------------
    # 5. DRIVER TREND ANALYTICS
    # ---------------------------------------------------------
    elif sub_nav == "📈 Driver Trend Analytics":
        if master_sc_df is None or master_sc_df.empty or "Driver Name" not in master_sc_df.columns:
            st.info("No historical scorecards uploaded yet.")
            return

        driver_names = sorted(master_sc_df["Driver Name"].dropna().unique().tolist())
        sel_driver = st.selectbox("Select Driver", options=driver_names, key="trend_driver_sel")

        trend_df, summary, driver_incs = get_driver_historical_trend(master_sc_df, sel_driver)
        if trend_df.empty:
            st.warning("No scorecard trend records found for this driver.")
            return

        t1, t2, t3, t4, t5 = st.columns(5)
        t1.metric("Weeks Tracked", summary["weeks_tracked"])
        t2.metric("Career Avg DQI", f"{summary['avg_dqi']:.2f}")
        t3.metric("Latest DQI", f"{summary['recent_score']:.2f}", delta=f"{summary['trend_delta']:+.2f}")
        t4.metric("Lifetime Packages", f"{summary['lifetime_packages']:,}")
        t5.metric("Incidents on Record", summary["incident_count"])

        score_col = (
            "Unified_Composite_Score"
            if "Unified_Composite_Score" in trend_df.columns
            else "Overall Score"
        )
        chart_df = trend_df[["Week", score_col, "Overall Score"]].set_index("Week")
        st.line_chart(chart_df)

        st.markdown("#### Weekly Breakdown")
        st.dataframe(trend_df, use_container_width=True, hide_index=True)

        if not driver_incs.empty:
            st.markdown("#### Associated Incident History")
            st.dataframe(driver_incs, use_container_width=True, hide_index=True)

    # ---------------------------------------------------------
    # 6. INCIDENT & BEHAVIOR LOG
    # ---------------------------------------------------------
    elif sub_nav == "⚠️ Incident & Behavior Log":
        incidents_df = load_local_incidents_log()
        st.session_state["incidents_log_df"] = incidents_df

        total_inc = len(incidents_df) if incidents_df is not None else 0
        crit_cnt = (
            len(incidents_df[incidents_df["Severity"].astype(str).str.upper().str.contains("CRITICAL")])
            if total_inc > 0
            else 0
        )
        sev_cnt = (
            len(incidents_df[incidents_df["Severity"].astype(str).str.upper().str.contains("SEVERE")])
            if total_inc > 0
            else 0
        )

        ik1, ik2, ik3 = st.columns(3)
        ik1.metric("Total Incidents Logged", total_inc)
        ik2.metric("Severe Incidents", sev_cnt)
        ik3.metric("Critical Incidents", crit_cnt)

        st.markdown("---")

        driver_opts, driver_label_map = get_prioritized_driver_dropdown(
            st.session_state.get("drivers_df"),
            st.session_state.get("current_roster"),
            active_only=False,
        )
        van_opts = get_fleet_van_options(st.session_state.get("fleet_df"))

        with st.expander("➕ Log New Driver Incident / Infraction", expanded=False):
            with st.form("new_incident_form", clear_on_submit=True):
                ic1, ic2, ic3 = st.columns(3)
                with ic1:
                    if driver_opts:
                        d_sel = st.selectbox("Driver Name", options=driver_opts)
                        inc_driver = driver_label_map.get(d_sel, d_sel)
                    else:
                        inc_driver = st.text_input("Driver Name")
                with ic2:
                    inc_sev = st.selectbox("Severity Level", options=INCIDENT_SEVERITIES)
                with ic3:
                    inc_cat = st.selectbox("Incident Category", options=INCIDENT_CATEGORIES)

                ic4, ic5 = st.columns([1, 2])
                with ic4:
                    inc_van = st.selectbox("Van Bumper (If Applicable)", options=van_opts)
                with ic5:
                    inc_detail = st.text_input(
                        "Infraction / Event Summary",
                        placeholder="e.g., Backed into mailbox on Elm St; reported immediately",
                    )

                inc_notes = st.text_area("Supervisor Notes / Coaching Action", height=80)

                if st.form_submit_button("💾 Save Incident Record", type="primary", use_container_width=True):
                    if not str(inc_driver).strip():
                        st.error("Driver Name is required.")
                    else:
                        updated_inc = save_driver_incident(
                            driver_name=inc_driver,
                            severity=inc_sev,
                            category=inc_cat,
                            infraction_detail=inc_detail,
                            van_bumper=inc_van,
                            logged_by=st.session_state.get("user_name", "Admin"),
                            notes=inc_notes,
                        )
                        st.session_state["incidents_log_df"] = updated_inc
                        log_dispatch_action(
                            f"Logged {inc_sev} incident for {inc_driver} ({inc_cat}).",
                            username=st.session_state.get("user_name"),
                        )
                        st.toast("Incident logged to Master Ledger!", icon="⚠️")
                        st.rerun()

        st.markdown("### 📋 Master Incident Ledger")
        if incidents_df is None or incidents_df.empty:
            st.info("No driver incidents recorded.")
            return

        inc_search = st.text_input(
            "🔍 Filter Incidents by Driver, Category, Severity, or Van",
            placeholder="Search incidents...",
            key="incident_search_input",
        ).strip().lower()

        disp_inc = incidents_df.copy()
        if inc_search:
            mask = disp_inc.apply(
                lambda r: inc_search in " ".join(r.astype(str).values).lower(), axis=1
            )
            disp_inc = disp_inc[mask]

        st.dataframe(disp_inc.iloc[::-1].reset_index(drop=True), use_container_width=True, hide_index=True)

        with st.expander("✏️ Edit or Delete an Incident Record", expanded=False):
            inc_labels = [
                f"Row {idx} | {row.get('Date', '')} — {row.get('Driver Name', '')} [{row.get('Category', '')}]"
                for idx, row in incidents_df.iterrows()
            ]
            sel_inc_lbl = st.selectbox(
                "Select Incident to Modify",
                options=list(reversed(inc_labels)),
                key="edit_incident_selector",
            )
            inc_idx = int(sel_inc_lbl.split("|")[0].replace("Row", "").strip())
            inc_row = incidents_df.loc[inc_idx]

            with st.form("edit_incident_form"):
                e1, e2, e3 = st.columns(3)
                with e1:
                    e_driver = st.text_input("Driver Name", value=str(inc_row.get("Driver Name", "")))
                with e2:
                    curr_s = str(inc_row.get("Severity", INCIDENT_SEVERITIES[0]))
                    s_idx = INCIDENT_SEVERITIES.index(curr_s) if curr_s in INCIDENT_SEVERITIES else 0
                    e_sev = st.selectbox("Severity Level", options=INCIDENT_SEVERITIES, index=s_idx)
                with e3:
                    curr_c = str(inc_row.get("Category", INCIDENT_CATEGORIES[0]))
                    c_idx = INCIDENT_CATEGORIES.index(curr_c) if curr_c in INCIDENT_CATEGORIES else 0
                    e_cat = st.selectbox("Category", options=INCIDENT_CATEGORIES, index=c_idx)

                e4, e5 = st.columns([1, 2])
                with e4:
                    curr_v = str(inc_row.get("Van Bumper", "N/A"))
                    if curr_v not in van_opts:
                        van_opts = [curr_v] + van_opts
                    e_van = st.selectbox("Van Bumper", options=van_opts, index=van_opts.index(curr_v))
                with e5:
                    e_detail = st.text_input(
                        "Infraction / Detail", value=str(inc_row.get("Infraction / Detail", ""))
                    )

                e_notes = st.text_area("Notes", value=str(inc_row.get("Notes", "")), height=80)

                b1, b2 = st.columns(2)
                with b1:
                    upd_inc_btn = st.form_submit_button(
                        "💾 Update Incident", type="primary", use_container_width=True
                    )
                with b2:
                    del_inc_btn = st.form_submit_button(
                        "🗑️ Delete Incident", type="secondary", use_container_width=True
                    )

                if upd_inc_btn:
                    updated_df = update_driver_incident(
                        row_idx=inc_idx,
                        driver_name=e_driver,
                        severity=e_sev,
                        category=e_cat,
                        infraction_detail=e_detail,
                        van_bumper=e_van,
                        logged_by=st.session_state.get("user_name", "Admin"),
                        notes=e_notes,
                    )
                    st.session_state["incidents_log_df"] = updated_df
                    st.toast("Incident updated!", icon="💾")
                    st.rerun()

                if del_inc_btn:
                    updated_df = delete_driver_incident(inc_idx)
                    st.session_state["incidents_log_df"] = updated_df
                    st.toast("Incident deleted.", icon="🗑️")
                    st.rerun()

    # ---------------------------------------------------------
    # 7. DISCORD RECOGNITION & PRIVATE SCORECARD PUSH
    # ---------------------------------------------------------
    elif sub_nav == "📣 Discord Recognition":
        if master_sc_df is None or master_sc_df.empty or "Week" not in master_sc_df.columns:
            st.info("Upload a weekly scorecard first to generate Top Driver announcements or push private scorecards.")
            return

        weeks = sorted(master_sc_df["Week"].dropna().unique().tolist(), reverse=True)
        c1, c2 = st.columns(2)
        with c1:
            rec_week = st.selectbox("Select Week", options=weeks, key="discord_rec_week")
        with c2:
            min_rec_pkgs = st.number_input(
                "Min Weekly Packages Delivered", min_value=0, max_value=2000, value=100, step=25
            )

        w_df = master_sc_df[master_sc_df["Week"] == rec_week].copy()

        # Public Top Drivers Announcement
        st.markdown("#### 🏆 Public Top Drivers Announcement")
        w_rec_df = w_df.copy()
        if "Recognition_Eligible" in w_rec_df.columns:
            w_rec_df = w_rec_df[w_rec_df["Recognition_Eligible"].fillna(True).astype(bool)]

        msg_preview = generate_discord_top_drivers(
            w_rec_df, week_str=str(rec_week), min_pkg_threshold=min_rec_pkgs
        )
        edited_msg = st.text_area("Discord Announcement Preview", value=msg_preview, height=240)

        default_wh = st.session_state.get("discord_1730_webhook_saved") or DISCORD_WEBHOOK_URL
        webhook_input = st.text_input(
            "Discord Webhook URL", value=default_wh, type="password"
        )
        if st.button("🚀 Publish Top Drivers to Discord", type="primary"):
            ok, status_msg = send_discord_webhook(webhook_input, edited_msg)
            if ok:
                st.toast(status_msg, icon="🏆")
            else:
                st.error(status_msg)

        st.markdown("---")

        # Private Weekly Scorecards Push (Private Threads in #my-scorecards)
        st.markdown("#### 🔒 Push Private Weekly Scorecards to Drivers (Batched)")
        st.caption(
            "Sends each active driver's individual coaching scorecard into their own private thread inside `#my-scorecards` in safe batches of 30. "
            "Existing threads are reused automatically, and drivers who already received this week's scorecard are skipped."
        )

        if not w_df.empty:
            with st.expander("Preview Sample Private Scorecard Message", expanded=False):
                sample_att_df = load_local_attendance_log()
                sample_inc_df = load_local_incidents_log()
                sample_msg = format_private_driver_scorecard_message(
                    w_df.iloc[0],
                    str(rec_week),
                    attendance_df=sample_att_df,
                    incidents_df=sample_inc_df,
                )
                st.code(sample_msg, language="markdown")

        env_token = os.environ.get("DISCORD_BOT_TOKEN", "")
        env_chan = os.environ.get("SCORECARDS_CHANNEL_ID", "")

        bc1, bc2 = st.columns(2)
        with bc1:
            bot_token_input = st.text_input(
                "Discord Bot Token",
                value=env_token,
                type="password",
                help="Reads automatically from the DISCORD_BOT_TOKEN Cloud Run environment variable.",
                key="sc_discord_bot_token",
            )
        with bc2:
            channel_id_input = st.text_input(
                "#my-scorecards Channel ID",
                value=env_chan,
                help="Reads automatically from the SCORECARDS_CHANNEL_ID Cloud Run environment variable.",
                key="sc_discord_channel_id",
            )

        BATCH_SIZE = 30
        sorted_w_df = w_df.sort_values(by="Driver Name").reset_index(drop=True)
        total_drivers = len(sorted_w_df)
        num_batches = (total_drivers + BATCH_SIZE - 1) // BATCH_SIZE if total_drivers > 0 else 0

        if num_batches > 0:
            batch_cols = st.columns(min(num_batches, 4))
            for b_idx in range(num_batches):
                start_i = b_idx * BATCH_SIZE
                end_i = min(start_i + BATCH_SIZE, total_drivers)
                batch_df = sorted_w_df.iloc[start_i:end_i]
                btn_label = f"🔒 Batch {b_idx + 1} ({start_i + 1}–{end_i})"

                with batch_cols[b_idx % len(batch_cols)]:
                    if st.button(
                        btn_label,
                        type="primary",
                        use_container_width=True,
                        key=f"push_private_sc_batch_{rec_week}_{b_idx}",
                    ):
                        drivers_df = st.session_state.get("drivers_df")
                        if drivers_df is None or drivers_df.empty:
                            drivers_df = load_local_drivers()
                            st.session_state["drivers_df"] = drivers_df

                        progress_bar = st.progress(0.0, text=f"Starting Batch {b_idx + 1}...")

                        def _update_prog(step, total, dname):
                            pct = step / max(total, 1)
                            progress_bar.progress(
                                pct,
                                text=f"Batch {b_idx + 1} — {step}/{total}: {dname}",
                            )

                        result = push_weekly_scorecards_to_discord(
                            week_df=batch_df,
                            drivers_df=drivers_df,
                            week_str=str(rec_week),
                            bot_token=bot_token_input,
                            channel_id=channel_id_input,
                            progress_callback=_update_prog,
                        )
                        progress_bar.empty()

                        if not result["ok"]:
                            st.error(result["error"])
                        else:
                            st.session_state["drivers_df"] = result["updated_drivers_df"]
                            st.success(
                                f"**Batch {b_idx + 1} complete!** Sent **{result['sent']}** private scorecard(s) "
                                f"for **{rec_week}** (created **{result['created_threads']}** new private thread(s))."
                            )
                            log_dispatch_action(
                                f"Pushed Batch {b_idx + 1} ({start_i + 1}–{end_i}): {result['sent']} private weekly scorecards ({rec_week}) to Discord threads.",
                                username=st.session_state.get("user_name"),
                            )
                            if result["skipped_no_id"]:
                                with st.expander(f"Skipped {len(result['skipped_no_id'])} driver(s) missing Discord ID"):
                                    st.write(", ".join(result["skipped_no_id"]))
                            if result["failed"]:
                                with st.expander(f"⚠️ {len(result['failed'])} error(s)"):
                                    for err in result["failed"]:
                                        st.error(err)
