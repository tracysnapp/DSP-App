import datetime
from difflib import SequenceMatcher
import re
import pandas as pd
import streamlit as st
from engine import (
    MASTER_DRIVERS_PATH,
    delete_driver_attendance,
    get_local_today,
    load_local_attendance_log,
    load_local_drivers,
    load_local_schedule,
    log_dispatch_action,
    safe_save_dataframe,
    save_driver_attendance,
)
from modules.fleet import process_driver_data
from modules.schedule import calculate_driver_attendance_metrics
from views.scheduler_view import get_current_amazon_week_info

INFRACTION_TYPES = [
    "Late Arrival (< 15 mins)",
    "Late Arrival (15+ mins)",
    "Call-Out (Excused)",
    "Call-Out (Unexcused)",
    "No-Call / No-Show",
    "Incomplete Shift / Left Early",
]


def _norm_driver_key(name_str: str) -> str:
    if pd.isna(name_str) or not str(name_str).strip():
        return ""
    s = str(name_str).strip().lower()
    if "," in s:
        parts = [p.strip() for p in s.split(",", 1)]
        if len(parts) == 2:
            s = f"{parts[1]} {parts[0]}"
    s = re.sub(r"[^a-z\s]", "", s)
    tokens = s.split()
    if not tokens:
        return ""
    if len(tokens) == 1:
        return tokens[0]
    return f"{tokens[0]} {tokens[-1]}"


def _clean_cell(val) -> str:
    if pd.isna(val):
        return ""
    s = str(val).strip()
    return "" if s.lower() in ["nan", "none", "null", "<na>"] else s


def _clean_discord_id(val) -> str:
    s = _clean_cell(val)
    if s.endswith(".0"):
        s = s[:-2]
    return s


