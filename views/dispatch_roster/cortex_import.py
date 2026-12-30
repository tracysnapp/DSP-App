import pandas as pd
import streamlit as st
from engine import (
    MASTER_DRIVERS_PATH,
    get_local_today,
    load_local_drivers,
    log_dispatch_action,
    safe_save_dataframe,
)
from modules.fleet import process_driver_data, resolve_canonical_driver_name
from modules.roster import run_auto_assignment
from modules.utils import is_driver_in_directory

from .common import format_van_with_recency_and_size


def render_cortex_import_section(
    cortex_file,
    fleet,
    active_fleet_df,
    van_name_col,
    active_count,
    phones,
    drivers_df,
    last_driven_map,
    active_user,
    update_live_roster_fn,
) -> list:
    """Renders Cortex export ingestion, new driver detection, priority vans, and auto-assign. Returns cortex_drivers."""
    cortex_drivers = []
    prio_vans_selected = []

    routes_df = (
        pd.read_excel(cortex_file)
        if cortex_file.name.endswith((".xlsx", ".xls"))
        else pd.read_csv(cortex_file)
    )

    driver_col = next(
        (
            c
            for c in routes_df.columns
            if "driver" in str(c).lower() and "name" in str(c).lower()
        ),
        None,
    )
    transporter_col = next(
        (c for c in routes_df.columns if "transporter" in str(c).lower()),
        None,
    )
    if driver_col:
        seen_cortex = set()
        for _, r in routes_df.iterrows():
            raw_d = str(r.get(driver_col, "")).strip()
            raw_t = (
                str(r.get(transporter_col, "")).strip()
                if transporter_col
                else ""
            )
            if (
                raw_d
                and raw_d.lower() not in ["nan", "none", "null", "unassigned"]
            ):
                canon_d = resolve_canonical_driver_name(
                    raw_d, drivers_df, transporter_id=raw_t
                )
                if canon_d not in seen_cortex:
                    seen_cortex.add(canon_d)
                    cortex_drivers.append(canon_d)

    if cortex_drivers and drivers_df is not None and not drivers_df.empty:
        known_drivers = list(
            drivers_df["Driver Name"].dropna().astype(str).str.strip().unique()
        )
        new_drivers = [
            d for d in cortex_drivers if not is_driver_in_directory(d, known_drivers)
        ]

        if new_drivers:
            st.info(
                f"💡 **New Driver Associate(s) Detected in Cortex Export:**"
                f" {', '.join(new_drivers)}"
            )
            if st.button(
                "➕ Append New Driver(s) to Master Directory", type="secondary"
            ):
                today_iso = get_local_today().strftime("%Y-%m-%d")
                new_rows = [
                    {
                        "Driver Name": nd,
                        "Transporter ID": "",
                        "Phone Number": "",
                        "Status": "ACTIVE",
                        "Role": "Driver Associate",
                        "Hire Date": today_iso,
                        "Preferred Shifts": "Any / Flexible",
                        "Overall Score": 100.0,
                        "Standing": "Fantastic",
                    }
                    for nd in new_drivers
                ]
                updated_drivers = pd.concat(
                    [drivers_df, pd.DataFrame(new_rows)], ignore_index=True
                )
                cleaned_upd = process_driver_data(updated_drivers)
                if safe_save_dataframe(cleaned_upd, MASTER_DRIVERS_PATH):
                    st.session_state["drivers_df"] = cleaned_upd
                    load_local_drivers.clear()
                    log_dispatch_action(
                        f"Added new drivers {new_drivers} to Master Directory from Cortex.",
                        username=active_user,
                    )
                    st.success(
                        f"Added {len(new_drivers)} driver(s) to Master Directory!"
                    )
                    st.rerun()
                else:
                    st.error("Failed to save new driver(s) to storage.")

    c1, c2 = st.columns(2)
    c1.metric("Today's Cortex Routes", len(routes_df))
    c2.metric("Active Vans (Status: UP)", active_count)

    with st.expander(
        "⭐ Priority Van Pre-Assignments (Force Vans on Road / Rotate Stale Fleet)",
        expanded=False,
    ):
        st.caption(
            "Vans are automatically tracked by their last driven date from"
            " historical snapshots. Select vans that MUST be prioritized or"
            " use the auto-select button below to rotate vehicles sitting over a week."
        )

        active_van_bumpers = (
            active_fleet_df[van_name_col].astype(str).str.strip().tolist()
            if not active_fleet_df.empty
            else []
        )

        stale_vans_list = []
        today_date = get_local_today()
        for v in active_van_bumpers:
            if v not in last_driven_map:
                stale_vans_list.append(v)
            else:
                d_ago = (today_date - last_driven_map[v]).days
                if d_ago >= 7:
                    stale_vans_list.append(v)

        if stale_vans_list:
            st.warning(
                f"⚠️ **Stale Fleet Alert:** Found **{len(stale_vans_list)}** active"
                f" operational van(s) that haven't been driven in 7+ days or have no"
                f" recorded history: **{', '.join(stale_vans_list)}**. Use the"
                " button below to quickly queue them for rotation!"
            )

        if st.button(
            f"⚡ Auto-Select Stale Vans (Sitting > 7 Days: {len(stale_vans_list)} Found)",
            type="secondary",
        ):
            st.session_state["priority_vans_multiselect"] = stale_vans_list
            st.rerun()

        van_display_map = {
            v: format_van_with_recency_and_size(v, active_fleet_df, last_driven_map)
            for v in active_van_bumpers
        }

        prio_vans_selected = st.multiselect(
            "Priority Vans for Today's Auto-Assignment",
            options=active_van_bumpers,
            format_func=lambda x: van_display_map.get(x, x),
            key="priority_vans_multiselect",
        )

    if st.button("🚀 Run Auto-Assignment Engine", type="primary"):
        if prio_vans_selected:
            prio_fleet_df = active_fleet_df.copy()
            if "priority_rank" not in prio_fleet_df.columns:
                prio_fleet_df["priority_rank"] = 10
            prio_fleet_df.loc[
                prio_fleet_df[van_name_col]
                .astype(str)
                .str.strip()
                .isin(prio_vans_selected),
                "priority_rank",
            ] = 1
            results_df = run_auto_assignment(
                routes_df, prio_fleet_df, phones, drivers_df=drivers_df
            )
        else:
            results_df = run_auto_assignment(
                routes_df, fleet, phones, drivers_df=drivers_df
            )

        if "Remarks" in results_df.columns:
            results_df["Remarks"] = results_df["Remarks"].replace(
                ["EXACT", "EXACT MATCH"], ""
            )

        if "closing_df" in st.session_state:
            del st.session_state["closing_df"]

        log_dispatch_action(
            f"Executed auto-assignment engine for {len(results_df)} routes."
            f" Priority vans: {prio_vans_selected}",
            username=active_user,
        )
        update_live_roster_fn(
            results_df, toast_msg="Auto-assignment engine complete!"
        )
        st.rerun()

    return cortex_drivers
