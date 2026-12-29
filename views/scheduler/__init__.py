import streamlit as st
from engine import load_local_drivers
from views.scheduler.common import (
    build_constraints_lookup,
    cached_load_scheduler_metadata,
    get_30day_attendance_penalties,
    get_current_amazon_week_info,
    get_saved_1730_webhook,
)
from views.scheduler.standing_rules import render_standing_rules_tab
from views.scheduler.weekly_grid import render_weekly_grid_tab

__all__ = ["render_scheduler_tab", "get_current_amazon_week_info"]


def render_scheduler_tab():
    st.subheader("📅 Weekly Shift Scheduler, Standing Rules & PTO")

    sub_nav = st.segmented_control(
        "Scheduling Section",
        options=["📆 Weekly Shift Builder", "🏖️ Long-Range PTO & Standing Schedules"],
        default="📆 Weekly Shift Builder",
        label_visibility="collapsed",
        key="scheduler_sub_nav",
    ) or "📆 Weekly Shift Builder"

    drivers_df = st.session_state.get("drivers_df")
    if drivers_df is None or drivers_df.empty:
        drivers_df = load_local_drivers()
        st.session_state["drivers_df"] = drivers_df

    pto_df, standing_rules, weekly_targets, att_df = cached_load_scheduler_metadata()
    constraints_lookup = build_constraints_lookup(standing_rules)
    att_penalties = get_30day_attendance_penalties(att_df)

    if "discord_1730_webhook_saved" not in st.session_state:
        st.session_state["discord_1730_webhook_saved"] = get_saved_1730_webhook(weekly_targets)

    if sub_nav == "📆 Weekly Shift Builder":
        render_weekly_grid_tab(
            drivers_df=drivers_df,
            pto_df=pto_df,
            standing_rules=standing_rules,
            weekly_targets=weekly_targets,
            att_df=att_df,
            constraints_lookup=constraints_lookup,
            att_penalties=att_penalties,
        )
    else:
        render_standing_rules_tab(
            drivers_df=drivers_df,
            pto_df=pto_df,
            standing_rules=standing_rules,
        )
