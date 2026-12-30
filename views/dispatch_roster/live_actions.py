import pandas as pd
import streamlit as st
from engine import (
    get_local_today,
    log_dispatch_action,
    save_driver_attendance,
)
from modules.constants import INFRACTION_TYPES
from modules.fleet import find_matching_phone
from modules.roster import condense_service_type

from .common import (
    format_van_with_recency_and_size,
    get_active_phone_map,
    get_fleet_cols,
    get_smart_backfill_options,
)


def _get_used_phone_ids(roster_df: pd.DataFrame, exclude_idx=None) -> set:
    """Returns a set of Phone IDs currently assigned on the roster (optionally excluding one row)."""
    if roster_df is None or roster_df.empty or "Phone ID" not in roster_df.columns:
        return set()
    df = roster_df.drop(index=exclude_idx) if exclude_idx is not None and exclude_idx in roster_df.index else roster_df
    return {
        str(p).strip()
        for p in df["Phone ID"].dropna().tolist()
        if str(p).strip() and str(p).strip().lower() not in ["nan", "none", "null"]
    }


def _lookup_van_size_and_phone(van_bumper, fleet_df, phone_map, used_phone_ids=None):
    if str(van_bumper).strip() in ["", "UNASSIGNED", "NO VANS AVAILABLE"]:
        return "N/A", "", ""
    fleet_name_col, st_size_col, _ = get_fleet_cols(fleet_df)
    van_matches = (
        fleet_df[
            fleet_df[fleet_name_col].astype(str).str.strip()
            == str(van_bumper).strip()
        ]
        if fleet_df is not None and not fleet_df.empty
        else pd.DataFrame()
    )
    sel_st = (
        str(van_matches.iloc[0].get(st_size_col, "M")).strip()
        if (not van_matches.empty and st_size_col)
        else "M"
    )
    pid, pnum = find_matching_phone(van_bumper, phone_map)
    pid_str = str(pid).strip() if pid else ""
    if pid_str and used_phone_ids and pid_str in used_phone_ids:
        return sel_st, "", ""
    return sel_st, pid_str, str(pnum) if pid_str else ""