def _compare_cortex_import(existing_df: pd.DataFrame, imported_df: pd.DataFrame) -> dict:
    """
    Compares a processed Cortex associate export against the existing Master Driver Directory
    without modifying existing records. Returns categorized diff lists:
      - new_drivers: present in Cortex, not in existing directory
      - missing_drivers: ACTIVE/STANDBY in existing directory, absent from Cortex export
      - changed_drivers: matched drivers with differences in Status, Transporter ID, Phone, or Hire Date
      - unchanged_count: matched drivers with identical core fields
    """
    exist = existing_df.copy() if existing_df is not None else pd.DataFrame()
    imp = imported_df.copy() if imported_df is not None else pd.DataFrame()

    # Build lookup indexes for existing directory
    tid_to_exist_idx = {}
    norm_to_exist_idx = {}
    for idx, row in exist.iterrows():
        tid = _clean_cell(row.get("Transporter ID", "")).upper()
        nrm = _norm_driver_key(row.get("Driver Name", ""))
        if tid:
            tid_to_exist_idx[tid] = idx
        if nrm:
            norm_to_exist_idx[nrm] = idx

    matched_exist_indices = set()
    new_drivers = []
    changed_drivers = []
    unchanged_count = 0

    compare_fields = ["Status", "Transporter ID", "Phone Number", "Hire Date"]

    for _, i_row in imp.iterrows():
        imp_name = _clean_cell(i_row.get("Driver Name", ""))
        if not imp_name:
            continue
        imp_tid = _clean_cell(i_row.get("Transporter ID", "")).upper()
        imp_norm = _norm_driver_key(imp_name)

        matched_idx = None
        if imp_tid and imp_tid in tid_to_exist_idx:
            matched_idx = tid_to_exist_idx[imp_tid]
        elif imp_norm and imp_norm in norm_to_exist_idx:
            matched_idx = norm_to_exist_idx[imp_norm]
        else:
            # Fuzzy fallback for minor spelling differences
            for k_norm, e_idx in norm_to_exist_idx.items():
                if e_idx in matched_exist_indices:
                    continue
                if SequenceMatcher(None, imp_norm, k_norm).ratio() >= 0.88:
                    matched_idx = e_idx
                    break

        if matched_idx is None:
            new_drivers.append(
                {
                    "Driver Name": imp_name,
                    "Transporter ID": _clean_cell(i_row.get("Transporter ID", "")),
                    "Phone Number": _clean_cell(i_row.get("Phone Number", "")),
                    "Status": _clean_cell(i_row.get("Status", "ACTIVE")) or "ACTIVE",
                    "Role": _clean_cell(i_row.get("Role", "Driver Associate")) or "Driver Associate",
                    "Hire Date": _clean_cell(i_row.get("Hire Date", "")),
                    "Preferred Shifts": _clean_cell(i_row.get("Preferred Shifts", "Any")) or "Any",
                    "Overall Score": float(i_row.get("Overall Score", 100.0))
                    if pd.notna(i_row.get("Overall Score"))
                    else 100.0,
                    "Standing": _clean_cell(i_row.get("Standing", "Fantastic")) or "Fantastic",
                    "Discord_ID": "",
                    "Scorecard_Thread_ID": "",
                }
            )
        else:
            matched_exist_indices.add(matched_idx)
            e_row = exist.loc[matched_idx]
            diffs = []
            updates_payload = {}

            for fld in compare_fields:
                if fld not in imp.columns and fld not in exist.columns:
                    continue
                old_val = _clean_cell(e_row.get(fld, ""))
                new_val = _clean_cell(i_row.get(fld, ""))

                # Normalize phone digits for comparison so formatting differences don't false-trigger
                if fld == "Phone Number":
                    old_cmp = re.sub(r"\D", "", old_val)
                    new_cmp = re.sub(r"\D", "", new_val)
                elif fld == "Status":
                    old_cmp = old_val.upper()
                    new_cmp = new_val.upper()
                else:
                    old_cmp = old_val.lower()
                    new_cmp = new_val.lower()

                # Only flag a change if Cortex provides a non-empty value that differs
                if new_cmp and old_cmp != new_cmp:
                    diffs.append(f"{fld}: '{old_val or 'Blank'}' → '{new_val}'")
                    updates_payload[fld] = new_val

            if diffs:
                changed_drivers.append(
                    {
                        "exist_idx": int(matched_idx),
                        "Driver Name": _clean_cell(e_row.get("Driver Name", imp_name)),
                        "Cortex Name": imp_name,
                        "Current Status": _clean_cell(e_row.get("Status", "")),
                        "Cortex Status": _clean_cell(i_row.get("Status", "")),
                        "Changes Summary": " | ".join(diffs),
                        "updates_payload": updates_payload,
                    }
                )
            else:
                unchanged_count += 1

    # Detect active/standby drivers in existing directory who were NOT in the Cortex export
    missing_drivers = []
    for idx, e_row in exist.iterrows():
        if idx in matched_exist_indices:
            continue
        cur_status = _clean_cell(e_row.get("Status", "")).upper()
        if cur_status in ["ACTIVE", "STANDBY", "LEAVE", "ON LEAVE"]:
            missing_drivers.append(
                {
                    "exist_idx": int(idx),
                    "Driver Name": _clean_cell(e_row.get("Driver Name", "")),
                    "Transporter ID": _clean_cell(e_row.get("Transporter ID", "")),
                    "Role": _clean_cell(e_row.get("Role", "")),
                    "Current Status": cur_status,
                }
            )

    return {
        "new_drivers": new_drivers,
        "missing_drivers": missing_drivers,
        "changed_drivers": changed_drivers,
        "unchanged_count": unchanged_count,
    }


