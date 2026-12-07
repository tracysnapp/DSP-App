import io
import pandas as pd
import streamlit as st

from engine import (
    RESCUES_LOG_PATH,
    get_local_now,
    get_local_today,
    load_local_rescues_log,
    safe_save_dataframe,
)


def render_rescues_view(is_admin):
    st.title("🚑 Live Rescue & Sweep Dispatch Tracker")

    today = get_local_today()
    now_local = get_local_now()
    today_iso = today.strftime("%Y-%m-%d")
    now_time_str = now_local.strftime("%I:%M %p").lstrip("0")

    if "rescues_log_df" not in st.session_state or st.session_state["rescues_log_df"] is None:
        st.session_state["rescues_log_df"] = load_local_rescues_log()

    rescues_df = st.session_state["rescues_log_df"]
    roster_df = st.session_state.get("roster_df", pd.DataFrame())
    drivers_df = st.session_state.get("drivers_df", pd.DataFrame())

    # Build driver dropdown choices prioritizing today's active roster
    roster_drivers = (
        sorted(
            [
                str(d).strip()
                for d in roster_df["Driver"].dropna().unique()
                if str(d).strip()
            ]
        )
        if roster_df is not None and not roster_df.empty and "Driver" in roster_df.columns
        else []
    )
    all_active_drivers = (
        sorted(
            [
                str(d).strip()
                for d in drivers_df[drivers_df["Status"].astype(str).str.upper() == "ACTIVE"]["Driver Name"].dropna().unique()
                if str(d).strip()
            ]
        )
        if drivers_df is not None and not drivers_df.empty and "Driver Name" in drivers_df.columns
        else []
    )
    driver_choices = sorted(list(set(roster_drivers + all_active_drivers)))

    # Map driver -> route from today's active roster for quick autofill
    route_by_driver = {}
    if roster_df is not None and not roster_df.empty and "Driver" in roster_df.columns and "Route" in roster_df.columns:
        for _, r in roster_df.iterrows():
            dn = str(r.get("Driver", "")).strip()
            rt = str(r.get("Route", "")).strip()
            if dn and rt:
                route_by_driver[dn] = rt

    # --- Log New Rescue / Sweep Form ---
    with st.expander("➕ Log Rescue or Sweeper Assist", expanded=True):
        c1, c2, c3 = st.columns(3)
        with c1:
            r_date = st.date_input("Date", value=today, key="rescue_date_in")
            r_time = st.text_input("Dispatch Time", value=now_time_str, key="rescue_time_in")
            rescued_drv = st.selectbox(
                "Driver Being Rescued",
                options=[""] + driver_choices,
                key="rescued_drv_in",
            )
        with c2:
            default_rt = route_by_driver.get(rescued_drv, "")
            r_route = st.text_input("Route Code", value=default_rt, key="rescue_route_in")
            rescuer_drv = st.selectbox(
                "Rescuer / Sweeper Driver",
                options=[""] + driver_choices,
                key="rescuer_drv_in",
            )
            rescuer_type = st.selectbox(
                "Rescuer Role",
                options=["Route Driver (+5 pt Scorecard Bonus)", "Rostered Sweeper (No Bonus)"],
                key="rescuer_type_in",
            )
        with c3:
            r_stops = st.number_input(
                "Stops / Totes Taken", min_value=1, max_value=120, value=20, step=1, key="rescue_stops_in"
            )
            r_reason = st.selectbox(
                "Rescue Reason",
                options=[
                    "Behind on Route (Pace / Performance)",
                    "Heavy Route / High Stop Count",
                    "Vehicle Breakdown / Mechanical",
                    "Late Station Departure / Wave Delay",
                    "Medical / Emergency / Approved Early Off",
                ],
                key="rescue_reason_in",
            )
            penalize_default = "Behind on Route" in r_reason
            penalize_rescued = st.checkbox(
                "Apply -5 pt Scorecard Deduction to Rescued Driver",
                value=penalize_default,
                key="rescue_penalize_chk",
            )

        r_notes = st.text_input("Dispatcher Notes (Optional)", key="rescue_notes_in")

        if st.button("💾 Log Rescue Entry", type="primary"):
            if not rescued_drv or not rescuer_drv:
                st.warning("Both 'Driver Being Rescued' and 'Rescuer / Sweeper Driver' are required.")
            elif rescued_drv == rescuer_drv:
                st.warning("Rescued driver and rescuer cannot be the same person.")
            else:
                new_row = pd.DataFrame(
                    [
                        {
                            "Date": r_date.strftime("%Y-%m-%d"),
                            "Time": r_time.strip(),
                            "Route": r_route.strip(),
                            "Rescued Driver": rescued_drv,
                            "Rescuer Driver": rescuer_drv,
                            "Rescuer Type": rescuer_type,
                            "Stops Taken": int(r_stops),
                            "Reason": r_reason,
                            "Penalize Rescued": bool(penalize_rescued),
                            "Notes": r_notes.strip(),
                            "Logged By": st.session_state.get("current_user", "Ops Manager"),
                        }
                    ]
                )
                updated_rescues = pd.concat([rescues_df, new_row], ignore_index=True)
                if safe_save_dataframe(updated_rescues, RESCUES_LOG_PATH):
                    st.session_state["rescues_log_df"] = updated_rescues
                    st.success(f"Logged rescue: {rescuer_drv} assisted {rescued_drv} ({int(r_stops)} stops).")
                    st.rerun()
                else:
                    st.error("Failed to save rescue entry to disk/GCS.")

    st.divider()

    # --- Today's Summary Metrics ---
    if rescues_df is not None and not rescues_df.empty:
        today_rescues = rescues_df[rescues_df["Date"].astype(str).str.strip() == today_iso]
        m1, m2, m3 = st.columns(3)
        m1.metric("Today's Rescues", len(today_rescues))
        tot_stops_today = (
            int(pd.to_numeric(today_rescues["Stops Taken"], errors="coerce").fillna(0).sum())
            if not today_rescues.empty
            else 0
        )
        m2.metric("Stops Rescued Today", tot_stops_today)
        m3.metric("All-Time Logged Rescues", len(rescues_df))

        st.subheader("📋 Rescue & Sweep Ledger (Editable)")
        edited_rescues = st.data_editor(
            rescues_df,
            use_container_width=True,
            hide_index=True,
            num_rows="dynamic",
            key="rescues_ledger_editor",
        )

        b1, b2 = st.columns([2, 2])
        with b1:
            if st.button("💾 Save Edits / Deletions to Rescue Log", type="primary", use_container_width=True):
                if safe_save_dataframe(edited_rescues, RESCUES_LOG_PATH):
                    st.session_state["rescues_log_df"] = edited_rescues
                    st.success("Rescue log updated and persisted!")
                    st.rerun()
                else:
                    st.error("Failed to save changes to rescue log.")
        with b2:
            excel_buf = io.BytesIO()
            with pd.ExcelWriter(excel_buf, engine="openpyxl") as writer:
                rescues_df.to_excel(writer, index=False, sheet_name="Rescues Log")
            st.download_button(
                label="📥 Export Rescues Log (.xlsx)",
                data=excel_buf.getvalue(),
                file_name=f"rescues_log_{today_iso}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                use_container_width=True,
            )
    else:
        st.info("No rescue or sweep dispatches logged yet.")
