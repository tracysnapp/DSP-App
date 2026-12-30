import pandas as pd
import streamlit as st

from core.config import (
    ACCESS_CODES_PATH,
    LONG_RANGE_PTO_PATH,
    MASTER_DRIVERS_PATH,
    MASTER_FLEET_PATH,
    MASTER_PHONES_PATH,
    ROSTERS_1730_DIR,
    SCHEDULES_DIR,
    SCORECARDS_PATH,
    STANDING_SCHEDULES_PATH,
    WEEKLY_TARGETS_PATH,
)
from core.storage import (
    load_dataframe_auto,
    load_json_auto,
    safe_save_dataframe,
    save_json_auto,
)


def process_access_data(access_df):
    if access_df is None or access_df.empty:
        return pd.DataFrame(columns=["Location", "Code", "Special Instructions"])

    df = access_df.copy()
    loc_col = next(
        (
            c
            for c in df.columns
            if "location" in str(c).lower()
            or "address" in str(c).lower()
            or "building" in str(c).lower()
        ),
        df.columns[0],
    )
    code_col = next(
        (
            c
            for c in df.columns
            if "code" in str(c).lower() or "gate" in str(c).lower() or "pin" in str(c).lower()
        ),
        df.columns[1] if len(df.columns) > 1 else df.columns[0],
    )
    notes_col = next(
        (
            c
            for c in df.columns
            if "instruction" in str(c).lower()
            or "note" in str(c).lower()
            or "remark" in str(c).lower()
        ),
        df.columns[2] if len(df.columns) > 2 else df.columns[0],
    )

    out_df = pd.DataFrame()
    out_df["Location"] = df[loc_col].fillna("").astype(str).str.strip()
    out_df["Code"] = df[code_col].fillna("").astype(str).str.strip()
    out_df["Special Instructions"] = df[notes_col].fillna("").astype(str).str.strip()
    return out_df


@st.cache_data(ttl=60, show_spinner=False)
def load_local_fleet() -> pd.DataFrame:
    df = load_dataframe_auto(MASTER_FLEET_PATH)
    if not df.empty:
        try:
            from modules.fleet import process_fleet_data

            return process_fleet_data(df).copy()
        except Exception as e:
            print(f"Error processing fleet data: {e}")
    return pd.DataFrame()


@st.cache_data(ttl=60, show_spinner=False)
def load_local_phones() -> pd.DataFrame:
    df = load_dataframe_auto(MASTER_PHONES_PATH)
    if not df.empty:
        try:
            from modules.fleet import process_phone_data

            return process_phone_data(df).copy()
        except Exception as e:
            print(f"Error processing phone data: {e}")
    return pd.DataFrame()


@st.cache_data(ttl=60, show_spinner=False)
def load_local_drivers() -> pd.DataFrame:
    df = load_dataframe_auto(
        MASTER_DRIVERS_PATH,
        dtype={"Discord_ID": str, "Scorecard_Thread_ID": str},
    )
    if not df.empty:
        try:
            from modules.fleet import process_driver_data

            return process_driver_data(df).copy()
        except Exception as e:
            print(f"Error processing driver data: {e}")
    return pd.DataFrame(
        columns=[
            "Driver Name",
            "Transporter ID",
            "Phone Number",
            "Status",
            "Role",
            "Hire Date",
            "Preferred Shifts",
            "Overall Score",
            "Standing",
        ]
    )


def get_week_schedule_path(year: int, week_num: int) -> str:
    return f"{SCHEDULES_DIR}/schedule_{int(year)}_W{int(week_num):02d}.xlsx"