def render_driver_directory_tab():
    st.subheader("👥 Master Driver Directory & Attendance")

    today = get_local_today()
    drivers_df = st.session_state.get("drivers_df")
    if drivers_df is None or drivers_df.empty:
        drivers_df = load_local_drivers()
        st.session_state["drivers_df"] = drivers_df

    # Ensure Discord columns exist and stay as strings (prevents scientific notation)
    for col in ["Discord_ID", "Scorecard_Thread_ID"]:
        if col not in drivers_df.columns:
            drivers_df[col] = ""
        else:
            drivers_df[col] = drivers_df[col].apply(_clean_discord_id)

    # Always pull fresh from cached loader so logs created in Dispatch Roster appear immediately
    att_log_df = load_local_attendance_log()
    st.session_state["attendance_log_df"] = att_log_df

    # KPI Calculations
    total_drivers = len(drivers_df) if drivers_df is not None else 0
    active_cnt = (
        len(drivers_df[drivers_df["Status"].astype(str).str.upper() == "ACTIVE"])
        if total_drivers > 0
        else 0
    )
    standby_cnt = (
        len(
            drivers_df[
                drivers_df["Status"]
                .astype(str)
                .str.upper()
                .isin(["STANDBY", "LEAVE", "ON LEAVE"])
            ]
        )
        if total_drivers > 0
        else 0
    )

    recent_inf_cnt = 0
    if att_log_df is not None and not att_log_df.empty and "Date" in att_log_df.columns:
        parsed_dates = pd.to_datetime(att_log_df["Date"], errors="coerce").dt.date
        cutoff_30 = today - datetime.timedelta(days=30)
        recent_inf_cnt = int((parsed_dates.isna() | (parsed_dates >= cutoff_30)).sum())

    curr_op_year, curr_amazon_week = get_current_amazon_week_info()
    sched_df = load_local_schedule(int(curr_op_year), int(curr_amazon_week))
    att_metrics_df = calculate_driver_attendance_metrics(sched_df, att_log_df)
    total_sched_shifts = (
        int(att_metrics_df["Scheduled Shifts"].sum()) if not att_metrics_df.empty else 0
    )
    if total_sched_shifts > 0:
        att_rate = max(
            0.0, 100.0 * (1.0 - (recent_inf_cnt / max(total_sched_shifts * 4, 1)))
        )
        att_rate_str = f"{att_rate:.1f}%"
    else:
        att_rate_str = "100.0%"

    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Active Drivers", active_cnt)
    k2.metric("Standby / On Leave", standby_cnt)
    k3.metric("30-Day Infractions", recent_inf_cnt)
    k4.metric("Team Attendance Rate", att_rate_str)

    st.markdown("---")

    sub_nav = st.segmented_control(
        "Driver Section",
        options=["📇 Master Driver Roster", "⏱️ Attendance & Punctuality Log"],
        default="📇 Master Driver Roster",
        label_visibility="collapsed",
        key="driver_dir_sub_nav",
    )
    if not sub_nav:
        sub_nav = "📇 Master Driver Roster"

    # ---------------------------------------------------------
    # 1. MASTER DRIVER DIRECTORY
    # ---------------------------------------------------------
    if sub_nav == "📇 Master Driver Roster":
        hdr_l, hdr_r = st.columns([3, 1])
        with hdr_l:
            f_col1, f_col2 = st.columns([1, 2])
            with f_col1:
                status_filter = st.radio(
                    "Status Filter",
                    options=["ACTIVE", "STANDBY", "INACTIVE", "All"],
                    horizontal=True,
                    key="driver_status_filter",
                )
            with f_col2:
                name_search = (
                    st.text_input(
                        "Search Driver",
                        placeholder="Filter by name, ID, Discord ID, or role...",
                        key="driver_search_box",
                    )
                    .strip()
                    .lower()
                )
        with hdr_r:
            st.markdown(
                "<div style='padding-top: 1.5rem;'></div>", unsafe_allow_html=True
            )
            save_drivers_btn = st.button(
                "💾 Save Directory",
                type="primary",
                use_container_width=True,
                key="save_drivers_top_btn",
            )

        # -----------------------------------------------------
        # ADD NEW DRIVER FORM
        # -----------------------------------------------------
        with st.expander("➕ Add New Driver", expanded=False):
            with st.form("add_new_driver_form", clear_on_submit=True):
                ad1, ad2, ad3 = st.columns(3)
                with ad1:
                    new_name = st.text_input("Driver Name *")
                    new_phone = st.text_input("Phone Number")
                with ad2:
                    new_tid = st.text_input("Transporter ID")
                    new_role = st.selectbox(
                        "Role",
                        options=[
                            "Driver Associate",
                            "Step Van Driver",
                            "Sweeper",
                            "Dispatcher",
                            "Operations Manager",
                        ],
                    )
                with ad3:
                    new_status = st.selectbox(
                        "Status",
                        options=["ACTIVE", "STANDBY", "LEAVE", "INACTIVE"],
                    )
                    new_pref = st.selectbox(
                        "Schedule Preference",
                        options=["Any", "Front Half", "Back Half"],
                    )

                ad4, ad5 = st.columns(2)
                with ad4:
                    new_hire_date = st.date_input("Hire Date", value=today)
                with ad5:
                    new_discord_id = st.text_input(
                        "Discord ID (Optional)",
                        placeholder="18-19 digit numeric Discord User ID",
                    )

                add_submit = st.form_submit_button(
                    "➕ Add Driver to Directory",
                    type="primary",
                    use_container_width=True,
                )

                if add_submit:
                    clean_name = new_name.strip()
                    clean_tid = new_tid.strip()
                    clean_discord = _clean_discord_id(new_discord_id)

                    if not clean_name:
                        st.error("Driver Name is required.")
                    else:
                        dup_tid = False
                        if clean_tid and not drivers_df.empty and "Transporter ID" in drivers_df.columns:
                            dup_tid = (
                                drivers_df["Transporter ID"]
                                .astype(str)
                                .str.strip()
                                .str.upper()
                                == clean_tid.upper()
                            ).any()

                        dup_name = False
                        if not drivers_df.empty and "Driver Name" in drivers_df.columns:
                            dup_name = (
                                drivers_df["Driver Name"].apply(_norm_driver_key)
                                == _norm_driver_key(clean_name)
                            ).any()

                        if dup_tid:
                            st.error(
                                f"A driver with Transporter ID '{clean_tid}' already exists."
                            )
                        elif dup_name:
                            st.error(
                                f"A driver named '{clean_name}' already exists in the directory."
                            )
                        else:
                            new_row = {
                                "Driver Name": clean_name,
                                "Transporter ID": clean_tid,
                                "Phone Number": new_phone.strip(),
                                "Status": new_status,
                                "Role": new_role,
                                "Hire Date": new_hire_date.strftime("%Y-%m-%d"),
                                "Preferred Shifts": new_pref,
                                "Overall Score": 100.0,
                                "Standing": "Fantastic",
                                "Discord_ID": clean_discord,
                                "Scorecard_Thread_ID": "",
                            }
                            updated_drivers = pd.concat(
                                [drivers_df, pd.DataFrame([new_row])],
                                ignore_index=True,
                            )
                            updated_drivers = process_driver_data(updated_drivers)
                            if safe_save_dataframe(updated_drivers, MASTER_DRIVERS_PATH):
                                load_local_drivers.clear()
                                st.session_state["drivers_df"] = updated_drivers
                                log_dispatch_action(
                                    f"Added new driver to directory: {clean_name}"
                                    + (f" ({clean_tid})" if clean_tid else ""),
                                    username=st.session_state.get("user_name"),
                                )
                                st.toast(
                                    f"Added {clean_name} to Master Driver Directory!",
                                    icon="✅",
                                )
                                st.rerun()
                            else:
                                st.error("Failed to save new driver to storage.")

        # -----------------------------------------------------
        # CORTEX ASSOCIATE ROSTER IMPORT & RECONCILIATION
        # -----------------------------------------------------
        has_staged_diff = "cortex_import_diff" in st.session_state
        with st.expander(
            "📤 Import Cortex Associate Roster (Compare & Reconcile)",
            expanded=has_staged_diff,
        ):
            st.caption(
                "Upload a Cortex Associate Roster export to compare it against your"
                " existing Master Driver Directory. Nothing is overwritten until you"
                " review and approve each change below."
            )
            up_col1, up_col2 = st.columns([3, 1])
            with up_col1:
                up_drivers = st.file_uploader(
                    "Upload Cortex Associate File",
                    type=["xlsx", "xls", "csv"],
                    key="drivers_file_up",
                )
            with up_col2:
                st.markdown(
                    "<div style='padding-top: 1.75rem;'></div>", unsafe_allow_html=True
                )
                compare_btn = st.button(
                    "🔍 Compare to Directory",
                    type="primary",
                    use_container_width=True,
                    disabled=up_drivers is None,
                    key="compare_cortex_drivers_btn",
                )

            if up_drivers and compare_btn:
                raw_d = (
                    pd.read_csv(up_drivers)
                    if up_drivers.name.endswith(".csv")
                    else pd.read_excel(up_drivers)
                )
                clean_d = process_driver_data(raw_d)
                diff_report = _compare_cortex_import(drivers_df, clean_d)
                st.session_state["cortex_import_diff"] = diff_report
                st.session_state["cortex_import_filename"] = up_drivers.name
                st.rerun()

            if has_staged_diff:
                diff = st.session_state["cortex_import_diff"]
                fname = st.session_state.get("cortex_import_filename", "Cortex Export")
                new_list = diff.get("new_drivers", [])
                missing_list = diff.get("missing_drivers", [])
                changed_list = diff.get("changed_drivers", [])
                unchanged_cnt = diff.get("unchanged_count", 0)

                st.markdown("---")
                st.markdown(f"#### 🔎 Reconciliation Report: `{fname}`")
                m1, m2, m3, m4 = st.columns(4)
                m1.metric("🆕 New Drivers", len(new_list))
                m2.metric("⚠️ Missing from Cortex", len(missing_list))
                m3.metric("🔄 Updated Details", len(changed_list))
                m4.metric("✅ Unchanged", unchanged_cnt)

                if not new_list and not missing_list and not changed_list:
                    st.success(
                        "Your Master Driver Directory is already 100% in sync with this"
                        " Cortex export—no changes needed."
                    )
                    if st.button("Dismiss Report", key="dismiss_clean_diff_btn"):
                        del st.session_state["cortex_import_diff"]
                        st.rerun()
                else:
                    # 1. NEW DRIVERS SECTION
                    if new_list:
                        st.markdown("##### 🆕 New Drivers Found in Cortex")
                        new_staging_df = pd.DataFrame(new_list)
                        new_staging_df.insert(0, "Action", "Add to Directory")
                        edited_new_df = st.data_editor(
                            new_staging_df,
                            column_config={
                                "Action": st.column_config.SelectboxColumn(
                                    "Action",
                                    options=["Add to Directory", "Ignore / Skip"],
                                    width="medium",
                                    required=True,
                                ),
                                "Driver Name": st.column_config.TextColumn(
                                    "Driver Name", disabled=True
                                ),
                                "Transporter ID": st.column_config.TextColumn(
                                    "Transporter ID", disabled=True
                                ),
                                "Phone Number": st.column_config.TextColumn(
                                    "Phone Number", disabled=True
                                ),
                                "Status": st.column_config.TextColumn(
                                    "Status", disabled=True
                                ),
                                "Role": st.column_config.SelectboxColumn(
                                    "Role",
                                    options=[
                                        "Driver Associate",
                                        "Step Van Driver",
                                        "Sweeper",
                                        "Dispatcher",
                                        "Operations Manager",
                                    ],
                                ),
                                "Hire Date": st.column_config.TextColumn(
                                    "Hire Date", disabled=True
                                ),
                            },
                            hide_index=True,
                            use_container_width=True,
                            key="cortex_diff_new_editor",
                        )
                    else:
                        edited_new_df = pd.DataFrame()

                    # 2. DRIVERS MISSING FROM CORTEX EXPORT (POTENTIAL INACTIVATIONS)
                    if missing_list:
                        st.markdown(
                            "##### ⚠️ Active / Standby Drivers Missing from Cortex Export"
                        )
                        st.caption(
                            "These drivers are in your directory as Active/Standby, but did"
                            " not appear in the Cortex file."
                        )
                        miss_staging_df = pd.DataFrame(missing_list).drop(
                            columns=["exist_idx"]
                        )
                        miss_staging_df.insert(0, "Action", "Set Status -> INACTIVE")
                        edited_miss_df = st.data_editor(
                            miss_staging_df,
                            column_config={
                                "Action": st.column_config.SelectboxColumn(
                                    "Action",
                                    options=[
                                        "Set Status -> INACTIVE",
                                        "Set Status -> STANDBY",
                                        "Keep Current Status",
                                    ],
                                    width="medium",
                                    required=True,
                                ),
                                "Driver Name": st.column_config.TextColumn(
                                    "Driver Name", disabled=True
                                ),
                                "Transporter ID": st.column_config.TextColumn(
                                    "Transporter ID", disabled=True
                                ),
                                "Role": st.column_config.TextColumn(
                                    "Role", disabled=True
                                ),
                                "Current Status": st.column_config.TextColumn(
                                    "Current Status", disabled=True
                                ),
                            },
                            hide_index=True,
                            use_container_width=True,
                            key="cortex_diff_missing_editor",
                        )
                    else:
                        edited_miss_df = pd.DataFrame()

                    # 3. EXISTING DRIVERS WITH FIELD / STATUS CHANGES
                    if changed_list:
                        st.markdown("##### 🔄 Existing Drivers with Updated Fields")
                        st.caption(
                            "Custom directory fields (Role, Schedule Preference, Score,"
                            " Standing, Discord ID) are always preserved."
                        )
                        chg_staging_df = pd.DataFrame(
                            [
                                {
                                    "Action": "Accept Cortex Updates",
                                    "Driver Name": c["Driver Name"],
                                    "Current Status": c["Current Status"],
                                    "Cortex Status": c["Cortex Status"],
                                    "Detected Changes": c["Changes Summary"],
                                }
                                for c in changed_list
                            ]
                        )
                        edited_chg_df = st.data_editor(
                            chg_staging_df,
                            column_config={
                                "Action": st.column_config.SelectboxColumn(
                                    "Action",
                                    options=[
                                        "Accept Cortex Updates",
                                        "Keep Existing Values",
                                    ],
                                    width="medium",
                                    required=True,
                                ),
                                "Driver Name": st.column_config.TextColumn(
                                    "Driver Name", disabled=True
                                ),
                                "Current Status": st.column_config.TextColumn(
                                    "Current Status", disabled=True
                                ),
                                "Cortex Status": st.column_config.TextColumn(
                                    "Cortex Status", disabled=True
                                ),
                                "Detected Changes": st.column_config.TextColumn(
                                    "Detected Changes", disabled=True, width="large"
                                ),
                            },
                            hide_index=True,
                            use_container_width=True,
                            key="cortex_diff_changed_editor",
                        )
                    else:
                        edited_chg_df = pd.DataFrame()

                    act_c1, act_c2, _ = st.columns([1.5, 1, 2])
                    with act_c1:
                        apply_diff_btn = st.button(
                            "✅ Apply Approved Directory Changes",
                            type="primary",
                            use_container_width=True,
                            key="apply_cortex_diff_btn",
                        )
                    with act_c2:
                        cancel_diff_btn = st.button(
                            "❌ Cancel Import",
                            type="secondary",
                            use_container_width=True,
                            key="cancel_cortex_diff_btn",
                        )

                    if cancel_diff_btn:
                        del st.session_state["cortex_import_diff"]
                        st.rerun()

                    if apply_diff_btn:
                        reconciled_df = drivers_df.copy()
                        added_cnt = 0
                        inact_cnt = 0
                        standby_upd_cnt = 0
                        field_upd_cnt = 0

                        # Apply missing-driver status decisions
                        if not edited_miss_df.empty:
                            for i, m_item in enumerate(missing_list):
                                chosen_act = str(edited_miss_df.iloc[i]["Action"])
                                e_idx = m_item["exist_idx"]
                                if chosen_act == "Set Status -> INACTIVE":
                                    reconciled_df.at[e_idx, "Status"] = "INACTIVE"
                                    inact_cnt += 1
                                elif chosen_act == "Set Status -> STANDBY":
                                    reconciled_df.at[e_idx, "Status"] = "STANDBY"
                                    standby_upd_cnt += 1

                        # Apply field/status updates for matched drivers
                        if not edited_chg_df.empty:
                            for i, c_item in enumerate(changed_list):
                                chosen_act = str(edited_chg_df.iloc[i]["Action"])
                                if chosen_act == "Accept Cortex Updates":
                                    e_idx = c_item["exist_idx"]
                                    for col_name, new_val in c_item[
                                        "updates_payload"
                                    ].items():
                                        if col_name in reconciled_df.columns:
                                            reconciled_df.at[e_idx, col_name] = new_val
                                    field_upd_cnt += 1

                        # Append approved new drivers
                        if not edited_new_df.empty:
                            rows_to_add = []
                            for _, n_row in edited_new_df.iterrows():
                                if str(n_row["Action"]) == "Add to Directory":
                                    row_dict = n_row.drop(labels=["Action"]).to_dict()
                                    rows_to_add.append(row_dict)
                                    added_cnt += 1
                            if rows_to_add:
                                reconciled_df = pd.concat(
                                    [reconciled_df, pd.DataFrame(rows_to_add)],
                                    ignore_index=True,
                                )

                        reconciled_df = process_driver_data(reconciled_df)
                        if safe_save_dataframe(reconciled_df, MASTER_DRIVERS_PATH):
                            load_local_drivers.clear()
                            st.session_state["drivers_df"] = reconciled_df
                            del st.session_state["cortex_import_diff"]

                            summary_msg = (
                                f"Reconciled Cortex roster ({fname}): +{added_cnt} added,"
                                f" {inact_cnt} set INACTIVE, {standby_upd_cnt} set STANDBY,"
                                f" {field_upd_cnt} updated."
                            )
                            log_dispatch_action(
                                summary_msg,
                                username=st.session_state.get("user_name"),
                            )
                            st.toast(summary_msg, icon="✅")
                            st.rerun()
                        else:
                            st.error("Failed to save reconciled driver directory.")

        disp_drivers = drivers_df.copy()
        if status_filter != "All" and not disp_drivers.empty:
            disp_drivers = disp_drivers[
                disp_drivers["Status"].astype(str).str.upper() == status_filter
            ]
        if name_search and not disp_drivers.empty:
            mask = disp_drivers.apply(
                lambda r: name_search in " ".join(r.astype(str).values).lower(), axis=1
            )
            disp_drivers = disp_drivers[mask]

        driver_col_config = {
            "Driver Name": st.column_config.TextColumn("Driver Name", width="medium"),
            "Transporter ID": st.column_config.TextColumn(
                "Transporter ID", width="medium"
            ),
            "Phone Number": st.column_config.TextColumn("Phone Number", width="medium"),
            "Status": st.column_config.SelectboxColumn(
                "Status",
                options=["ACTIVE", "STANDBY", "LEAVE", "INACTIVE"],
                width="small",
            ),
            "Role": st.column_config.SelectboxColumn(
                "Role",
                options=[
                    "Driver Associate",
                    "Step Van Driver",
                    "Sweeper",
                    "Dispatcher",
                    "Operations Manager",
                ],
                width="medium",
            ),
            "Hire Date": st.column_config.TextColumn("Hire Date", width="small"),
            "Preferred Shifts": st.column_config.SelectboxColumn(
                "Schedule Preference",
                options=["Any", "Front Half", "Back Half"],
                width="small",
            ),
            "Overall Score": st.column_config.NumberColumn(
                "Score",
                min_value=0.0,
                max_value=100.0,
                step=0.1,
                format="%.1f",
                width="small",
            ),
            "Standing": st.column_config.TextColumn("Standing", width="small"),
            "Discord_ID": st.column_config.TextColumn("Discord ID", width="medium"),
            "Scorecard_Thread_ID": st.column_config.TextColumn(
                "Thread ID", width="medium", disabled=True
            ),
        }

        can_add_rows = status_filter == "All" and not name_search
        edited_drivers = st.data_editor(
            disp_drivers,
            column_config=driver_col_config,
            num_rows="dynamic" if can_add_rows else "fixed",
            use_container_width=True,
            hide_index=True,
            key="drivers_master_editor",
        )

        if save_drivers_btn:
            if can_add_rows:
                full_drivers = edited_drivers.copy()
            else:
                full_drivers = drivers_df.copy()
                for _, row in edited_drivers.iterrows():
                    tid = str(row.get("Transporter ID", "")).strip()
                    dname = str(row.get("Driver Name", "")).strip()
                    m = (
                        (full_drivers["Transporter ID"].astype(str).str.strip() == tid)
                        if tid
                        else (
                            full_drivers["Driver Name"].astype(str).str.strip() == dname
                        )
                    )
                    if m.any():
                        for col in edited_drivers.columns:
                            full_drivers.loc[m, col] = row[col]

            full_drivers = process_driver_data(full_drivers)
            if safe_save_dataframe(full_drivers, MASTER_DRIVERS_PATH):
                load_local_drivers.clear()
                st.session_state["drivers_df"] = full_drivers
                log_dispatch_action(
                    "Updated Master Driver Directory.",
                    username=st.session_state.get("user_name"),
                )
                st.toast("Driver directory saved to Cloud Storage!", icon="💾")
                st.rerun()
            else:
                st.error("Failed to save driver directory to storage.")

    # ---------------------------------------------------------
    # 2. ATTENDANCE & PUNCTUALITY LOG
    # ---------------------------------------------------------
    elif sub_nav == "⏱️ Attendance & Punctuality Log":
        active_names = []
        if drivers_df is not None and not drivers_df.empty:
            act = drivers_df[drivers_df["Status"].astype(str).str.upper() == "ACTIVE"]
            active_names = sorted(
                act["Driver Name"].dropna().astype(str).str.strip().unique().tolist()
            )

        with st.expander("➕ Log Attendance Infraction", expanded=True):
            with st.form("log_attendance_form", clear_on_submit=True):
                ac1, ac2, ac3 = st.columns(3)
                with ac1:
                    att_driver = (
                        st.selectbox("Driver Name", options=active_names)
                        if active_names
                        else st.text_input("Driver Name")
                    )
                with ac2:
                    att_type = st.selectbox(
                        "Infraction Type", options=INFRACTION_TYPES
                    )
                with ac3:
                    att_date = st.date_input("Date", value=today)

                att_notes = st.text_input(
                    "Notes / Context", placeholder="e.g., Arrived 22 mins after standup"
                )

                if st.form_submit_button(
                    "💾 Log Attendance Infraction",
                    type="primary",
                    use_container_width=True,
                ):
                    if not str(att_driver).strip():
                        st.error("Driver Name is required.")
                    else:
                        updated_att = save_driver_attendance(
                            driver_name=att_driver,
                            infraction_type=att_type,
                            logged_by=st.session_state.get("user_name", "Dispatch"),
                            notes=att_notes,
                            incident_date=att_date,
                        )
                        st.session_state["attendance_log_df"] = updated_att
                        log_dispatch_action(
                            f"Logged attendance infraction ({att_type}) for {att_driver}.",
                            username=st.session_state.get("user_name"),
                        )
                        st.toast("Attendance infraction logged!", icon="⏱️")
                        st.rerun()

        if not att_metrics_df.empty:
            st.markdown("### 📊 Driver Reliability Summary")
            st.dataframe(att_metrics_df, use_container_width=True, hide_index=True)

        st.markdown("### 📋 Attendance Infraction History")
        if att_log_df is None or att_log_df.empty:
            st.info("No attendance infractions recorded.")
        else:
            reversed_att_df = att_log_df.iloc[::-1].copy()
            st.dataframe(
                reversed_att_df.reset_index(drop=True),
                use_container_width=True,
                hide_index=True,
            )

            delete_options = []
            index_by_label = {}
            for orig_idx in reversed_att_df.index:
                r = att_log_df.loc[orig_idx]
                lbl = (
                    f"[{orig_idx + 1}] {r.get('Date', '')} — {r.get('Driver Name', '')}"
                    f" ({r.get('Infraction Type', '')})"
                )
                if str(r.get("Notes", "")).strip():
                    lbl += f" | {str(r.get('Notes', '')).strip()}"
                delete_options.append(lbl)
                index_by_label[lbl] = int(orig_idx)

            del_c1, del_c2 = st.columns([4, 1])
            with del_c1:
                selected_del_lbl = st.selectbox(
                    "Select Entry to Delete",
                    options=delete_options,
                    label_visibility="collapsed",
                    key="att_single_delete_sel",
                )
            with del_c2:
                if st.button(
                    "🗑️ Delete Entry",
                    type="primary",
                    use_container_width=True,
                    key="att_single_delete_btn",
                ):
                    target_idx = index_by_label[selected_del_lbl]
                    deleted_row = att_log_df.loc[target_idx]
                    updated_att = delete_driver_attendance(target_idx)
                    st.session_state["attendance_log_df"] = updated_att
                    log_dispatch_action(
                        f"Deleted attendance entry ({deleted_row.get('Infraction Type', '')}"
                        f" on {deleted_row.get('Date', '')}) for"
                        f" {deleted_row.get('Driver Name', '')}.",
                        username=st.session_state.get("user_name"),
                    )
                    st.toast("Attendance entry deleted!", icon="🗑️")
                    st.rerun()
