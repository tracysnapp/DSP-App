import datetime
import io
import os
import pandas as pd
import streamlit as st
import streamlit.components.v1 as components

from engine import (
    ATTENDANCE_LOG_PATH,
    ROSTER_HISTORY_DIR,
    ROSTER_STATE_PATH,
    get_local_now,
    get_local_today,
    load_dataframe_auto,
    load_local_attendance_log,
    safe_save_dataframe,
)
from modules.fleet import (
    find_matching_phone,
    process_fleet_data,
    process_phone_data,
    resolve_canonical_driver_name,
)
from modules.roster import (
    calculate_ops_metrics,
    generate_printable_html,
    get_prioritized_reserve_drivers,
    get_scheduled_not_routed_summary,
    get_sorted_roster,
    run_auto_assignment,
    update_closing_checklist_assignments,
)


def _save_active_roster_and_snapshot(roster_df, prefix="roster"):
    """Persists active_roster.xlsx and writes a timestamped snapshot in roster_history/."""
    if roster_df is None or roster_df.empty:
        return False
    os.makedirs(ROSTER_HISTORY_DIR, exist_ok=True)
    ok_main = safe_save_dataframe(roster_df, ROSTER_STATE_PATH)
    now_local = get_local_now()
    date_prefix = now_local.strftime("%Y-%m-%d")
    time_suffix = now_local.strftime("%H%M")
    snap_path = os.path.join(ROSTER_HISTORY_DIR, f"{prefix}_{date_prefix}_{time_suffix}.xlsx")
    ok_snap = safe_save_dataframe(roster_df, snap_path)
    return ok_main and ok_snap