def render_live_actions_expander(
    fleet,
    active_fleet_df,
    phones,
    drivers_df,
    today_sch_df,
    last_driven_map,
    active_user,
    update_live_roster_fn,
):
    with st.expander(
        "🛠️ Live Dispatch Actions (Smart Backfill / Reassign Van / Add Sweeper"
        " / Remove Driver/Route)",
        expanded=True,
    ):
        col_sw1, col_sw2, col_sw3, col_sw4 = st.columns(4)
        roster_df = st.session_state["current_roster"].copy().reset_index(drop=True)
        phone_map = get_active_phone_map(phones)

        driver_option_map = {}
        assigned_driver_options = []
        for idx, row in roster_df.iterrows():
            drv = str(row.get("Driver", "")).strip()
            rt = str(row.get("Route", "")).strip()
            bmp = str(row.get("Van Bumper", "")).strip()
            van_lbl = format_van_with_recency_and_size(
                bmp, active_fleet_df, last_driven_map
            )
            display_label = f"[{idx}] {drv} (Route: {rt} | Van: {van_lbl})"
            assigned_driver_options.append(display_label)
            driver_option_map[display_label] = idx

        used_vans = roster_df["Van Bumper"].astype(str).str.strip().tolist()
        van_name_col_act, _, _ = get_fleet_cols(active_fleet_df)
        active_van_names = (
            active_fleet_df[van_name_col_act].astype(str).str.strip().tolist()
            if not active_fleet_df.empty
            else []
        )
        unassigned_vans = [v for v in active_van_names if v not in used_vans]
        van_label_map = {
            v: format_van_with_recency_and_size(v, active_fleet_df, last_driven_map)
            for v in unassigned_vans
        }

        smart_backfill_pool = get_smart_backfill_options(
            roster_df, today_sch_df, drivers_df
        )

        # --- Column 1: Smart Backfill Swap ---
        with col_sw1:
            st.markdown("#### 🔄 Smart Backfill Swap")
            if assigned_driver_options:
                driver_sel = st.selectbox(
                    "Assigned Driver to Replace",
                    options=assigned_driver_options,
                    key="rep_d1",
                )
                reserve_labels = [p[0] for p in smart_backfill_pool] + [
                    "Other (Type Manual Name)"
                ]
                selected_res_label = st.selectbox(
                    "Ranked Backfill (Sweepers → On-Call → Off ≤3d)",
                    options=reserve_labels,
                    key="res_prio_sel",
                )

                if selected_res_label == "Other (Type Manual Name)":
                    chosen_reserve = st.text_input(
                        "Type Driver Name", key="manual_res_name"
                    ).strip()
                else:
                    chosen_reserve = next(
                        (
                            p[1]
                            for p in smart_backfill_pool
                            if p[0] == selected_res_label
                        ),
                        "",
                    )

                log_dropout_reason = st.selectbox(
                    "Replaced Driver Reason (Optional Log)",
                    options=["No Attendance Log (Swap Only)"] + INFRACTION_TYPES,
                    key="swap_att_reason",
                )

                if st.button("Confirm Driver Swap", type="primary"):
                    if chosen_reserve:
                        target_idx = driver_option_map[driver_sel]
                        old_driver = str(roster_df.at[target_idx, "Driver"]).strip()
                        roster_df.at[target_idx, "Driver"] = chosen_reserve

                        if (
                            log_dropout_reason != "No Attendance Log (Swap Only)"
                            and old_driver
                            and old_driver.upper() != "UNASSIGNED"
                        ):
                            updated_att = save_driver_attendance(
                                driver_name=old_driver,
                                infraction_type=log_dropout_reason,
                                logged_by=active_user,
                                notes=(
                                    f"Replaced by {chosen_reserve} on Route"
                                    f" {roster_df.at[target_idx, 'Route']}"
                                ),
                            )
                            st.session_state["attendance_log_df"] = updated_att

                        log_dispatch_action(
                            f"Swapped driver '{old_driver}' with '{chosen_reserve}' on row"
                            f" index {target_idx} ({log_dropout_reason}).",
                            username=active_user,
                        )
                        update_live_roster_fn(
                            roster_df,
                            toast_msg=f"Replaced {old_driver} with {chosen_reserve}!",
                        )
                        st.rerun()
                    else:
                        st.warning("Please select or type a reserve driver name.")
            else:
                st.info("No drivers available.")

        # --- Column 2: Reassign Van ---
        with col_sw2:
            st.markdown("#### 🚐 Reassign Van")
            if assigned_driver_options and unassigned_vans:
                van_target_sel = st.selectbox(
                    "Select Route / Driver",
                    options=assigned_driver_options,
                    key="sw_v1",
                )
                new_van_sel = st.selectbox(
                    "Select Unassigned Van",
                    options=unassigned_vans,
                    format_func=lambda x: van_label_map.get(x, x),
                    key="sw_v2",
                )

                if st.button("Confirm Van Reassignment"):
                    target_idx = driver_option_map[van_target_sel]
                    old_van = roster_df.at[target_idx, "Van Bumper"]
                    used_phone_ids = _get_used_phone_ids(roster_df, exclude_idx=target_idx)
                    sel_st, pid, pnum = _lookup_van_size_and_phone(
                        new_van_sel, fleet, phone_map, used_phone_ids=used_phone_ids
                    )

                    roster_df.at[target_idx, "Van Bumper"] = str(new_van_sel)
                    roster_df.at[target_idx, "Sel Size"] = str(sel_st)
                    roster_df.at[target_idx, "Phone ID"] = pid
                    roster_df.at[target_idx, "Phone Number"] = pnum

                    log_dispatch_action(
                        f"Reassigned route from Van #{old_van} to Van #{new_van_sel}.",
                        username=active_user,
                    )
                    update_live_roster_fn(
                        roster_df,
                        toast_msg=(
                            f"Reassigned route from Van #{old_van} to Van #{new_van_sel}!"
                        ),
                    )
                    st.rerun()
            elif not unassigned_vans:
                st.info("No unassigned active ('UP') vans available in fleet.")

        # --- Column 3: Add Sweeper ---
        with col_sw3:
            st.markdown("#### 🧹 Add Sweeper")
            swp_labels = (
                ["Unassigned Sweeper"]
                + [p[0] for p in smart_backfill_pool]
                + ["Other (Type Manual Name)"]
            )
            swp_sel = st.selectbox(
                "Select Sweeper Driver",
                options=swp_labels,
                key="swp_driver_sel",
            )
            if swp_sel == "Other (Type Manual Name)":
                sweeper_driver = st.text_input(
                    "Sweeper Driver Name", value="", key="swp_name"
                ).strip()
            elif swp_sel == "Unassigned Sweeper":
                sweeper_driver = "Unassigned Sweeper"
            else:
                sweeper_driver = next(
                    (p[1] for p in smart_backfill_pool if p[0] == swp_sel),
                    "Unassigned Sweeper",
                )

            if unassigned_vans:
                selected_swp_van = st.selectbox(
                    "Assign Unassigned Van",
                    options=unassigned_vans,
                    format_func=lambda x: van_label_map.get(x, x),
                    key="swp_van",
                )

                if st.button("Add Sweeper to Roster"):
                    used_phone_ids = _get_used_phone_ids(roster_df)
                    sel_st, pid, pnum = _lookup_van_size_and_phone(
                        selected_swp_van, fleet, phone_map, used_phone_ids=used_phone_ids
                    )
                    sw_count = (
                        len(
                            [
                                r
                                for r in roster_df["Route"]
                                if str(r).upper().startswith("S-")
                                or "SWEEPER" in str(r).upper()
                            ]
                        )
                        + 1
                    )
                    new_row = {
                        "Route": f"S-{sw_count}",
                        "Req Size": "N/A",
                        "Van Bumper": str(selected_swp_van),
                        "Sel Size": str(sel_st),
                        "Driver": str(sweeper_driver or "Unassigned Sweeper"),
                        "Helper": "",
                        "Wave": "",
                        "Pad": "",
                        "Departure": "",
                        "Phone ID": pid,
                        "Phone Number": pnum,
                        "Show Time": "",
                        "Shift End": "",
                        "Remarks": "",
                    }
                    updated_roster = pd.concat(
                        [roster_df, pd.DataFrame([new_row])], ignore_index=True
                    )
                    log_dispatch_action(
                        f"Added Sweeper '{sweeper_driver}' in Van #{selected_swp_van}.",
                        username=active_user,
                    )
                    update_live_roster_fn(
                        updated_roster,
                        toast_msg=(
                            f"Added Sweeper {sweeper_driver} in Van #{selected_swp_van}!"
                        ),
                    )
                    st.rerun()
            else:
                st.warning(
                    "No unassigned active ('UP') vans available in fleet tracker."
                )

        # --- Column 4: Remove Driver / Route ---
        with col_sw4:
            st.markdown("#### ❌ Remove Driver / Route")
            if assigned_driver_options:
                remove_target_sel = st.selectbox(
                    "Select Route / Driver to Remove",
                    options=assigned_driver_options,
                    key="rem_d_sel",
                )
                remove_action_mode = st.radio(
                    "Action Type",
                    options=[
                        "Remove Driver Only (Mark Unassigned)",
                        "Drop Route Completely",
                    ],
                    key="rem_mode_rad",
                )

                if st.button("Confirm Removal", type="primary"):
                    target_idx = driver_option_map[remove_target_sel]
                    target_route = roster_df.at[target_idx, "Route"]
                    target_driver = roster_df.at[target_idx, "Driver"]

                    if remove_action_mode == "Remove Driver Only (Mark Unassigned)":
                        roster_df.at[target_idx, "Driver"] = "UNASSIGNED"
                        log_dispatch_action(
                            f"Removed driver '{target_driver}' from Route {target_route}"
                            " (Set to UNASSIGNED).",
                            username=active_user,
                        )
                        update_live_roster_fn(
                            roster_df,
                            toast_msg=(
                                f"Removed {target_driver} from Route {target_route}!"
                            ),
                        )
                    else:
                        roster_df = roster_df.drop(index=target_idx).reset_index(
                            drop=True
                        )
                        log_dispatch_action(
                            f"Dropped Route {target_route} (Driver: {target_driver})"
                            " completely from active roster.",
                            username=active_user,
                        )
                        update_live_roster_fn(
                            roster_df,
                            toast_msg=f"Dropped Route {target_route} completely!",
                        )
                    st.rerun()
            else:
                st.info("No active routes to remove.")

        st.markdown("---")
        st.markdown("#### ➕ Add Extra Route / Late Route Assignment")
        st.caption(
            "Manually append late Cortex routes or Extra Route Offers (EROs)"
            " directly to active roster."
        )

        ex_col1, ex_col2, ex_col3, ex_col4 = st.columns(4)
        extra_route_code = ex_col1.text_input(
            "Route Code*", placeholder="e.g. CX102 or ERO-1", key="ext_rt_code"
        )
        extra_req_size = ex_col2.selectbox(
            "Required Size*",
            options=[
                "Standard Parcel - Medium",
                "Standard Parcel - Large",
                "Standard Parcel - Extra Large",
                "On-Road Experience",
                "Nursery 1",
                "Nursery 2",
            ],
            index=0,
            key="ext_rt_size",
        )
        extra_dep_time = ex_col3.text_input(
            "Departure Time*",
            value="10:00 AM",
            placeholder="e.g. 10:15 AM",
            key="ext_rt_dep",
        )

        extra_res_labels = [p[0] for p in smart_backfill_pool] + [
            "Unassigned / Open",
            "Other (Type Manual Name)",
        ]
        extra_driver_sel = ex_col4.selectbox(
            "Assigned Driver", options=extra_res_labels, key="ext_drv_sel"
        )

        ex_col5, ex_col6, ex_col7 = st.columns([1, 1, 2])
        if extra_driver_sel == "Other (Type Manual Name)":
            final_extra_driver = ex_col5.text_input(
                "Type Driver Name", key="ext_manual_drv"
            ).strip()
        elif extra_driver_sel == "Unassigned / Open":
            final_extra_driver = "UNASSIGNED"
        else:
            final_extra_driver = next(
                (p[1] for p in smart_backfill_pool if p[0] == extra_driver_sel),
                "",
            )

        extra_helper = ex_col6.text_input(
            "Assigned Helper (Optional)", value="", key="ext_hlp_name"
        )

        if unassigned_vans:
            van_options_ext = ["AUTO-MATCH BEST FIT"] + unassigned_vans
            extra_van_sel = ex_col7.selectbox(
                "Assign Van*",
                options=van_options_ext,
                format_func=lambda x: (
                    van_label_map.get(x, x)
                    if x != "AUTO-MATCH BEST FIT"
                    else "AUTO-MATCH BEST FIT"
                ),
                key="ext_van_sel",
            )
        else:
            extra_van_sel = "NO VANS AVAILABLE"
            ex_col7.warning("No active unassigned vans!")

        if st.button("➕ Append Extra Route to Roster", type="primary"):
            if not extra_route_code.strip():
                st.warning("Please enter a valid Route Code.")
            else:
                short_req = condense_service_type(extra_req_size)
                if extra_van_sel == "AUTO-MATCH BEST FIT" and unassigned_vans:
                    chosen_van = unassigned_vans[0]
                elif extra_van_sel in unassigned_vans:
                    chosen_van = extra_van_sel
                else:
                    chosen_van = "UNASSIGNED"

                used_phone_ids = _get_used_phone_ids(roster_df)
                sel_st, pid, pnum = _lookup_van_size_and_phone(
                    chosen_van, fleet, phone_map, used_phone_ids=used_phone_ids
                )

                try:
                    dep_dt = pd.to_datetime(
                        extra_dep_time.strip(), format="mixed", errors="coerce"
                    )
                    if pd.isna(dep_dt):
                        dep_dt = pd.to_datetime(
                            f"{get_local_today().strftime('%Y-%m-%d')}"
                            f" {extra_dep_time.strip()}"
                        )
                    wave_dt = dep_dt - pd.Timedelta(minutes=20)
                    show_dt = wave_dt - pd.Timedelta(minutes=30)
                    end_dt = show_dt + pd.Timedelta(hours=10)

                    dep_str = dep_dt.strftime("%I:%M %p").lstrip("0")
                    wave_str = wave_dt.strftime("%I:%M %p").lstrip("0")
                    show_str = show_dt.strftime("%I:%M %p").lstrip("0")
                    end_str = end_dt.strftime("%I:%M %p").lstrip("0")
                except Exception:
                    dep_str = extra_dep_time.strip()
                    wave_str, show_str, end_str = "N/A", "N/A", "N/A"

                new_extra_row = {
                    "Route": str(extra_route_code.strip()),
                    "Req Size": str(short_req),
                    "Van Bumper": str(chosen_van),
                    "Sel Size": str(sel_st),
                    "Driver": str(final_extra_driver),
                    "Helper": str(extra_helper.strip()),
                    "Wave": str(wave_str),
                    "Pad": "Pad A",
                    "Departure": str(dep_str),
                    "Phone ID": pid,
                    "Phone Number": pnum,
                    "Show Time": str(show_str),
                    "Shift End": str(end_str),
                    "Remarks": "EXTRA ROUTE / LATE ROUTE",
                }
                updated_roster = pd.concat(
                    [roster_df, pd.DataFrame([new_extra_row])], ignore_index=True
                )
                log_dispatch_action(
                    "Appended Extra Route Offer"
                    f" '{extra_route_code.strip()}' (Driver:"
                    f" {final_extra_driver}, Van: {chosen_van}).",
                    username=active_user,
                )
                update_live_roster_fn(
                    updated_roster,
                    toast_msg=f"Appended Extra Route '{extra_route_code.strip()}'!",
                )
                st.rerun()
