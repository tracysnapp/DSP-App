import io
import pandas as pd
import streamlit as st

from engine import get_local_today


def render_access_codes(is_admin, save_master_gates_state):
    st.title("🔑 Gate, Locker & Facility Access Codes")

    today_iso = get_local_today().strftime("%Y-%m-%d")
    gates_df = st.session_state.get("gates_df", pd.DataFrame())

    if gates_df is None or gates_df.empty:
        gates_df = pd.DataFrame(
            columns=["Community / Complex", "City / Zone", "Gate Code", "Notes / Hours"]
        )

    search_q = st.text_input(
        "🔍 Search Community, City, or Gate Code",
        placeholder="Type apartment complex, subdivision, or code...",
        key="gate_search_input",
    )

    filtered_df = gates_df.copy()
    if search_q.strip():
        q = search_q.strip().lower()
        mask = filtered_df.apply(
            lambda r: any(q in str(v).lower() for v in r.values), axis=1
        )
        filtered_df = filtered_df[mask].reset_index(drop=True)

    with st.expander("➕ Add New Gate / Access Code", expanded=False):
        gc1, gc2, gc3 = st.columns([2, 1.5, 1.5])
        with gc1:
            g_name = st.text_input("Community / Complex / Facility Name", key="gate_new_name")
        with gc2:
            g_city = st.text_input("City / Delivery Area", key="gate_new_city")
        with gc3:
            g_code = st.text_input("Access / Gate Code", key="gate_new_code")
        g_notes = st.text_input("Notes (e.g., Pedestrian Gate, Leasing Office, Hours)", key="gate_new_notes")

        if st.button("Add Access Code", type="primary"):
            if not g_name.strip() or not g_code.strip():
                st.warning("Community Name and Access Code are required.")
            else:
                new_gate = pd.DataFrame(
                    [
                        {
                            "Community / Complex": g_name.strip(),
                            "City / Zone": g_city.strip(),
                            "Gate Code": g_code.strip(),
                            "Notes / Hours": g_notes.strip(),
                        }
                    ]
                )
                updated_gates = pd.concat([gates_df, new_gate], ignore_index=True)
                if save_master_gates_state(updated_gates):
                    st.success(f"Added gate code for {g_name.strip()}!")
                    st.rerun()
                else:
                    st.error("Failed to save access codes.")

    edited_gates = st.data_editor(
        filtered_df,
        use_container_width=True,
        hide_index=True,
        num_rows="dynamic" if not search_q.strip() else "fixed",
        key="access_codes_editor",
    )

    c1, c2 = st.columns([2, 2])
    with c1:
        if st.button(
            "💾 Save Access Code Changes",
            type="primary",
            use_container_width=True,
            disabled=bool(search_q.strip()),
        ):
            if save_master_gates_state(edited_gates):
                st.success("Access code directory saved!")
                st.rerun()
            else:
                st.error("Failed to save access codes.")
        if search_q.strip():
            st.caption("Clear the search box above to save inline edits or delete rows.")
    with c2:
        excel_buf = io.BytesIO()
        with pd.ExcelWriter(excel_buf, engine="openpyxl") as writer:
            gates_df.to_excel(writer, index=False, sheet_name="Access Codes")
        st.download_button(
            label="📥 Export Access Codes (.xlsx)",
            data=excel_buf.getvalue(),
            file_name=f"access_codes_{today_iso}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            use_container_width=True,
        )