def render_dispatch_roster(is_admin, save_master_fleet_state, save_master_phones_state):
    st.title("📋 Daily Route Assignment & Dispatch Roster")

    local_now = get_local_now()
    today_date_obj = get_local_today()
    today_day_name = local_now.strftime("%a")
    today_str_iso = today_date_obj.strftime("%Y-%m-%d")

    uploaded_routes = st.file_uploader(
        "📂 Upload Today's Cortex Route Assignments (CSV or Excel)",
        type=["csv", "xlsx", "xls"],
        key="cortex_routes_uploader",
    )

    if uploaded_routes is not None:
        file_sig = f"{uploaded_routes.name}_{uploaded_routes.size}"
        if st.session_state.get("last_uploaded_cortex_sig") != file_sig:
            try:
                if uploaded_routes.name.lower().endswith(".csv"):
                    raw_routes_df = pd.read_csv(uploaded_routes)
                else:
                    raw_routes_df = pd.read_excel(uploaded_routes)

                st.session_state["raw_cortex_routes_df"] = raw_routes_df
                st.session_state["last_uploaded_cortex_sig"] = file_sig
                st.toast(f"Loaded {len(raw_routes_df)} routes from {uploaded_routes.name}", icon="📥")
            except Exception as e:
                st.error(f"Error reading Cortex file: {e}")

    raw_routes_df = st.session_state.get("raw_cortex_routes_df", None)

    col_act1, col_act2, col_act3 = st.columns([2, 2, 2])
    with col_act1:
        run_assign_clicked = st.button(
            "⚡ Auto-Assign Vans & Build Roster",
            type="primary",
            use_container_width=True,
            disabled=(raw_routes_df is None or raw_routes_df.empty),
        )
    with col_act2:
        add_sweeper_clicked = st.button(
            "🧹 Add Sweeper Row",
            use_container_width=True,
            disabled=(
                st.session_state.get("roster_df") is None
                or st.session_state["roster_df"].empty
            ),
        )
    with col_act3:
        save_roster_clicked = st.button(
            "💾 Save Active Roster & Snapshot",
            use_container_width=True,
            disabled=(
                st.session_state.get("roster_df") is None
                or st.session_state["roster_df"].empty
            ),
        )

    if run_assign_clicked and raw_routes_df is not None and not raw_routes_df.empty:
        vans_df = st.session_state.get("vans_df", pd.DataFrame())
        phones_df = st.session_state.get("phones_df", pd.DataFrame())
        drivers_df = st.session_state.get("drivers_df", pd.DataFrame())

        assigned_df = run_auto_assignment(
            raw_routes_df,
            vans_df,
            phones_df=phones_df,
            drivers_df=drivers_df,
        )
        assigned_df = get_sorted_roster(assigned_df)
        st.session_state["roster_df"] = assigned_df
        update_closing_checklist_assignments(assigned_df, st.session_state)

        if _save_active_roster_and_snapshot(assigned_df, prefix="roster"):
            st.success(f"Auto-assigned {len(assigned_df)} routes and saved snapshot!")
        else:
            st.warning("Roster generated in session, but disk/GCS backup failed.")

    if add_sweeper_clicked and st.session_state.get("roster_df") is not None:
        curr_df = st.session_state["roster_df"].copy()
        existing_sweepers = curr_df[curr_df["Route"].astype(str).str.startswith("S-")]
        next_idx = len(existing_sweepers) + 1
        new_sweeper = pd.DataFrame(
            [
                {
                    "Route": f"S-{next_idx}",
                    "Req Size": "M",
                    "Van Bumper": "UNASSIGNED",
                    "Sel Size": "N/A",
                    "Driver": "",
                    "Helper": "",
                    "Wave": "",
                    "Pad": "Pad A",
                    "Departure": "",
                    "Phone ID": "",
                    "Phone Number": "",
                    "Show Time": "",
                    "Shift End": "",
                    "Remarks": "",
                }
            ]
        )
        updated_df = pd.concat([curr_df, new_sweeper], ignore_index=True)
        st.session_state["roster_df"] = updated_df
        update_closing_checklist_assignments(updated_df, st.session_state)
        st.rerun()

    if save_roster_clicked and st.session_state.get("roster_df") is not None:
        curr_df = st.session_state["roster_df"].copy()
        update_closing_checklist_assignments(curr_df, st.session_state)
        if _save_active_roster_and_snapshot(curr_df, prefix="roster"):
            st.toast("Active roster and snapshot saved!", icon="✅")
        else:
            st.error("Failed to save active roster to disk/GCS.")

    # --- Morning Attendance & Unrouted Check ---
    schedule_df = st.session_state.get("schedule_df", pd.DataFrame())
    master_drivers_df = st.session_state.get("drivers_df", pd.DataFrame())
    roster_df = st.session_state.get("roster_df", None)

    routed_names = []
    if roster_df is not None and not roster_df.empty:
        if "Driver" in roster_df.columns:
            routed_names.extend(roster_df["Driver"].dropna().tolist())
        if "Helper" in roster_df.columns:
            routed_names.extend(roster_df["Helper"].dropna().tolist())
    elif raw_routes_df is not None and not raw_routes_df.empty:
        d_col = next(
            (c for c in raw_routes_df.columns if "driver" in c.lower() and "name" in c.lower()),
            None,
        )
        t_col = next((c for c in raw_routes_df.columns if "transporter" in c.lower()), None)
        if d_col:
            for _, r in raw_routes_df.iterrows():
                raw_n = str(r.get(d_col, "")).strip()
                raw_t = str(r.get(t_col, "")).strip() if t_col else ""
                if raw_n:
                    routed_names.append(
                        resolve_canonical_driver_name(raw_n, master_drivers_df, transporter_id=raw_t)
                    )

    if schedule_df is not None and not schedule_df.empty and routed_names:
        unrouted_df, routed_unscheduled = get_scheduled_not_routed_summary(
            schedule_df,
            routed_names,
            master_drivers_df=master_drivers_df,
            day_of_week=today_day_name,
        )

        with st.expander(
            f"🌅 Morning Attendance & Unrouted Check ({today_day_name}) — {len(unrouted_df)} Unrouted | {len(routed_unscheduled)} Unscheduled",
            expanded=(len(unrouted_df) > 0),
        ):
            if not unrouted_df.empty:
                st.dataframe(unrouted_df, use_container_width=True, hide_index=True)

                st.markdown("**⚡ Quick-Log Morning Attendance Infraction**")
                c_att1, c_att2, c_att3, c_att4 = st.columns([2, 2, 3, 1.5])
                with c_att1:
                    sel_att_driver = st.selectbox(
                        "Driver",
                        options=unrouted_df["Driver Name"].tolist(),
                        key="morning_att_driver",
                    )
                with c_att2:
                    sel_att_type = st.selectbox(
                        "Infraction Type",
                        options=[
                            "Call-Out (Same Day)",
                            "No-Call No-Show (NCNS)",
                            "Late Arrival (> 15 mins)",
                            "Excused / Route Cut",
                        ],
                        key="morning_att_type",
                    )
                with c_att3:
                    att_notes = st.text_input(
                        "Notes",
                        value=f"Morning check ({today_day_name})",
                        key="morning_att_notes",
                    )
                with c_att4:
                    st.write("")
                    st.write("")
                    if st.button("Log Infraction", key="btn_morning_log_att", use_container_width=True):
                        att_df = load_local_attendance_log()
                        new_entry = pd.DataFrame(
                            [
                                {
                                    "Date": today_str_iso,
                                    "Driver Name": sel_att_driver,
                                    "Infraction Type": sel_att_type,
                                    "Notes": att_notes,
                                    "Logged By": st.session_state.get("current_user", "Ops Manager"),
                                }
                            ]
                        )
                        updated_att = pd.concat([att_df, new_entry], ignore_index=True)
                        if safe_save_dataframe(updated_att, ATTENDANCE_LOG_PATH):
                            st.success(f"Logged {sel_att_type} for {sel_att_driver}.")
                        else:
                            st.error("Failed to save attendance log.")
            else:
                st.info("All scheduled Drivers, Sweepers, and Helpers are accounted for on today's routes.")

            if routed_unscheduled:
                st.warning(
                    f"**Routed but NOT on today's {today_day_name} schedule:** "
                    + ", ".join(routed_unscheduled)
                )

    if roster_df is None or roster_df.empty:
        st.info("Upload today's Cortex Route Assignments CSV/Excel and click **Auto-Assign Vans & Build Roster** to begin.")
        return

    # --- Operational KPIs ---
    vans_df = st.session_state.get("vans_df", pd.DataFrame())
    metrics = calculate_ops_metrics(roster_df, vans_df)
    if metrics:
        m1, m2, m3, m4, m5, m6 = st.columns(6)
        m1.metric("Total Routes", metrics.get("total_routes", 0))
        m2.metric("Active Fleet (UP)", metrics.get("active_fleet", 0))
        m3.metric("Grounded (DOWN)", metrics.get("grounded_fleet", 0))
        m4.metric("Van Fallbacks", metrics.get("fallback_count", 0))
        m5.metric("Unassigned Vans", metrics.get("unassigned_count", 0))
        m6.metric("Sweepers", metrics.get("sweeper_count", 0))

    st.divider()

    # --- Interactive Dispatch Roster Editor ---
    st.subheader("📝 Interactive Dispatch & Launch Roster")

    fleet_clean = process_fleet_data(vans_df)
    up_vans = (
        fleet_clean[fleet_clean["Status"] == "UP"]["Van Bumper"].tolist()
        if not fleet_clean.empty
        else []
    )
    van_options = ["UNASSIGNED"] + sorted(list(set(up_vans + roster_df["Van Bumper"].dropna().tolist())))

    reserve_options = get_prioritized_reserve_drivers(
        roster_df, schedule_df, master_drivers_df, day_of_week=today_day_name
    )
    all_driver_names = sorted(
        list(
            set(
                [""]
                + roster_df["Driver"].dropna().tolist()
                + [name for _, name in reserve_options]
            )
        )
    )

    edited_roster = st.data_editor(
        roster_df,
        use_container_width=True,
        hide_index=True,
        num_rows="dynamic",
        key="dispatch_roster_editor",
        column_config={
            "Route": st.column_config.TextColumn("Route", width="small"),
            "Req Size": st.column_config.SelectboxColumn(
                "Req Size", options=["XL", "L", "M", "ORE", "Nursery 1", "Nursery 2", "Nursery 3"], width="small"
            ),
            "Van Bumper": st.column_config.SelectboxColumn(
                "Van Bumper", options=van_options, width="small"
            ),
            "Sel Size": st.column_config.TextColumn("Sel Size", width="small"),
            "Driver": st.column_config.SelectboxColumn(
                "Driver", options=all_driver_names, width="medium"
            ),
            "Helper": st.column_config.SelectboxColumn(
                "Helper", options=all_driver_names, width="medium"
            ),
            "Wave": st.column_config.TextColumn("Wave", width="small"),
            "Pad": st.column_config.SelectboxColumn(
                "Pad", options=["Pad A", "Pad B"], width="small"
            ),
            "Departure": st.column_config.TextColumn("Departure", width="small"),
            "Phone ID": st.column_config.TextColumn("Phone ID", width="small"),
            "Phone Number": st.column_config.TextColumn("Phone Number", width="medium"),
            "Show Time": st.column_config.TextColumn("Show Time", width="small"),
            "Shift End": st.column_config.TextColumn("Shift End", width="small"),
            "Remarks": st.column_config.TextColumn("Remarks", width="large"),
        },
    )

    # Auto-sync Phone ID, Phone Number, and Sel Size if Van Bumper changed in the editor
    if not edited_roster.equals(roster_df):
        phones_df = st.session_state.get("phones_df", pd.DataFrame())
        p_clean = process_phone_data(phones_df)
        active_p = (
            p_clean[~p_clean["status_clean"].isin(["INACTIVE", "RETIRED", "DELETED"])]
            if not p_clean.empty and "status_clean" in p_clean.columns
            else p_clean
        )
        phone_map = (
            dict(zip(active_p["device_clean"], active_p["number_clean"]))
            if not active_p.empty
            else {}
        )
        van_size_map = (
            dict(zip(fleet_clean["Van Bumper"], fleet_clean["Size Bracket"]))
            if not fleet_clean.empty
            else {}
        )

        synced_df = edited_roster.copy()
        for idx, row in synced_df.iterrows():
            old_van = str(roster_df.at[idx, "Van Bumper"]).strip() if idx in roster_df.index else ""
            new_van = str(row.get("Van Bumper", "")).strip()
            if new_van != old_van:
                if new_van and new_van != "UNASSIGNED":
                    pid, pnum = find_matching_phone(new_van, phone_map)
                    synced_df.at[idx, "Phone ID"] = pid
                    synced_df.at[idx, "Phone Number"] = pnum
                    synced_df.at[idx, "Sel Size"] = van_size_map.get(new_van, row.get("Sel Size", "M"))
                else:
                    synced_df.at[idx, "Phone ID"] = ""
                    synced_df.at[idx, "Phone Number"] = ""
                    synced_df.at[idx, "Sel Size"] = "N/A"

        st.session_state["roster_df"] = synced_df
        update_closing_checklist_assignments(synced_df, st.session_state)
        safe_save_dataframe(synced_df, ROSTER_STATE_PATH)
        st.rerun()

    st.divider()

    # --- Quick Call-Out Swap & Ground Van Utility ---
    with st.expander("🔄 Quick Call-Out Swap / Ground Van Tool", expanded=False):
        sc1, sc2, sc3 = st.columns([2, 2, 2])
        with sc1:
            route_choices = roster_df["Route"].tolist()
            swap_route = st.selectbox("Select Route to Modify", options=route_choices, key="swap_route_sel")
        with sc2:
            reserve_labels = ["(No Driver Change)"] + [lbl for lbl, _ in reserve_options]
            reserve_lookup = {lbl: name for lbl, name in reserve_options}
            chosen_reserve_lbl = st.selectbox(
                "Replacement Driver (Prioritized Reserves)",
                options=reserve_labels,
                key="swap_driver_sel",
            )
        with sc3:
            ground_current_van = st.checkbox(
                "Mark Current Van DOWN in Master Fleet & Assign Spare",
                value=False,
                key="swap_ground_van_chk",
            )

        if st.button("Apply Swap / Grounding", type="primary", key="btn_apply_swap"):
            work_df = st.session_state["roster_df"].copy()
            r_idx = work_df[work_df["Route"] == swap_route].index
            if not r_idx.empty:
                idx0 = r_idx[0]
                if chosen_reserve_lbl != "(No Driver Change)":
                    new_drv = reserve_lookup[chosen_reserve_lbl]
                    old_drv = work_df.at[idx0, "Driver"]
                    work_df.at[idx0, "Driver"] = new_drv
                    rem = str(work_df.at[idx0, "Remarks"]).strip()
                    note = f"SWAP: {new_drv} replaced {old_drv}"
                    work_df.at[idx0, "Remarks"] = f"{rem} | {note}".strip(" |")

                if ground_current_van:
                    bad_van = str(work_df.at[idx0, "Van Bumper"]).strip()
                    if bad_van and bad_van != "UNASSIGNED" and not vans_df.empty:
                        bumper_col = next(
                            (c for c in vans_df.columns if str(c).strip().lower() in ["bumper #", "bumper", "vehiclename", "van bumper"]),
                            vans_df.columns[0],
                        )
                        status_col = next(
                            (c for c in vans_df.columns if str(c).strip().lower() in ["status", "status_clean"]),
                            None,
                        )
                        if status_col:
                            vans_df.loc[
                                vans_df[bumper_col].astype(str).str.strip() == bad_van,
                                status_col,
                            ] = "DOWN"
                            save_master_fleet_state(vans_df)

                    used_vans = set(work_df["Van Bumper"].astype(str).str.strip().tolist())
                    spares = [v for v in up_vans if v not in used_vans and v != bad_van]
                    if spares:
                        spare_van = spares[0]
                        phones_df = st.session_state.get("phones_df", pd.DataFrame())
                        p_clean = process_phone_data(phones_df)
                        phone_map = (
                            dict(zip(p_clean["device_clean"], p_clean["number_clean"]))
                            if not p_clean.empty
                            else {}
                        )
                        pid, pnum = find_matching_phone(spare_van, phone_map)
                        work_df.at[idx0, "Van Bumper"] = spare_van
                        work_df.at[idx0, "Phone ID"] = pid
                        work_df.at[idx0, "Phone Number"] = pnum
                    else:
                        work_df.at[idx0, "Van Bumper"] = "UNASSIGNED"
                        work_df.at[idx0, "Phone ID"] = ""
                        work_df.at[idx0, "Phone Number"] = ""

                st.session_state["roster_df"] = work_df
                update_closing_checklist_assignments(work_df, st.session_state)
                _save_active_roster_and_snapshot(work_df, prefix="roster")
                st.success(f"Updated route {swap_route}!")
                st.rerun()

    st.divider()

    # --- Export & Print Roster ---
    st.subheader("🖨️ Export & Print Dispatch Roster")
    exp1, exp2 = st.columns(2)
    with exp1:
        excel_buf = io.BytesIO()
        with pd.ExcelWriter(excel_buf, engine="openpyxl") as writer:
            roster_df.to_excel(writer, index=False, sheet_name="Dispatch Roster")
        st.download_button(
            label="📥 Download Dispatch Roster (.xlsx)",
            data=excel_buf.getvalue(),
            file_name=f"dispatch_roster_{today_str_iso}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            use_container_width=True,
        )
    with exp2:
        show_print_preview = st.toggle("👁️ Show Printable Roster Preview", value=False)

    if show_print_preview:
        html_str = generate_printable_html(roster_df)
        components.html(html_str, height=650, scrolling=True)
