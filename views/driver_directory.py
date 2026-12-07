import io
import pandas as pd
import streamlit as st

from engine import (
    INCIDENTS_LOG_PATH,
    get_local_today,
    load_local_incidents_log,
    safe_save_dataframe,
)
from modules.fleet import process_driver_data


def render_driver_directory(is_admin, save_master_drivers_state):
    st.title("👥 Master Driver Directory & Incident Ledger")

    today = get_local_today()
    drivers_df = st.session_state.get("drivers_df", pd.DataFrame())
    clean_drivers = process_driver_data(drivers_df)

    tab_dir, tab_inc = st.tabs(
        ["📋 Master Driver Roster", "🚨 Safety & Incident Ledger"]
    )

    # =========================================================================
    # TAB 1: MASTER DRIVER ROSTER
    # =========================================================================
    with tab_dir:
        c1, c2, c3 = st.columns(3)
        active_cnt = int((clean_drivers["Status"] == "ACTIVE").sum()) if not clean_drivers.empty else 0
        inactive_cnt = int((clean_drivers["Status"] != "ACTIVE").sum()) if not clean_drivers.empty else 0
        c1.metric("Active Associates", active_cnt)
        c2.metric("Inactive / Offboarded", inactive_cnt)
        c3.metric("Total Directory Records", len(clean_drivers))

        with st.expander("➕ Add New Associate to Directory", expanded=False):
            ac1, ac2, ac3 = st.columns(3)
            with ac1:
                new_name = st.text_input("Full Name (Canonical First Last)", key="dir_new_name")
                new_tid = st.text_input("Transporter ID", key="dir_new_tid")
            with ac2:
                new_phone = st.text_input("Phone Number", key="dir_new_phone")
                new_role = st.selectbox(
                    "Role",
                    options=[
                        "Driver Associate",
                        "Lead Driver / Sweeper",
                        "Helper",
                        "Dispatcher",
                        "Operations Manager",
                    ],
                    key="dir_new_role",
                )
            with ac3:
                new_hire = st.date_input("Hire Date", value=today, key="dir_new_hire")
                new_pref = st.selectbox(
                    "Preferred Shifts",
                    options=["Any", "Front Half (Sun-Wed)", "Back Half (Wed-Sat)"],
                    key="dir_new_pref",
                )

            if st.button("Add Associate", type="primary"):
                if not new_name.strip():
                    st.warning("Driver Name is required.")
                else:
                    new_row = pd.DataFrame(
                        [
                            {
                                "Driver Name": new_name.strip(),
                                "Transporter ID": new_tid.strip().upper(),
                                "Phone Number": new_phone.strip(),
                                "Status": "ACTIVE",
                                "Role": new_role,
                                "Hire Date": new_hire.strftime("%Y-%m-%d"),
                                "Preferred Shifts": new_pref,
                                "Overall Score": 100.0,
                                "Standing": "Fantastic",
                            }
                        ]
                    )
                    updated_df = pd.concat([clean_drivers, new_row], ignore_index=True)
                    if save_master_drivers_state(updated_df):
                        st.success(f"Added {new_name.strip()} to Master Driver Directory!")
                        st.rerun()
                    else:
                        st.error("Failed to save Master Driver Directory.")

        filter_status = st.radio(
            "Filter Directory",
            options=["ACTIVE ONLY", "ALL ASSOCIATES", "INACTIVE ONLY"],
            horizontal=True,
        )
        view_df = clean_drivers.copy()
        if filter_status == "ACTIVE ONLY":
            view_df = view_df[view_df["Status"] == "ACTIVE"].reset_index(drop=True)
        elif filter_status == "INACTIVE ONLY":
            view_df = view_df[view_df["Status"] != "ACTIVE"].reset_index(drop=True)

        edited_drivers = st.data_editor(
            view_df,
            use_container_width=True,
            hide_index=True,
            num_rows="dynamic" if filter_status == "ALL ASSOCIATES" else "fixed",
            key="driver_dir_editor",
            column_config={
                "Driver Name": st.column_config.TextColumn("Driver Name", width="medium"),
                "Transporter ID": st.column_config.TextColumn("Transporter ID", width="small"),
                "Phone Number": st.column_config.TextColumn("Phone Number", width="medium"),
                "Status": st.column_config.SelectboxColumn(
                    "Status", options=["ACTIVE", "INACTIVE", "LEAVE"], width="small"
                ),
                "Role": st.column_config.SelectboxColumn(
                    "Role",
                    options=[
                        "Driver Associate",
                        "Lead Driver / Sweeper",
                        "Helper",
                        "Dispatcher",
                        "Operations Manager",
                    ],
                    width="medium",
                ),
                "Hire Date": st.column_config.TextColumn("Hire Date", width="small"),
                "Preferred Shifts": st.column_config.SelectboxColumn(
                    "Preferred Shifts",
                    options=["Any", "Front Half (Sun-Wed)", "Back Half (Wed-Sat)"],
                    width="medium",
                ),
                "Overall Score": st.column_config.NumberColumn(
                    "Overall Score", format="%.1f", width="small"
                ),
                "Standing": st.column_config.SelectboxColumn(
                    "Standing",
                    options=["Fantastic Plus", "Fantastic", "Great", "Fair", "Poor"],
                    width="small",
                ),
            },
        )

        col_s1, col_s2 = st.columns([2, 2])
        with col_s1:
            if st.button("💾 Save Directory Changes", type="primary", use_container_width=True):
                if filter_status == "ALL ASSOCIATES":
                    final_save_df = edited_drivers
                else:
                    # Merge edited subset back into full clean_drivers by Driver Name
                    base_df = clean_drivers.set_index("Driver Name")
                    sub_df = edited_drivers.set_index("Driver Name")
                    base_df.update(sub_df)
                    final_save_df = base_df.reset_index()

                if save_master_drivers_state(final_save_df):
                    st.success("Master Driver Directory saved!")
                    st.rerun()
                else:
                    st.error("Failed to save Master Driver Directory.")
        with col_s2:
            excel_buf = io.BytesIO()
            with pd.ExcelWriter(excel_buf, engine="openpyxl") as writer:
                clean_drivers.to_excel(writer, index=False, sheet_name="Drivers")
            st.download_button(
                label="📥 Export Driver Directory (.xlsx)",
                data=excel_buf.getvalue(),
                file_name=f"master_drivers_{today.strftime('%Y-%m-%d')}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                use_container_width=True,
            )

    # =========================================================================
    # TAB 2: SAFETY & INCIDENT LEDGER
    # =========================================================================
    with tab_inc:
        st.subheader("🚨 Safety, Vehicle Damage & Compliance Incident Log")
        incidents_df = load_local_incidents_log()

        driver_options = (
            sorted(clean_drivers["Driver Name"].dropna().unique().tolist())
            if not clean_drivers.empty
            else []
        )

        with st.expander("➕ Log New Incident", expanded=True):
            ic1, ic2, ic3 = st.columns(3)
            with ic1:
                inc_date = st.date_input("Incident Date", value=today, key="inc_date_in")
                inc_driver = st.selectbox("Driver Name", options=driver_options, key="inc_drv_in")
            with ic2:
                inc_type = st.selectbox(
                    "Incident Category",
                    options=[
                        "Van Damage / Backing",
                        "Netradyne Severe Violation (Red Light / Stop Sign)",
                        "Customer Property Damage",
                        "Traffic Citation / Collision",
                        "Tier Infraction / Policy Violation",
                        "Other",
                    ],
                    key="inc_type_in",
                )
                inc_sev = st.selectbox(
                    "Severity Tier (Scorecard Impact)",
                    options=[
                        "Minor (-3 pts | 7-day bonus hold)",
                        "Moderate (-6 pts | 14-day bonus hold)",
                        "Severe (-10 pts | 30-day bonus hold)",
                        "Critical (-15 pts | Permanent disqualification)",
                    ],
                    key="inc_sev_in",
                )
            with ic3:
                inc_van = st.text_input("Van Bumper # (Optional)", key="inc_van_in")
                inc_desc = st.text_area("Incident Details & Action Taken", height=80, key="inc_desc_in")

            if st.button("Save Incident Record", type="primary"):
                if not inc_driver:
                    st.warning("Select a driver.")
                else:
                    new_inc = pd.DataFrame(
                        [
                            {
                                "Date": inc_date.strftime("%Y-%m-%d"),
                                "Driver Name": inc_driver,
                                "Incident Type": inc_type,
                                "Severity": inc_sev,
                                "Van Bumper": inc_van.strip(),
                                "Description": inc_desc.strip(),
                                "Logged By": st.session_state.get("current_user", "Ops Manager"),
                            }
                        ]
                    )
                    combined_inc = pd.concat([incidents_df, new_inc], ignore_index=True)
                    if safe_save_dataframe(combined_inc, INCIDENTS_LOG_PATH):
                        st.success(f"Logged {inc_type} for {inc_driver}.")
                        st.rerun()
                    else:
                        st.error("Failed to save incident log.")

        if incidents_df is not None and not incidents_df.empty:
            st.dataframe(incidents_df, use_container_width=True, hide_index=True)
        else:
            st.info("No safety or compliance incidents logged.")
