import pandas as pd
import streamlit as st
from engine import (
    MASTER_FLEET_PATH,
    get_van_last_driven_dict,
    log_dispatch_action,
)

from .common import (
    get_active_routed_names,
    get_fleet_cols,
    get_today_schedule_df,
)
from .cortex_import import render_cortex_import_section
from .live_actions import render_live_actions_expander
from .morning_check import render_scheduled_not_routed_alert
from .roster_editor import render_roster_editor_and_print, render_wave_pads_expander


def render_dispatch_roster_tab(cortex_file, update_live_roster_fn):
    st.subheader("Daily Route Assignment & Roster")

    fleet = st.session_state.get("fleet_df")
    phones = st.session_state.get("phones_df")
    drivers_df = st.session_state.get("drivers_df")
    active_user = st.session_state.get("user_name", "Dispatcher")

    last_driven_map = get_van_last_driven_dict()
    today_sch_df, curr_week_key = get_today_schedule_df()

    if fleet is None:
        st.warning(
            f"No local `{MASTER_FLEET_PATH}` file found in your project folder."
        )
        return

    status_col_fleet = next(
        (
            c
            for c in fleet.columns
            if str(c).strip().lower() in ["status", "status_clean"]
        ),
        None,
    )
    if status_col_fleet:
        active_mask = (
            fleet[status_col_fleet]
            .astype(str)
            .str.strip()
            .str.upper()
            .isin(["UP", "ACTIVE", "OPERATIONAL", "WORKABLE", "AVAILABLE"])
        )
        active_fleet_df = fleet[active_mask].copy()
    else:
        active_fleet_df = fleet.copy()

    active_count = len(active_fleet_df)
    van_name_col, _, _ = get_fleet_cols(active_fleet_df)
    has_active_roster = (
        "current_roster" in st.session_state
        and st.session_state["current_roster"] is not None
        and not st.session_state["current_roster"].empty
    )

    if has_active_roster:
        _, r_col2, r_col3 = st.columns([3, 1, 1])
        with r_col2:
            if st.button("💾 Save Updates", type="primary", use_container_width=True):
                update_live_roster_fn(
                    st.session_state["current_roster"],
                    toast_msg="Roster and snapshot saved to Cloud Storage!",
                )
                log_dispatch_action(
                    "Manually saved active roster updates and GCS snapshot.",
                    username=active_user,
                )
                st.rerun()

        with r_col3:
            if st.button(
                "⚠️ Reset Today's Roster", type="secondary", use_container_width=True
            ):
                st.session_state["current_roster"] = pd.DataFrame()
                st.session_state["closing_df"] = pd.DataFrame()
                log_dispatch_action(
                    "Reset today's active roster and closing checklist.",
                    username=active_user,
                )
                st.toast("Cleared active roster and closing checklist!", icon="🧹")
                st.rerun()

    if not (cortex_file or has_active_roster):
        if today_sch_df is not None and not today_sch_df.empty:
            render_scheduled_not_routed_alert(
                today_sch_df, [], drivers_df, curr_week_key, active_user
            )
        st.info(
            "Upload today's Cortex route export in the sidebar to run"
            " auto-assignments or load a historical roster."
        )
        return

    cortex_drivers = []
    if cortex_file:
        cortex_drivers = render_cortex_import_section(
            cortex_file=cortex_file,
            fleet=fleet,
            active_fleet_df=active_fleet_df,
            van_name_col=van_name_col,
            active_count=active_count,
            phones=phones,
            drivers_df=drivers_df,
            last_driven_map=last_driven_map,
            active_user=active_user,
            update_live_roster_fn=update_live_roster_fn,
        )

    effective_routed_names = (
        get_active_routed_names() if has_active_roster else cortex_drivers
    )
    if effective_routed_names:
        render_scheduled_not_routed_alert(
            today_sch_df,
            effective_routed_names,
            drivers_df,
            curr_week_key,
            active_user,
        )

    if has_active_roster:
        st.markdown("---")
        render_live_actions_expander(
            fleet=fleet,
            active_fleet_df=active_fleet_df,
            phones=phones,
            drivers_df=drivers_df,
            today_sch_df=today_sch_df,
            last_driven_map=last_driven_map,
            active_user=active_user,
            update_live_roster_fn=update_live_roster_fn,
        )
        render_wave_pads_expander(
            active_user=active_user,
            update_live_roster_fn=update_live_roster_fn,
        )
        render_roster_editor_and_print(phones=phones)
