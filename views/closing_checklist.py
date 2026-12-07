import io
import pandas as pd
import streamlit as st
import streamlit.components.v1 as components

from engine import (
    get_local_today,
    save_daily_closing_checklist,
)
from modules.roster import (
    generate_printable_closing_html,
    update_closing_checklist_assignments,
)


def render_closing_checklist(is_admin, save_master_fleet_state):
    st.title("✅ Daily Closing & Debrief Checklist")

    today_str = get_local_today().strftime("%Y-%m-%d")
    roster_df = st.session_state.get("roster_df", pd.DataFrame())

    if (
        st.session_state.get("closing_df") is None
        or st.session_state["closing_df"].empty
    ) and (roster_df is not None and not roster_df.empty):
        update_closing_checklist_assignments(roster_df, st.session_state)

    closing_df = st.session_state.get("closing_df", pd.DataFrame())

    col_top1, col_top2 = st.columns([2, 2])
    with col_top1:
        if st.button(
            "🔄 Sync Drivers & Vans from Active Roster",
            use_container_width=True,
            disabled=(roster_df is None or roster_df.empty),
        ):
            update_closing_checklist_assignments(roster_df, st.session_state)
            st.toast("Synced closing checklist from active roster.", icon="🔄")
            st.rerun()
    with col_top2:
        show_print_sheet = st.toggle(
            "🖨️ Show Printable Closing Sheet (Blank Sign-Off)",
            value=False,
        )

    if show_print_sheet and closing_df is not None and not closing_df.empty:
        html_str = generate_printable_closing_html(closing_df)
        components.html(html_str, height=650, scrolling=True)

    if closing_df is None or closing_df.empty:
        st.info(
            "No drivers or vans loaded yet. Build today's Dispatch Roster first or click **Sync Drivers & Vans from Active Roster**."
        )
        return

    st.divider()
    st.subheader(f"📋 End-of-Day Debrief Log ({today_str})")

    edited_closing = st.data_editor(
        closing_df,
        use_container_width=True,
        hide_index=True,
        num_rows="dynamic",
        key="closing_checklist_editor",
        column_config={
            "Driver Name": st.column_config.TextColumn("Driver Name", width="medium"),
            "Van": st.column_config.TextColumn("Van", width="small"),
            "Clock out time": st.column_config.TextColumn("Clock Out Time", width="small"),
            "DVIC Complete": st.column_config.SelectboxColumn(
                "DVIC Complete", options=["", "Yes", "No"], width="small"
            ),
            "Damage?": st.column_config.SelectboxColumn(
                "Damage?", options=["", "No", "Yes - Logged"], width="small"
            ),
            "Cleaned?": st.column_config.SelectboxColumn(
                "Cleaned?", options=["", "Yes", "No"], width="small"
            ),
            "Keys Returned": st.column_config.SelectboxColumn(
                "Keys Returned", options=["", "Yes", "No"], width="small"
            ),
            "Phone Returned": st.column_config.SelectboxColumn(
                "Phone Returned", options=["", "Yes", "No"], width="small"
            ),
            "Portable Charger": st.column_config.SelectboxColumn(
                "Portable Charger", options=["", "Yes", "No", "N/A"], width="small"
            ),
            "Fuel Card Returned": st.column_config.SelectboxColumn(
                "Fuel Card Returned", options=["", "Yes", "No"], width="small"
            ),
            "Fuel Level": st.column_config.SelectboxColumn(
                "Fuel Level", options=["", "Full", "3/4", "1/2", "1/4", "Low"], width="small"
            ),
            "Packages/Returns Handled": st.column_config.SelectboxColumn(
                "RTS Handled", options=["", "Yes", "None", "No"], width="small"
            ),
            "Remarks": st.column_config.TextColumn("Remarks", width="large"),
            "DA Signature": st.column_config.TextColumn("DA Signature", width="medium"),
        },
    )

    if not edited_closing.equals(closing_df):
        st.session_state["closing_df"] = edited_closing
        closing_df = edited_closing

    st.divider()

    c_btn1, c_btn2 = st.columns([2, 2])
    with c_btn1:
        if st.button(
            "✅ Certify, Save & Update Van 'Last Driven' Dates",
            type="primary",
            use_container_width=True,
        ):
            saved_ok = save_daily_closing_checklist(closing_df, date_str=today_str)

            # Update Last Driven date in Master Fleet for every assigned van
            vans_df = st.session_state.get("vans_df", pd.DataFrame())
            fleet_updated = False
            if vans_df is not None and not vans_df.empty and "Van" in closing_df.columns:
                bumper_col = next(
                    (
                        c
                        for c in vans_df.columns
                        if str(c).strip().lower() in ["bumper #", "bumper", "vehiclename", "van bumper"]
                    ),
                    vans_df.columns[0],
                )
                driven_col = next(
                    (
                        c
                        for c in vans_df.columns
                        if str(c).strip().lower() in ["last driven", "last_driven", "driven date"]
                    ),
                    None,
                )
                if not driven_col:
                    driven_col = "Last Driven"
                    vans_df[driven_col] = ""

                driven_vans = {
                    str(v).strip()
                    for v in closing_df["Van"].dropna()
                    if str(v).strip() and str(v).strip().upper() != "UNASSIGNED"
                }
                if driven_vans:
                    mask = vans_df[bumper_col].astype(str).str.strip().isin(driven_vans)
                    if mask.any():
                        vans_df.loc[mask, driven_col] = today_str
                        fleet_updated = save_master_fleet_state(vans_df)

            if saved_ok:
                msg = f"Closing checklist saved for {today_str}!"
                if fleet_updated:
                    msg += " Master Fleet 'Last Driven' dates updated."
                st.success(msg)
            else:
                st.error("Failed to persist closing checklist to disk/GCS.")

    with c_btn2:
        excel_buf = io.BytesIO()
        with pd.ExcelWriter(excel_buf, engine="openpyxl") as writer:
            closing_df.to_excel(writer, index=False, sheet_name="Closing Checklist")
        st.download_button(
            label="📥 Download Closing Checklist (.xlsx)",
            data=excel_buf.getvalue(),
            file_name=f"closing_checklist_{today_str}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            use_container_width=True,
        )
