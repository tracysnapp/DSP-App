import pandas as pd
import streamlit as st
import streamlit.components.v1 as components
from engine import get_local_now, log_dispatch_action, save_snapshot_file
from modules.roster import (
    generate_printable_html,
    get_sorted_roster,
    update_closing_checklist_assignments,
)

from .common import get_active_phone_map


def _try_int_sort(val):
    try:
        return int("".join(filter(str.isdigit, str(val))))
    except ValueError:
        return str(val)


def render_wave_pads_expander(active_user, update_live_roster_fn):
    with st.expander(
        "📍 Wave Pad Assignments (Assign Loading Pads by Wave Time)",
        expanded=True,
    ):
        roster_df = st.session_state["current_roster"].copy()
        raw_waves = [
            w
            for w in roster_df["Wave"].unique()
            if str(w).strip() and str(w).strip().upper() != "N/A"
        ]
        unique_waves = sorted(
            raw_waves,
            key=lambda x: pd.to_datetime(x, format="%I:%M %p", errors="coerce"),
        )

        if unique_waves:
            st.caption(
                "Assign today's loading pad (Pad A or Pad B) for each wave time"
                " received from warehouse stage workers."
            )
            wave_cols = st.columns(min(len(unique_waves), 4))
            pad_selections = {}

            for i, wave_time in enumerate(unique_waves):
                with wave_cols[i % 4]:
                    current_pad = (
                        roster_df[roster_df["Wave"] == wave_time]["Pad"].iloc[0]
                        if not roster_df[roster_df["Wave"] == wave_time].empty
                        else "Pad A"
                    )
                    default_idx = 0 if "A" in str(current_pad) else 1
                    pad_selections[wave_time] = st.selectbox(
                        f"Wave {wave_time}",
                        options=["Pad A", "Pad B"],
                        index=default_idx,
                        key=f"pad_sel_{wave_time}",
                    )

            if st.button("Apply Pad Assignments"):
                for wave_time, chosen_pad in pad_selections.items():
                    roster_df.loc[roster_df["Wave"] == wave_time, "Pad"] = chosen_pad

                log_dispatch_action(
                    "Updated Wave Pad assignments across active roster.",
                    username=active_user,
                )
                update_live_roster_fn(
                    roster_df,
                    toast_msg="Loading pad assignments updated across roster!",
                )
                st.rerun()
        else:
            st.info("No active wave times available to assign pads.")


