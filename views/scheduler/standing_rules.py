import uuid

import pandas as pd
import streamlit as st
from engine import (
    get_local_date,
    log_dispatch_action,
    save_long_range_pto_storage,
    save_standing_schedules_storage,
)
from views.scheduler.common import (
    DAY_PREFIXES,
    get_active_driver_names,
    invalidate_scheduler_caches,
)


def render_standing_rules_tab(
    drivers_df: pd.DataFrame,
    pto_df: pd.DataFrame,
    standing_rules: dict,
):
    c_left, c_right = st.columns(2)
    active_driver_dropdown = sorted(get_active_driver_names(drivers_df))

    with c_left:
        st.markdown("### 🏖️ Long-Range Time-Off / PTO Tracker")
        with st.form("add_pto_form", clear_on_submit=True):
            pto_driver = (
                st.selectbox("Driver Name", options=active_driver_dropdown)
                if active_driver_dropdown
                else st.text_input("Driver Name")
            )
            d1, d2 = st.columns(2)
            with d1:
                s_date = st.date_input("Start Date", value=get_local_date())
            with d2:
                e_date = st.date_input("End Date", value=get_local_date())
            pto_cat = st.selectbox(
                "Category",
                options=["PTO / Vacation", "Unpaid Time Off", "Medical Leave", "Military"],
            )
            pto_notes = st.text_input("Notes")

            if st.form_submit_button("➕ Add Time-Off Request", type="primary", use_container_width=True):
                if e_date < s_date:
                    st.error("End Date cannot be earlier than Start Date.")
                else:
                    new_pto = pd.DataFrame(
                        [
                            {
                                "Driver Name": str(pto_driver).strip(),
                                "Start Date": str(s_date),
                                "End Date": str(e_date),
                                "Category": pto_cat,
                                "Reason / Notes": pto_notes,
                            }
                        ]
                    )
                    updated_pto = pd.concat([pto_df, new_pto], ignore_index=True)
                    if save_long_range_pto_storage(updated_pto):
                        invalidate_scheduler_caches()
                        st.toast("Time-off request saved!", icon="🏖️")
                        st.rerun()
                    else:
                        st.error("Failed to save time-off request.")

        edited_pto = st.data_editor(
            pto_df,
            num_rows="dynamic",
            use_container_width=True,
            hide_index=True,
            key="pto_table_editor",
        )
        if st.button("💾 Save PTO Table Edits", use_container_width=True):
            if save_long_range_pto_storage(edited_pto):
                invalidate_scheduler_caches()
                st.toast("PTO log updated!", icon="💾")
                st.rerun()
            else:
                st.error("Failed to update PTO log.")

    with c_right:
        st.markdown("### 🔒 Standing / Fixed Weekly Schedule Rules")
        st.caption(
            "Add multiple recurring rules per team member: fixed days (e.g., Mon/Tue OPS-AM),"
            " weekly shift quotas (e.g., 2 days OPS-AM + 2 days Driver), or 'Cannot Work' blackout days (marked 🚫 Off)."
        )

        rule_driver = (
            st.selectbox("Select Team Member", options=active_driver_dropdown, key="rule_driver_sel")
            if active_driver_dropdown
            else st.text_input("Team Member Name", key="rule_driver_txt")
        )
        rule_shift = st.selectbox(
            "Rule Shift / Constraint Type",
            options=[
                "Driver",
                "ORE",
                "ORE - Rider",
                "OPS-AM",
                "OPS-PM",
                "Sweeper",
                "Helper",
                "On-Call",
                "Cannot Work",
            ],
            key="rule_shift_sel",
        )

        if rule_shift == "Cannot Work":
            rule_mode = "Fixed Days"
            rule_days = st.multiselect(
                "Days Team Member CANNOT Work (Blackout Days — Marked 🚫 Off)",
                options=DAY_PREFIXES,
                key="rule_blocked_days_sel",
            )
            rule_dpw = len(rule_days)
            lock_only = False
        else:
            rule_mode = st.radio(
                "Schedule Pattern Type",
                options=["Weekly Quota (e.g., 2 days/wk)", "Fixed Days (e.g., Mon, Tue)"],
                horizontal=True,
                key="rule_mode_radio",
            )
            if rule_mode.startswith("Fixed Days"):
                rule_mode = "Fixed Days"
                rule_days = st.multiselect("Fixed Working Days", options=DAY_PREFIXES, key="rule_fixed_days_sel")
                rule_dpw = len(rule_days)
                lock_only = st.checkbox(
                    "Lock strictly to fixed days (do not auto-schedule extra days)",
                    value=False,
                    key="rule_lock_only_chk",
                )
            else:
                rule_mode = "Weekly Quota"
                rule_days = []
                rule_dpw = st.number_input(
                    "Days Per Week for This Role",
                    min_value=1,
                    max_value=6,
                    value=2,
                    step=1,
                    key="rule_dpw_num",
                )
                lock_only = False

        if st.button("➕ Add Standing Rule", type="primary", use_container_width=True):
            clean_member = str(rule_driver).strip()
            dn_key = clean_member.lower()
            if not clean_member:
                st.error("Select or enter a team member.")
            elif rule_mode == "Fixed Days" and not rule_days:
                st.error("Select at least one day of the week.")
            else:
                existing_entry = standing_rules.get(
                    dn_key, {"display_name": clean_member, "rules": []}
                )
                existing_rules = list(existing_entry.get("rules", []))

                if rule_mode == "Fixed Days":
                    for r_item in existing_rules:
                        if r_item.get("mode") == "Fixed Days":
                            r_item["days"] = [d for d in r_item.get("days", []) if d not in rule_days]
                    existing_rules = [
                        r_item
                        for r_item in existing_rules
                        if not (r_item.get("mode") == "Fixed Days" and not r_item.get("days"))
                    ]
                elif rule_mode == "Weekly Quota":
                    existing_rules = [
                        r_item
                        for r_item in existing_rules
                        if not (r_item.get("mode") == "Weekly Quota" and r_item.get("shift") == rule_shift)
                    ]

                existing_rules.append(
                    {
                        "rule_id": uuid.uuid4().hex[:8],
                        "mode": rule_mode,
                        "days": rule_days if rule_mode == "Fixed Days" else [],
                        "days_per_week": int(rule_dpw),
                        "shift": rule_shift,
                        "lock_only_fixed_days": bool(lock_only),
                    }
                )
                standing_rules[dn_key] = {"display_name": clean_member, "rules": existing_rules}
                if save_standing_schedules_storage(standing_rules):
                    invalidate_scheduler_caches()
                    log_dispatch_action(
                        f"Added standing rule for {clean_member}: {rule_shift} ({rule_mode}).",
                        username=st.session_state.get("user_name"),
                    )
                    st.toast(f"Added standing rule for {clean_member}!", icon="🔒")
                    st.rerun()
                else:
                    st.error("Failed to save standing schedule rule.")

        if not standing_rules:
            return

        rules_list = []
        for dn_key, entry in sorted(
            standing_rules.items(),
            key=lambda kv: kv[1].get("display_name", kv[0]).lower(),
        ):
            disp_name = entry.get("display_name", dn_key.title())
            for idx_r, r_item in enumerate(entry.get("rules", [])):
                r_id = r_item.get("rule_id", f"r_{idx_r}")
                r_shift = r_item.get("shift", "")
                r_mode = r_item.get("mode", "Fixed Days")
                if r_shift == "Cannot Work":
                    pattern_desc = f"🚫 Cannot Work (🚫 Off): {', '.join(r_item.get('days', []))}"
                elif r_mode == "Fixed Days":
                    lock_tag = " (Locked Only)" if r_item.get("lock_only_fixed_days") else ""
                    pattern_desc = f"Fixed: {', '.join(r_item.get('days', []))}{lock_tag}"
                else:
                    pattern_desc = f"Quota: {r_item.get('days_per_week', 1)} day(s)/wk"

                rules_list.append(
                    {
                        "Team Member": disp_name,
                        "Role / Constraint": r_shift,
                        "Rule Pattern": pattern_desc,
                        "_dn_key": dn_key,
                        "_rule_id": r_id,
                        "_del_label": f"{disp_name} — {r_shift} ({pattern_desc})",
                    }
                )

        if rules_list:
            st.dataframe(
                pd.DataFrame(rules_list)[["Team Member", "Role / Constraint", "Rule Pattern"]],
                use_container_width=True,
                hide_index=True,
            )
            del_choice = st.selectbox(
                "Remove Individual Standing Rule",
                options=["Select rule to delete..."] + [r["_del_label"] for r in rules_list],
                key="del_standing_rule_sel",
            )
            if del_choice != "Select rule to delete..." and st.button(
                "🗑️ Delete Selected Rule", use_container_width=True
            ):
                target_meta = next((r for r in rules_list if r["_del_label"] == del_choice), None)
                if target_meta and target_meta["_dn_key"] in standing_rules:
                    t_dn, t_rid = target_meta["_dn_key"], target_meta["_rule_id"]
                    remaining_rules = [
                        r_item
                        for idx_r, r_item in enumerate(standing_rules[t_dn].get("rules", []))
                        if r_item.get("rule_id", f"r_{idx_r}") != t_rid
                    ]
                    if remaining_rules:
                        standing_rules[t_dn]["rules"] = remaining_rules
                    else:
                        standing_rules.pop(t_dn, None)
                    if save_standing_schedules_storage(standing_rules):
                        invalidate_scheduler_caches()
                        st.toast("Standing rule removed.", icon="🗑️")
                        st.rerun()
                    else:
                        st.error("Failed to remove standing rule.")
