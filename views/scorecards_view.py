import io
import pandas as pd
import streamlit as st

from engine import (
    SCORECARDS_PATH,
    get_local_today,
    load_dataframe_auto,
    load_local_webhook_url,
    save_local_webhook_url,
)
from modules.fleet import normalize_person_name
from modules.schedule import generate_discord_top_drivers, send_discord_webhook
from modules.scorecards import (
    append_to_master_scorecards_ledger,
    calculate_unified_scorecard,
    get_all_time_leaderboard,
    get_driver_historical_trend,
)


def render_scorecards_view(is_admin, save_master_drivers_state):
    st.title("🏆 Driver Scorecards, DQI Analytics & Career Leaderboard")

    today_iso = get_local_today().strftime("%Y-%m-%d")

    if "master_scorecards_df" not in st.session_state or st.session_state["master_scorecards_df"] is None:
        st.session_state["master_scorecards_df"] = load_dataframe_auto(SCORECARDS_PATH)

    master_sc_df = st.session_state["master_scorecards_df"]
    drivers_df = st.session_state.get("drivers_df", pd.DataFrame())

    tab_upload, tab_alltime, tab_profile = st.tabs(
        [
            "📤 Weekly Scorecard Builder & Recognition",
            "🏅 All-Time Career Leaderboard",
            "🔎 Individual Driver Analytics",
        ]
    )

    # =========================================================================
    # TAB 1: WEEKLY SCORECARD BUILDER & RECOGNITION
    # =========================================================================
    with tab_upload:
        st.subheader("📂 Multi-File Weekly Scorecard Ingestion")
        st.caption(
            "Upload Amazon's Primary Overview Scorecard (mandatory) plus optional CDF, Concessions, RTS, and DVIC logs. "
            "Automatically factors in Safety Incidents and Rescues."
        )

        u1, u2 = st.columns(2)
        with u1:
            f_overview = st.file_uploader(
                "1️⃣ Primary Overview Scorecard (Mandatory)",
                type=["csv", "xlsx", "xls"],
                key="sc_overview_up",
            )
            f_cdf = st.file_uploader(
                "2️⃣ Customer Delivery Feedback (CDF) Log (Optional)",
                type=["csv", "xlsx", "xls"],
                key="sc_cdf_up",
            )
            f_conc = st.file_uploader(
                "3️⃣ Delivery Concessions / DNRs Log (Optional)",
                type=["csv", "xlsx", "xls"],
                key="sc_conc_up",
            )
        with u2:
            f_rts = st.file_uploader(
                "4️⃣ Quality RTS Log (Optional)",
                type=["csv", "xlsx", "xls"],
                key="sc_rts_up",
            )
            f_dvic = st.file_uploader(
                "5️⃣ DVIC Pre-Trip Audit Log (Optional)",
                type=["csv", "xlsx", "xls"],
                key="sc_dvic_up",
            )

        if st.button(
            "⚡ Calculate Unified Weekly Scorecard",
            type="primary",
            disabled=(f_overview is None),
        ):
            try:
                computed_df = calculate_unified_scorecard(
                    f_overview,
                    cdf_file=f_cdf,
                    concessions_file=f_conc,
                    rts_file=f_rts,
                    dvic_file=f_dvic,
                )
                st.session_state["latest_weekly_scorecard_df"] = computed_df
                st.success(f"Computed unified scores for {len(computed_df)} associates!")
            except Exception as e:
                st.error(f"Scorecard calculation failed: {e}")

        latest_sc = st.session_state.get("latest_weekly_scorecard_df", pd.DataFrame())
        if latest_sc is not None and not latest_sc.empty:
            # Sort with FICO and Packages Delivered as tiebreakers
            sorted_weekly = latest_sc.sort_values(
                by=["Unified_Composite_Score", "FICO", "Packages Delivered"],
                ascending=[False, False, False],
            ).reset_index(drop=True)

            st.dataframe(sorted_weekly, use_container_width=True, hide_index=True)

            act1, act2 = st.columns(2)
            with act1:
                if st.button(
                    "💾 Save to Career Ledger & Sync Master Driver Scores",
                    type="primary",
                    use_container_width=True,
                ):
                    updated_ledger = append_to_master_scorecards_ledger(sorted_weekly)
                    st.session_state["master_scorecards_df"] = updated_ledger

                    # Update Overall Score & Standing in Master Driver Directory
                    if drivers_df is not None and not drivers_df.empty and "Driver Name" in drivers_df.columns:
                        score_map = {}
                        standing_map = {}
                        for _, r in sorted_weekly.iterrows():
                            dn_norm = normalize_person_name(r.get("Driver Name", ""))
                            if dn_norm:
                                score_map[dn_norm] = float(r.get("Unified_Composite_Score", 100.0))
                                standing_map[dn_norm] = str(r.get("Overall Standing", "Fantastic")).strip()

                        upd_drivers = drivers_df.copy()
                        for idx, dr in upd_drivers.iterrows():
                            dn_norm = normalize_person_name(dr.get("Driver Name", ""))
                            if dn_norm in score_map:
                                upd_drivers.at[idx, "Overall Score"] = score_map[dn_norm]
                                upd_drivers.at[idx, "Standing"] = standing_map[dn_norm]

                        save_master_drivers_state(upd_drivers)

                    st.success("Saved weekly scorecard to Career Ledger & synced Master Driver Directory!")

            with act2:
                excel_buf = io.BytesIO()
                with pd.ExcelWriter(excel_buf, engine="openpyxl") as writer:
                    sorted_weekly.to_excel(writer, index=False, sheet_name="Weekly Scorecard")
                st.download_button(
                    label="📥 Export Weekly Scorecard (.xlsx)",
                    data=excel_buf.getvalue(),
                    file_name=f"unified_scorecard_{today_iso}.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    use_container_width=True,
                )

            # Discord Top Driver Recognition
            with st.expander("📣 Publish Top Driver Recognition to Discord", expanded=False):
                week_lbl = (
                    str(sorted_weekly["Week"].iloc[0])
                    if "Week" in sorted_weekly.columns and not sorted_weekly.empty
                    else today_iso
                )
                eligible_only = sorted_weekly[
                    sorted_weekly["Recognition_Eligible"].fillna(True).astype(bool)
                ]
                discord_top_msg = generate_discord_top_drivers(
                    eligible_only, week_str=week_lbl, min_pkg_threshold=100
                )
                st.text_area("Discord Recognition Preview", value=discord_top_msg, height=220)
                saved_webhook = load_local_webhook_url()
                if st.button("🚀 Send Recognition to Discord", key="btn_send_top_discord"):
                    ok, msg = send_discord_webhook(saved_webhook, discord_top_msg)
                    if ok:
                        st.success(msg)
                    else:
                        st.error(msg)

    # =========================================================================
    # TAB 2: ALL-TIME CAREER LEADERBOARD
    # =========================================================================
    with tab_alltime:
        st.subheader("🏅 All-Time Career Rankings (Minimum 1,000 Lifetime Deliveries)")
        active_only_chk = st.checkbox(
            "Show Active Associates Only", value=True, key="alltime_active_only_chk"
        )

        leaderboard_df = get_all_time_leaderboard(
            master_sc_df,
            min_lifetime_deliveries=1000,
            active_drivers_only=active_only_chk,
            drivers_df=drivers_df,
        )

        if leaderboard_df is not None and not leaderboard_df.empty:
            st.dataframe(leaderboard_df, use_container_width=True, hide_index=True)

            excel_buf = io.BytesIO()
            with pd.ExcelWriter(excel_buf, engine="openpyxl") as writer:
                leaderboard_df.to_excel(writer, index=False, sheet_name="All-Time Leaderboard")
            st.download_button(
                label="📥 Export Career Leaderboard (.xlsx)",
                data=excel_buf.getvalue(),
                file_name=f"all_time_leaderboard_{today_iso}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        else:
            st.info("No historical scorecard records found yet. Upload and save a weekly scorecard in Tab 1.")

    # =========================================================================
    # TAB 3: INDIVIDUAL DRIVER ANALYTICS
    # =========================================================================
    with tab_profile:
        st.subheader("🔎 Individual Driver Performance & Incident History")
        if master_sc_df is not None and not master_sc_df.empty and "Driver Name" in master_sc_df.columns:
            driver_list = sorted(master_sc_df["Driver Name"].dropna().unique().tolist())
            sel_driver = st.selectbox("Select Associate", options=driver_list, key="prof_drv_sel")

            if sel_driver:
                hist_df, summary, inc_df = get_driver_historical_trend(master_sc_df, sel_driver)
                if summary:
                    p1, p2, p3, p4, p5 = st.columns(5)
                    p1.metric("Weeks Tracked", summary["weeks_tracked"])
                    p2.metric(
                        "Latest DQI Score",
                        f"{summary['recent_score']}",
                        delta=f"{summary['trend_delta']:+.2f}",
                    )
                    p3.metric("Career Avg DQI", f"{summary['avg_dqi']}")
                    p4.metric("Lifetime Packages", f"{summary['lifetime_packages']:,}")
                    p5.metric("Logged Incidents", summary["incident_count"])

                    if not hist_df.empty and "Week" in hist_df.columns:
                        score_col = (
                            "Unified_Composite_Score"
                            if "Unified_Composite_Score" in hist_df.columns
                            else "Overall Score"
                        )
                        chart_df = hist_df[["Week", score_col]].set_index("Week")
                        st.line_chart(chart_df)

                    st.markdown("**Weekly Scorecard History**")
                    st.dataframe(hist_df, use_container_width=True, hide_index=True)

                    if inc_df is not None and not inc_df.empty:
                        st.markdown("**Safety & Compliance Incidents on Record**")
                        st.dataframe(inc_df, use_container_width=True, hide_index=True)
        else:
            st.info("No career scorecard history available yet.")