def render_roster_editor_and_print(phones):
    st.markdown("---")
    st.subheader("Interactive Dispatch Roster")

    if "Remarks" in st.session_state["current_roster"].columns:
        st.session_state["current_roster"]["Remarks"] = st.session_state[
            "current_roster"
        ]["Remarks"].replace(["EXACT", "EXACT MATCH"], "")

    if "Helper" not in st.session_state["current_roster"].columns:
        driver_idx = st.session_state["current_roster"].columns.get_loc("Driver")
        st.session_state["current_roster"].insert(driver_idx + 1, "Helper", "")

    for col in ["Phone ID", "Phone Number", "Van Bumper"]:
        if col in st.session_state["current_roster"].columns:
            st.session_state["current_roster"][col] = (
                st.session_state["current_roster"][col]
                .fillna("")
                .astype(str)
                .str.strip()
                .str.replace(r"\.0$", "", regex=True)
                .replace(["nan", "NaN", "None", "<NA>"], "")
            )

    phone_number_lookup = get_active_phone_map(phones)
    active_phones = list(phone_number_lookup.keys())

    assigned_phones = [
        str(p).strip()
        for p in st.session_state["current_roster"]["Phone ID"].dropna().unique()
        if str(p).strip()
    ]
    unassigned_phones = [p for p in active_phones if p not in assigned_phones]
    sorted_unassigned_phones = sorted(unassigned_phones, key=_try_int_sort)

    with st.expander(
        "📱 Manage Route Phone Assignments (Unassigned Pool Only)",
        expanded=False,
    ):
        st.caption(
            "Select a route below to assign or change its phone ID using only"
            " available unassigned phones."
        )
        for idx, row in st.session_state["current_roster"].iterrows():
            rt_code = str(row.get("Route", "N/A")).strip() or "N/A"
            van_bmp = str(row.get("Van Bumper", "Unassigned")).strip() or "Unassigned"
            drv_name = str(row.get("Driver", "Unassigned")).strip() or "Unassigned"
            curr_phone = str(row.get("Phone ID", "")).strip()

            row_phone_options = [""]
            if curr_phone and curr_phone not in row_phone_options:
                row_phone_options.append(curr_phone)
            for up in sorted_unassigned_phones:
                if up not in row_phone_options:
                    row_phone_options.append(up)

            default_index = (
                row_phone_options.index(curr_phone)
                if curr_phone in row_phone_options
                else 0
            )

            p_col1, p_col2, _ = st.columns([2.5, 2, 0.5])
            p_col1.markdown(
                f"**Route:** {rt_code} | **Van:** {van_bmp} | **Driver:** {drv_name}"
            )
            selected_new_phone = p_col2.selectbox(
                f"Phone for {rt_code}",
                options=row_phone_options,
                index=default_index,
                key=f"phone_assign_row_{idx}",
                label_visibility="collapsed",
            )

            if selected_new_phone != curr_phone:
                st.session_state["current_roster"].at[idx, "Phone ID"] = (
                    selected_new_phone
                )
                st.session_state["current_roster"].at[idx, "Phone Number"] = (
                    phone_number_lookup.get(selected_new_phone, "")
                )
                update_closing_checklist_assignments(
                    st.session_state["current_roster"], st.session_state
                )
                now_filename = (
                    f"roster_{get_local_now().strftime('%Y-%m-%d_%H%M')}.xlsx"
                )
                save_snapshot_file(st.session_state["current_roster"], now_filename)
                st.rerun()

    def on_roster_change():
        changes = st.session_state.get("daily_roster_editor_state")
        if changes and "current_roster" in st.session_state:
            for row_idx, col_changes in changes.get("edited_rows", {}).items():
                for col_name, new_val in col_changes.items():
                    st.session_state["current_roster"].at[row_idx, col_name] = new_val

            for row_idx, col_changes in changes.get("edited_rows", {}).items():
                if "Phone ID" in col_changes:
                    dev_id = str(col_changes["Phone ID"]).strip()
                    st.session_state["current_roster"].at[
                        row_idx, "Phone Number"
                    ] = phone_number_lookup.get(dev_id, "")

            update_closing_checklist_assignments(
                st.session_state["current_roster"], st.session_state
            )
            now_filename = f"roster_{get_local_now().strftime('%Y-%m-%d_%H%M')}.xlsx"
            save_snapshot_file(st.session_state["current_roster"], now_filename)

    roster_config = {
        "Route": st.column_config.TextColumn("Route", width="small"),
        "Req Size": st.column_config.TextColumn("Req Size", width="small"),
        "Van Bumper": st.column_config.TextColumn("Van Bumper", width="small"),
        "Sel Size": st.column_config.TextColumn("Sel Size", width="small"),
        "Driver": st.column_config.TextColumn("Driver", width="medium"),
        "Helper": st.column_config.TextColumn("Helper", width="medium"),
        "Wave": st.column_config.TextColumn("Wave", width="small"),
        "Pad": st.column_config.TextColumn("Pad", width="small"),
        "Departure": st.column_config.TextColumn("Departure", width="small"),
        "Phone ID": st.column_config.TextColumn("Phone ID", width="small"),
        "Phone Number": st.column_config.TextColumn("Phone Number", width="medium"),
        "Show Time": st.column_config.TextColumn("Show Time", width="small"),
        "Shift End": st.column_config.TextColumn("Shift End", width="small"),
        "Remarks": st.column_config.TextColumn("Remarks", width="medium"),
    }

    st.data_editor(
        st.session_state["current_roster"],
        column_config=roster_config,
        use_container_width=True,
        num_rows="fixed",
        hide_index=True,
        key="daily_roster_editor_state",
        on_change=on_roster_change,
    )

    printable_roster = get_sorted_roster(st.session_state["current_roster"])

    st.markdown("---")
    st.subheader("🖨️ Clipboard Print Preview (Sorted by Wave & First Name)")
    html_view = generate_printable_html(printable_roster)
    components.html(html_view, height=500, scrolling=True)

    csv = printable_roster.to_csv(index=False).encode("utf-8")
    st.download_button(
        label="📥 Export Roster CSV (For Records/Archiving)",
        data=csv,
        file_name="daily_dispatch_roster.csv",
        mime="text/csv",
    )
