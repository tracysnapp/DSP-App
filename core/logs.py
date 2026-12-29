import datetime

import pandas as pd
import streamlit as st

from core.config import (
    ATTENDANCE_LOG_PATH,
    INCIDENTS_LOG_PATH,
    RESCUES_LOG_PATH,
    get_local_now,
    get_local_today,
)
from core.masters import load_local_drivers
from core.storage import (
    _append_record_with_retry,
    load_dataframe_auto,
    safe_save_dataframe,
)


# ---------------------------------------------------------
# ATTENDANCE LOG MANAGERS
# ---------------------------------------------------------
@st.cache_data(ttl=10, show_spinner=False)
def load_local_attendance_log():
    df = load_dataframe_auto(ATTENDANCE_LOG_PATH)
    return (
        df.copy()
        if not df.empty
        else pd.DataFrame(
            columns=[
                "Date",
                "Driver Name",
                "Infraction Type",
                "Logged By",
                "Notes",
            ]
        )
    )


def save_driver_attendance(
    driver_name,
    infraction_type,
    logged_by,
    notes="",
    incident_date=None,
):
    if incident_date is None:
        date_str = get_local_today().strftime("%Y-%m-%d")
    elif isinstance(incident_date, (datetime.date, datetime.datetime, pd.Timestamp)):
        date_str = pd.to_datetime(incident_date).strftime("%Y-%m-%d")
    else:
        date_str = str(incident_date).strip()

    canonical_name = str(driver_name).strip()
    drivers_df = st.session_state.get("drivers_df")
    if drivers_df is None or drivers_df.empty:
        drivers_df = load_local_drivers()
    if (
        drivers_df is not None
        and not drivers_df.empty
        and "Driver Name" in drivers_df.columns
    ):
        match = drivers_df[
            drivers_df["Driver Name"].astype(str).str.strip().str.lower()
            == canonical_name.lower()
        ]
        if not match.empty:
            canonical_name = str(match.iloc[0]["Driver Name"]).strip()

    new_record = {
        "Date": date_str,
        "Driver Name": canonical_name,
        "Infraction Type": str(infraction_type).strip(),
        "Logged By": str(logged_by).strip(),
        "Notes": str(notes).strip(),
    }
    updated_df = _append_record_with_retry(
        ATTENDANCE_LOG_PATH,
        ["Date", "Driver Name", "Infraction Type", "Logged By", "Notes"],
        new_record,
    )
    load_local_attendance_log.clear()
    st.session_state["attendance_log_df"] = updated_df
    return updated_df


def delete_driver_attendance(row_idx):
    att_df = load_dataframe_auto(ATTENDANCE_LOG_PATH)
    if att_df is not None and not att_df.empty and 0 <= row_idx < len(att_df):
        att_df = att_df.drop(index=row_idx).reset_index(drop=True)
        if safe_save_dataframe(
            att_df, ATTENDANCE_LOG_PATH, allow_empty=True, enforce_generation=True
        ):
            load_local_attendance_log.clear()
            st.session_state["attendance_log_df"] = att_df
    return att_df


# ---------------------------------------------------------
# INCIDENTS LOG MANAGERS
# ---------------------------------------------------------
@st.cache_data(ttl=10, show_spinner=False)
def load_local_incidents_log():
    df = load_dataframe_auto(INCIDENTS_LOG_PATH)
    return (
        df.copy()
        if not df.empty
        else pd.DataFrame(
            columns=[
                "Date",
                "Driver Name",
                "Severity",
                "Category",
                "Infraction / Detail",
                "Van Bumper",
                "Logged By",
                "Notes",
            ]
        )
    )


def save_driver_incident(
    driver_name,
    severity,
    category,
    infraction_detail,
    van_bumper,
    logged_by,
    notes,
):
    new_record = {
        "Date": get_local_now().strftime("%Y-%m-%d %H:%M"),
        "Driver Name": str(driver_name).strip(),
        "Severity": str(severity).strip(),
        "Category": str(category).strip(),
        "Infraction / Detail": str(infraction_detail).strip(),
        "Van Bumper": str(van_bumper).strip(),
        "Logged By": str(logged_by).strip(),
        "Notes": str(notes).strip(),
    }
    updated_df = _append_record_with_retry(
        INCIDENTS_LOG_PATH,
        [
            "Date",
            "Driver Name",
            "Severity",
            "Category",
            "Infraction / Detail",
            "Van Bumper",
            "Logged By",
            "Notes",
        ],
        new_record,
    )
    load_local_incidents_log.clear()
    st.session_state["incidents_log_df"] = updated_df
    return updated_df


def update_driver_incident(
    row_idx,
    driver_name,
    severity,
    category,
    infraction_detail,
    van_bumper,
    logged_by,
    notes,
):
    incidents_df = load_dataframe_auto(INCIDENTS_LOG_PATH)
    if (
        incidents_df is not None
        and not incidents_df.empty
        and 0 <= row_idx < len(incidents_df)
    ):
        for col in incidents_df.columns:
            incidents_df[col] = incidents_df[col].astype(object)

        incidents_df.loc[row_idx, "Driver Name"] = str(driver_name).strip()
        incidents_df.loc[row_idx, "Severity"] = str(severity).strip()
        incidents_df.loc[row_idx, "Category"] = str(category).strip()
        incidents_df.loc[row_idx, "Infraction / Detail"] = str(infraction_detail).strip()
        incidents_df.loc[row_idx, "Van Bumper"] = str(van_bumper).strip()
        incidents_df.loc[row_idx, "Logged By"] = str(logged_by).strip()
        incidents_df.loc[row_idx, "Notes"] = str(notes).strip()

        if safe_save_dataframe(
            incidents_df, INCIDENTS_LOG_PATH, enforce_generation=True
        ):
            load_local_incidents_log.clear()
            st.session_state["incidents_log_df"] = incidents_df
    return incidents_df