@st.cache_data(ttl=60, show_spinner=False)
def load_local_schedule(year: int = None, week_num: int = None):
    empty_df = pd.DataFrame(
        columns=["Driver Name", "Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
    )
    if year is None or week_num is None:
        return empty_df

    week_path = get_week_schedule_path(year, week_num)
    df = load_dataframe_auto(week_path)

    # One-time fallback check for schedules saved prior to the +1 Amazon week number fix
    if df.empty:
        if int(week_num) > 1:
            legacy_path = get_week_schedule_path(int(year), int(week_num) - 1)
            df = load_dataframe_auto(legacy_path)
        elif int(week_num) == 1:
            for prev_wk in (53, 52):
                legacy_path = get_week_schedule_path(int(year) - 1, prev_wk)
                df = load_dataframe_auto(legacy_path)
                if not df.empty:
                    break

    if not df.empty:
        try:
            if "Driver Name" in df.columns:
                df["first_name"] = (
                    df["Driver Name"]
                    .astype(str)
                    .str.strip()
                    .str.split()
                    .str[0]
                    .str.upper()
                )
                df = (
                    df.sort_values(
                        by=["first_name", "Driver Name"], ascending=[True, True]
                    )
                    .drop(columns=["first_name"])
                    .reset_index(drop=True)
                )
            return df.copy()
        except Exception:
            pass
    return empty_df


def save_weekly_schedule_to_storage(df: pd.DataFrame, year: int, week_num: int) -> bool:
    if df is None or df.empty or year is None or week_num is None:
        return False
    ok = safe_save_dataframe(df, get_week_schedule_path(year, week_num))
    load_local_schedule.clear()
    return ok


def get_1730_roster_path(target_date_iso: str) -> str:
    clean_date = str(target_date_iso).strip()
    return f"{ROSTERS_1730_DIR}/roster_1730_{clean_date}.xlsx"


@st.cache_data(ttl=60, show_spinner=False)
def load_1730_roster_from_storage(target_date_iso: str) -> pd.DataFrame:
    if not target_date_iso:
        return pd.DataFrame()
    df = load_dataframe_auto(get_1730_roster_path(target_date_iso))
    if not df.empty:
        for col in df.columns:
            if col not in [
                "Rank",
                "Other Shifts",
                "Base Score",
                "30d Att Penalty",
                "Effective Score",
            ]:
                df[col] = (
                    df[col]
                    .fillna("")
                    .astype(str)
                    .replace(["nan", "NaN", "None", "<NA>"], "")
                )
        return df.copy()
    return pd.DataFrame()


def save_1730_roster_to_storage(plan_df: pd.DataFrame, target_date_iso: str) -> bool:
    if plan_df is None or plan_df.empty or not target_date_iso:
        return False
    ok = safe_save_dataframe(plan_df, get_1730_roster_path(target_date_iso))
    load_1730_roster_from_storage.clear()
    return ok


@st.cache_data(ttl=60, show_spinner=False)
def load_long_range_pto_storage() -> pd.DataFrame:
    df = load_dataframe_auto(LONG_RANGE_PTO_PATH)
    if not df.empty:
        for col in df.columns:
            df[col] = (
                df[col]
                .fillna("")
                .astype(str)
                .replace(["nan", "NaN", "None", "<NA>"], "")
            )
        return df.copy()

    return pd.DataFrame(
        columns=[
            "Driver Name",
            "Start Date",
            "End Date",
            "Category",
            "Reason / Notes",
        ]
    )


def save_long_range_pto_storage(df: pd.DataFrame) -> bool:
    clean_df = df.copy()
    for col in clean_df.columns:
        clean_df[col] = (
            clean_df[col]
            .fillna("")
            .astype(str)
            .replace(["nan", "NaN", "None", "<NA>"], "")
        )
    ok = safe_save_dataframe(
        clean_df, LONG_RANGE_PTO_PATH, allow_empty=True, enforce_generation=True
    )
    load_long_range_pto_storage.clear()
    return ok


@st.cache_data(ttl=60, show_spinner=False)
def load_weekly_targets_storage() -> dict:
    data = load_json_auto(WEEKLY_TARGETS_PATH)
    return data if isinstance(data, dict) else {}


def save_weekly_targets_storage(targets_dict: dict) -> bool:
    ok = save_json_auto(targets_dict, WEEKLY_TARGETS_PATH, enforce_generation=True)
    load_weekly_targets_storage.clear()
    return ok


@st.cache_data(ttl=60, show_spinner=False)
def load_standing_schedules_storage() -> dict:
    data = load_json_auto(STANDING_SCHEDULES_PATH)
    return data if isinstance(data, dict) else {}


def save_standing_schedules_storage(rules_dict: dict) -> bool:
    ok = save_json_auto(rules_dict, STANDING_SCHEDULES_PATH, enforce_generation=True)
    load_standing_schedules_storage.clear()
    return ok


@st.cache_data(ttl=60, show_spinner=False)
def load_local_scorecards() -> pd.DataFrame:
    df = load_dataframe_auto(SCORECARDS_PATH)
    return df.copy() if not df.empty else pd.DataFrame()


@st.cache_data(ttl=60, show_spinner=False)
def load_local_access_codes() -> pd.DataFrame:
    df = load_dataframe_auto(ACCESS_CODES_PATH)
    if not df.empty:
        try:
            return process_access_data(df).copy()
        except Exception:
            pass
    return pd.DataFrame(columns=["Location", "Code", "Special Instructions"])


def save_access_codes_storage(df: pd.DataFrame) -> bool:
    clean_df = process_access_data(df)
    ok = safe_save_dataframe(
        clean_df, ACCESS_CODES_PATH, allow_empty=True, enforce_generation=True
    )
    if ok:
        load_local_access_codes.clear()
        st.session_state["access_df"] = clean_df
    return ok
