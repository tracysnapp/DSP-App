import io
import pandas as pd
import streamlit as st

from engine import get_local_today
from modules.fleet import (
    process_fleet_data,
    process_phone_data,
    sync_live_roster_phones,
)


def render_fleet_phones_view(is_admin, save_master_fleet_state, save_master_phones_state):
    st.title("🚐 Fleet & Company Phone Asset Manager")

    today_iso = get_local_today().strftime("%Y-%m-%d")
    vans_df = st.session_state.get("vans_df", pd.DataFrame())
    phones_df = st.session_state.get("phones_df", pd.DataFrame())

    tab_fleet, tab_phones = st.tabs(
        ["🚐 Master Van Fleet", "📱 Company Phones & Devices"]
    )

    # =========================================================================
    # TAB 1: MASTER VAN FLEET
    # =========================================================================
    with tab_fleet:
        clean_vans = process_fleet_data(vans_df)

        up_cnt = int((clean_vans["Status"] == "UP").sum()) if not clean_vans.empty else 0
        down_cnt = int((clean_vans["Status"] == "DOWN").sum()) if not clean_vans.empty else 0
        xl_cnt = int((clean_vans["Size Bracket"] == "XL").sum()) if not clean_vans.empty else 0
        l_cnt = int((clean_vans["Size Bracket"] == "L").sum()) if not clean_vans.empty else 0
        m_cnt = int((clean_vans["Size Bracket"] == "M").sum()) if not clean_vans.empty else 0

        k1, k2, k3, k4, k5 = st.columns(5)
        k1.metric("Operational (UP)", up_cnt)
        k2.metric("Grounded (DOWN)", down_cnt)
        k3.metric("XL Vans", xl_cnt)
        k4.metric("Large (L) Vans", l_cnt)
        k5.metric("Medium (M) Vans", m_cnt)

        with st.expander("➕ Add New Van to Fleet", expanded=False):
            vc1, vc2, vc3, vc4 = st.columns(4)
            with vc1:
                new_bumper = st.text_input("Van Bumper #", key="flt_new_bumper")
            with vc2:
                new_vin = st.text_input("VIN", key="flt_new_vin")
            with vc3:
                new_size = st.selectbox("Size Bracket", options=["XL", "L", "M"], key="flt_new_size")
            with vc4:
                new_status = st.selectbox("Status", options=["UP", "DOWN"], key="flt_new_status")

            new_remarks = st.text_input("Remarks / Maintenance Notes", key="flt_new_remarks")
            if st.button("Add Van", type="primary"):
                if not new_bumper.strip():
                    st.warning("Van Bumper # is required.")
                else:
                    new_van_row = pd.DataFrame(
                        [
                            {
                                "Van Bumper": new_bumper.strip(),
                                "VIN": new_vin.strip().upper() or new_bumper.strip(),
                                "Size Bracket": new_size,
                                "Status": new_status,
                                "Last Driven": "",
                                "Remarks": new_remarks.strip(),
                            }
                        ]
                    )
                    updated_vans = pd.concat([clean_vans, new_van_row], ignore_index=True)
                    if save_master_fleet_state(updated_vans):
                        st.success(f"Added Van {new_bumper.strip()}!")
                        st.rerun()
                    else:
                        st.error("Failed to save Master Fleet.")

        edited_vans = st.data_editor(
            clean_vans,
            use_container_width=True,
            hide_index=True,
            num_rows="dynamic",
            key="fleet_manager_editor",
            column_config={
                "Van Bumper": st.column_config.TextColumn("Van Bumper", width="small"),
                "VIN": st.column_config.TextColumn("VIN", width="medium"),
                "Size Bracket": st.column_config.SelectboxColumn(
                    "Size Bracket", options=["XL", "L", "M"], width="small"
                ),
                "Status": st.column_config.SelectboxColumn(
                    "Status", options=["UP", "DOWN"], width="small"
                ),
                "Last Driven": st.column_config.TextColumn("Last Driven", width="small"),
                "Remarks": st.column_config.TextColumn("Remarks", width="large"),
            },
        )

        f1, f2 = st.columns([2, 2])
        with f1:
            if st.button("💾 Save Master Fleet Changes", type="primary", use_container_width=True):
                if save_master_fleet_state(edited_vans):
                    st.success("Master Fleet saved!")
                    st.rerun()
                else:
                    st.error("Failed to save Master Fleet.")
        with f2:
            excel_buf = io.BytesIO()
            with pd.ExcelWriter(excel_buf, engine="openpyxl") as writer:
                clean_vans.to_excel(writer, index=False, sheet_name="Master Fleet")
            st.download_button(
                label="📥 Export Master Fleet (.xlsx)",
                data=excel_buf.getvalue(),
                file_name=f"master_fleet_{today_iso}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                use_container_width=True,
            )

    # =========================================================================
    # TAB 2: COMPANY PHONES & DEVICES
    # =========================================================================
    with tab_phones:
        clean_phones = process_phone_data(phones_df)
        display_phones = pd.DataFrame(
            {
                "Device Name": clean_phones["device_clean"] if not clean_phones.empty else [],
                "Phone Number": clean_phones["number_clean"] if not clean_phones.empty else [],
                "Status": clean_phones["status_clean"] if not clean_phones.empty else [],
            }
        )

        # Map assigned van & driver from today's active roster so dispatchers can see live phone assignments
        roster_df = st.session_state.get("roster_df", pd.DataFrame())
        assigned_van_map = {}
        assigned_drv_map = {}
        if roster_df is not None and not roster_df.empty and "Phone ID" in roster_df.columns:
            for _, r in roster_df.iterrows():
                pid = str(r.get("Phone ID", "")).strip()
                if pid:
                    assigned_van_map[pid] = str(r.get("Van Bumper", "")).strip()
                    assigned_drv_map[pid] = str(r.get("Driver", "")).strip()

        display_phones["Assigned Van"] = display_phones["Device Name"].map(assigned_van_map).fillna("")
        display_phones["Assigned Driver"] = display_phones["Device Name"].map(assigned_drv_map).fillna("")

        edited_phones = st.data_editor(
            display_phones,
            use_container_width=True,
            hide_index=True,
            num_rows="dynamic",
            key="phones_manager_editor",
            column_config={
                "Device Name": st.column_config.TextColumn("Device / Van #", width="small"),
                "Phone Number": st.column_config.TextColumn("Phone Number", width="medium"),
                "Status": st.column_config.SelectboxColumn(
                    "Status", options=["ACTIVE", "SPARE", "DAMAGED", "RETIRED"], width="small"
                ),
                "Assigned Van": st.column_config.TextColumn("Assigned Van (Today)", disabled=True, width="small"),
                "Assigned Driver": st.column_config.TextColumn("Assigned Driver (Today)", disabled=True, width="medium"),
            },
        )

        p1, p2 = st.columns([2, 2])
        with p1:
            if st.button("💾 Save Phone Directory & Sync Active Roster", type="primary", use_container_width=True):
                save_phones_df = edited_phones[["Device Name", "Phone Number", "Status"]].copy()
                if save_master_phones_state(save_phones_df):
                    if roster_df is not None and not roster_df.empty:
                        st.session_state["roster_df"] = sync_live_roster_phones(
                            roster_df, save_phones_df
                        )
                    st.success("Master Phone Directory saved and synced with active roster!")
                    st.rerun()
                else:
                    st.error("Failed to save Master Phone Directory.")
        with p2:
            excel_buf = io.BytesIO()
            with pd.ExcelWriter(excel_buf, engine="openpyxl") as writer:
                display_phones.to_excel(writer, index=False, sheet_name="Master Phones")
            st.download_button(
                label="📥 Export Phone Directory (.xlsx)",
                data=excel_buf.getvalue(),
                file_name=f"master_phones_{today_iso}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                use_container_width=True,
            )
