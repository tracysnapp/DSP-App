import streamlit as st
from engine import (
    get_local_now,
    log_dispatch_action,
    save_driver_attendance,
    save_weekly_schedule_to_storage,
)
from modules.roster import get_scheduled_not_routed_summary
from modules.week_utils import get_current_amazon_week_info

from .common import get_today_col_in_schedule


def render_scheduled_not_routed_alert(
    today_sch_df, routed_names, drivers_df, week_key_label, active_user="Dispatcher"
):
    """Renders the morning 'Scheduled but Not Routed' banner, shift-type editor, and 1-click Call-Out/NCNS/Late logger."""
    if today_sch_df is None or today_sch_df.empty:
        return

    now_local = get_local_now()
    today_day_abbr = now_local.strftime("%a")
    today_date_label = now_local.strftime("%a %d %b")

    unrouted_df, routed_unscheduled = get_scheduled_not_routed_summary(
        today_sch_df,
        routed_names,
        master_drivers_df=drivers_df,
        day_of_week=today_day_abbr,
    )

    if not unrouted_df.empty or routed_unscheduled:
        header_title = (
            f"📋 Morning Attendance & Unrouted Check ({today_date_label} |"
            f" {week_key_label})"
        )
        if not unrouted_df.empty:
            header_title += f" — {len(unrouted_df)} Scheduled & Unrouted"

        with st.expander(header_title, expanded=True):
            if not unrouted_df.empty:
                st.info(
                    f"**{len(unrouted_df)} driver(s)/helper(s)** are scheduled for"
                    f" **{today_date_label}** in the Master Schedule but do **not**"
                    " have a route assigned below (expect them for Sweeper/Rescue,"
                    " update their scheduled shift type, or log Call-Out / NCNS):"
                )
                st.dataframe(unrouted_df, use_container_width=True, hide_index=True)

            if routed_unscheduled:
                st.warning(
                    f"⚠️ **Routed but NOT on Today's Schedule ({len(routed_unscheduled)}):**"
                    f" {', '.join(routed_unscheduled)}"
                )

            unrouted_names = (
                unrouted_df["Driver Name"].dropna().astype(str).str.strip().tolist()
                if not unrouted_df.empty and "Driver Name" in unrouted_df.columns
                else []
            )
            all_sched_names = (
                today_sch_df["Driver Name"].dropna().astype(str).str.strip().tolist()
                if "Driver Name" in today_sch_df.columns
                else []
            )
            dir_names = (
                drivers_df["Driver Name"].dropna().astype(str).str.strip().tolist()
                if drivers_df is not None
                and not drivers_df.empty
                and "Driver Name" in drivers_df.columns
                else []
            )
            sched_choices = list(dict.fromkeys(unrouted_names + all_sched_names))
            att_choices = list(dict.fromkeys(unrouted_names + all_sched_names + dir_names))

            today_col = get_today_col_in_schedule(today_sch_df)
            if sched_choices and today_col:
                st.markdown(f"##### 🔄 Change Today's Scheduled Shift Type ({today_date_label})")
                sc1, sc2, sc3 = st.columns([1.6, 1.4, 1])
                with sc1:
                    shift_edit_driver = st.selectbox(
                        "Driver",
                        options=sched_choices,
                        key="morning_shift_edit_driver_sel",
                    )
                current_shift_val = ""
                match_row = today_sch_df[
                    today_sch_df["Driver Name"].astype(str).str.strip().str.lower()
                    == shift_edit_driver.strip().lower()
                ]
                if not match_row.empty:
                    current_shift_val = str(match_row.iloc[0].get(today_col, "")).strip()

                shift_type_options = [
                    "Driver",
                    "Sweeper",
                    "Helper",
                    "On-Call",
                    "OPS-AM",
                    "OPS-PM",
                    "Off",
                    "PTO",
                ]
                default_shift_idx = (
                    shift_type_options.index(current_shift_val)
                    if current_shift_val in shift_type_options
                    else 0
                )
                with sc2:
                    new_shift_type = st.selectbox(
                        f"Shift Type (Current: {current_shift_val or 'Unset'})",
                        options=shift_type_options,
                        index=default_shift_idx,
                        key="morning_shift_edit_type_sel",
                    )
                with sc3:
                    st.markdown("<div style='height: 28px;'></div>", unsafe_allow_html=True)
                    if st.button(
                        "💾 Update Shift",
                        type="secondary",
                        use_container_width=True,
                        key="morning_shift_edit_submit_btn",
                    ):
                        curr_yr, curr_wk = get_current_amazon_week_info()
                        updated_sch = today_sch_df.copy()
                        mask = (
                            updated_sch["Driver Name"]
                            .astype(str)
                            .str.strip()
                            .str.lower()
                            == shift_edit_driver.strip().lower()
                        )
                        if mask.any():
                            updated_sch.loc[mask, today_col] = new_shift_type
                            save_weekly_schedule_to_storage(
                                updated_sch, year=curr_yr, week_num=curr_wk
                            )
                            st.session_state["schedule_df"] = updated_sch
                            st.session_state["loaded_week_key"] = (
                                f"{int(curr_yr)}-W{int(curr_wk):02d}"
                            )
                            log_dispatch_action(
                                f"Changed {shift_edit_driver}'s scheduled shift on {today_col} from"
                                f" '{current_shift_val}' to '{new_shift_type}'.",
                                username=active_user,
                            )
                            st.toast(
                                f"Updated {shift_edit_driver} to {new_shift_type}!",
                                icon="🔄",
                            )
                            st.rerun()

            st.markdown("##### 🚨 Log Morning Call-Out / No-Call No-Show / Late")
            morning_status_options = [
                "No-Call / No-Show",
                "Call-Out (Unexcused)",
                "Call-Out (Excused)",
                "Late Arrival (< 15 mins)",
                "Late Arrival (15+ mins)",
                "VTO / Excused (Schedule Off Only)",
            ]

            if att_choices:
                ac1, ac2, ac3, ac4 = st.columns([1.4, 1.2, 1.4, 1])
                with ac1:
                    att_driver = st.selectbox(
                        "Driver",
                        options=att_choices,
                        key="morning_att_driver_sel",
                    )
                with ac2:
                    att_type = st.selectbox(
                        "Status",
                        options=morning_status_options,
                        key="morning_att_type_sel",
                    )
                with ac3:
                    att_notes = st.text_input(
                        "Notes (Optional)",
                        placeholder="e.g. Texted at 08:15",
                        key="morning_att_notes",
                    )
                with ac4:
                    st.markdown("<div style='height: 28px;'></div>", unsafe_allow_html=True)
                    if st.button(
                        "📝 Log Attendance",
                        type="primary",
                        use_container_width=True,
                        key="morning_att_submit_btn",
                    ):
                        if att_type != "VTO / Excused (Schedule Off Only)":
                            updated_att = save_driver_attendance(
                                driver_name=att_driver,
                                infraction_type=att_type,
                                logged_by=active_user,
                                notes=att_notes,
                            )
                            st.session_state["attendance_log_df"] = updated_att

                        if any(k in att_type for k in ["No-Show", "Call-Out", "VTO"]):
                            curr_yr, curr_wk = get_current_amazon_week_info()
                            if today_col:
                                updated_sch = today_sch_df.copy()
                                mask = (
                                    updated_sch["Driver Name"]
                                    .astype(str)
                                    .str.strip()
                                    .str.lower()
                                    == att_driver.strip().lower()
                                )
                                if mask.any():
                                    updated_sch.loc[mask, today_col] = "Off"
                                    save_weekly_schedule_to_storage(
                                        updated_sch, year=curr_yr, week_num=curr_wk
                                    )
                                    st.session_state["schedule_df"] = updated_sch
                                    st.session_state["loaded_week_key"] = (
                                        f"{int(curr_yr)}-W{int(curr_wk):02d}"
                                    )

                        log_dispatch_action(
                            f"Logged attendance '{att_type}' for {att_driver}. Notes: {att_notes}",
                            username=active_user,
                        )
                        st.toast(
                            f"Logged {att_type} for {att_driver} & updated Attendance Record!",
                            icon="🚨",
                        )
                        st.rerun()