def delete_driver_incident(row_idx):
    incidents_df = load_dataframe_auto(INCIDENTS_LOG_PATH)
    if (
        incidents_df is not None
        and not incidents_df.empty
        and 0 <= row_idx < len(incidents_df)
    ):
        incidents_df = incidents_df.drop(index=row_idx).reset_index(drop=True)
        if safe_save_dataframe(
            incidents_df, INCIDENTS_LOG_PATH, allow_empty=True, enforce_generation=True
        ):
            load_local_incidents_log.clear()
            st.session_state["incidents_log_df"] = incidents_df
    return incidents_df


# ---------------------------------------------------------
# RESCUES LOG MANAGERS
# ---------------------------------------------------------
@st.cache_data(ttl=10, show_spinner=False)
def load_local_rescues_log():
    df = load_dataframe_auto(RESCUES_LOG_PATH)
    if not df.empty:
        if "Rescuer Type" not in df.columns:
            df["Rescuer Type"] = "Route Driver (Completed Route)"
        if "Penalize Rescued" not in df.columns:
            df["Penalize Rescued"] = (
                df["Reason"]
                .astype(str)
                .str.lower()
                .str.contains("behind on route|behind|slow", na=False)
            )
        else:
            df["Penalize Rescued"] = df["Penalize Rescued"].fillna(False).astype(bool)
        return df.copy()
    return pd.DataFrame(
        columns=[
            "Date",
            "Rescued Driver",
            "Rescuer Driver",
            "Rescuer Type",
            "Reason",
            "Penalize Rescued",
            "Logged By",
            "Notes",
        ]
    )


def save_driver_rescue(
    rescued_driver,
    rescuer_driver,
    rescuer_type,
    reason,
    logged_by,
    notes,
    penalize_rescued=None,
):
    if penalize_rescued is None:
        penalize_rescued = any(
            k in str(reason).lower() for k in ["behind on route", "behind", "slow"]
        )
    new_record = {
        "Date": get_local_now().strftime("%Y-%m-%d %H:%M"),
        "Rescued Driver": str(rescued_driver).strip(),
        "Rescuer Driver": str(rescuer_driver).strip(),
        "Rescuer Type": str(rescuer_type).strip(),
        "Reason": str(reason).strip(),
        "Penalize Rescued": bool(penalize_rescued),
        "Logged By": str(logged_by).strip(),
        "Notes": str(notes).strip(),
    }
    updated_df = _append_record_with_retry(
        RESCUES_LOG_PATH,
        [
            "Date",
            "Rescued Driver",
            "Rescuer Driver",
            "Rescuer Type",
            "Reason",
            "Penalize Rescued",
            "Logged By",
            "Notes",
        ],
        new_record,
    )
    load_local_rescues_log.clear()
    return updated_df


def update_driver_rescue(
    row_idx,
    rescued_driver,
    rescuer_driver,
    rescuer_type,
    reason,
    logged_by,
    notes,
    penalize_rescued=None,
):
    rescues_df = load_dataframe_auto(RESCUES_LOG_PATH)
    if rescues_df is not None and not rescues_df.empty and 0 <= row_idx < len(rescues_df):
        if penalize_rescued is None:
            penalize_rescued = any(
                k in str(reason).lower() for k in ["behind on route", "behind", "slow"]
            )
        for col in rescues_df.columns:
            rescues_df[col] = rescues_df[col].astype(object)

        rescues_df.loc[row_idx, "Rescued Driver"] = str(rescued_driver).strip()
        rescues_df.loc[row_idx, "Rescuer Driver"] = str(rescuer_driver).strip()
        rescues_df.loc[row_idx, "Rescuer Type"] = str(rescuer_type).strip()
        rescues_df.loc[row_idx, "Reason"] = str(reason).strip()
        rescues_df.loc[row_idx, "Penalize Rescued"] = bool(penalize_rescued)
        rescues_df.loc[row_idx, "Logged By"] = str(logged_by).strip()
        rescues_df.loc[row_idx, "Notes"] = str(notes).strip()

        if safe_save_dataframe(
            rescues_df, RESCUES_LOG_PATH, enforce_generation=True
        ):
            load_local_rescues_log.clear()
    return rescues_df


def delete_driver_rescue(row_idx):
    rescues_df = load_dataframe_auto(RESCUES_LOG_PATH)
    if rescues_df is not None and not rescues_df.empty and 0 <= row_idx < len(rescues_df):
        rescues_df = rescues_df.drop(index=row_idx).reset_index(drop=True)
        if safe_save_dataframe(
            rescues_df, RESCUES_LOG_PATH, allow_empty=True, enforce_generation=True
        ):
            load_local_rescues_log.clear()
    return rescues_df
