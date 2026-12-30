import datetime
import os

import pandas as pd
import streamlit as st

from core.config import (
    CLOSING_CHECKLIST_PATH,
    HISTORY_DIR,
    MASTER_FLEET_PATH,
    STORAGE_MODE,
    get_local_now,
    get_local_today,
)
from core.storage import get_gcs_bucket, load_dataframe_auto, safe_save_dataframe


def ensure_history_dir():
    if STORAGE_MODE == "LOCAL" and not os.path.exists(HISTORY_DIR):
        os.makedirs(HISTORY_DIR, exist_ok=True)


def cleanup_old_snapshots(days_to_keep=30):
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(
        days=days_to_keep
    )

    if STORAGE_MODE == "CLOUD":
        try:
            bucket = get_gcs_bucket()
            prefix = f"{HISTORY_DIR}/" if not HISTORY_DIR.endswith("/") else HISTORY_DIR
            blobs = bucket.list_blobs(prefix=prefix)
            for blob in blobs:
                if blob.name.endswith(".xlsx") and (
                    "roster_" in blob.name or "closing_checklist_" in blob.name
                ):
                    if blob.updated and blob.updated < cutoff:
                        blob.delete()
        except Exception as e:
            print(f"Error cleaning up GCS snapshots: {e}")
        return

    if os.path.exists(HISTORY_DIR):
        now = datetime.datetime.now()
        local_cutoff = datetime.timedelta(days=days_to_keep)
        for filename in os.listdir(HISTORY_DIR):
            if (
                filename.startswith("roster_")
                or filename.startswith("closing_checklist_")
            ) and filename.endswith(".xlsx"):
                filepath = os.path.join(HISTORY_DIR, filename)
                file_mtime = datetime.datetime.fromtimestamp(os.path.getmtime(filepath))
                if now - file_mtime > local_cutoff:
                    try:
                        os.remove(filepath)
                    except Exception as e:
                        print(f"Error purging old local snapshot {filename}: {e}")


def save_snapshot_file(roster_df, filename) -> bool:
    if roster_df is None or roster_df.empty:
        return False

    blob_path = f"{HISTORY_DIR}/{filename}"
    return safe_save_dataframe(roster_df, blob_path)


def save_daily_closing_checklist(closing_df) -> bool:
    if closing_df is None or closing_df.empty:
        return False

    ok = safe_save_dataframe(closing_df, CLOSING_CHECKLIST_PATH)
    date_stamp = get_local_now().strftime("%Y-%m-%d")
    snapshot_fname = f"closing_checklist_{date_stamp}.xlsx"
    save_snapshot_file(closing_df, snapshot_fname)
    return ok


def list_snapshot_files():
    if STORAGE_MODE == "CLOUD":
        try:
            bucket = get_gcs_bucket()
            prefix = f"{HISTORY_DIR}/" if not HISTORY_DIR.endswith("/") else HISTORY_DIR
            blobs = bucket.list_blobs(prefix=prefix)
            files = []
            for blob in blobs:
                fname = os.path.basename(blob.name)
                if fname.startswith("roster_") and fname.endswith(".xlsx"):
                    files.append(fname)
            return sorted(files, reverse=True)
        except Exception as e:
            print(f"Error reading GCS snapshots: {e}")
            return []

    if os.path.exists(HISTORY_DIR):
        return sorted(
            [
                f
                for f in os.listdir(HISTORY_DIR)
                if f.startswith("roster_") and f.endswith(".xlsx")
            ],
            reverse=True,
        )
    return []


def load_snapshot_file(filename):
    blob_path = f"{HISTORY_DIR}/{filename}"
    df = load_dataframe_auto(blob_path)
    if not df.empty:
        df_clean = df.fillna("").astype(str)
        df_clean = df_clean.replace(["nan", "NaN", "None", "<NA>"], "")
        for col in ["Phone ID", "Phone Number", "Van Bumper"]:
            if col in df_clean.columns:
                df_clean[col] = (
                    df_clean[col]
                    .str.strip()
                    .str.replace(r"\.0$", "", regex=True)
                )
        return df_clean
    return df


@st.cache_data(ttl=60, show_spinner=False)
def get_van_last_driven_dict():
    fleet_df = load_dataframe_auto(MASTER_FLEET_PATH)
    van_last_date = {}

    if fleet_df is not None and not fleet_df.empty:
        bumper_col = next(
            (
                c
                for c in fleet_df.columns
                if "bumper" in c.lower() or "vehicle" in c.lower() or "name" in c.lower()
            ),
            None,
        )
        date_col = next(
            (
                c
                for c in fleet_df.columns
                if "driven" in c.lower() or "date" in c.lower()
            ),
            None,
        )

        if bumper_col and date_col:
            for _, row in fleet_df.iterrows():
                b = str(row[bumper_col]).strip()
                d = str(row[date_col]).strip()
                if b and d and d.upper() not in ["NAN", "NONE", ""]:
                    try:
                        van_last_date[b] = pd.to_datetime(d).date()
                    except Exception:
                        continue

    return van_last_date


def update_van_last_driven(van_bumper, activity_date=None):
    from core.masters import load_local_fleet

    if not van_bumper or str(van_bumper).strip().upper() in [
        "NAN",
        "NONE",
        "",
        "UNASSIGNED",
        "N/A",
    ]:
        return

    if activity_date is None:
        activity_date = get_local_today().strftime("%Y-%m-%d")

    fleet_df = load_dataframe_auto(MASTER_FLEET_PATH)
    if fleet_df is not None and not fleet_df.empty:
        bumper_col = next(
            (
                c
                for c in fleet_df.columns
                if "bumper" in c.lower() or "vehicle" in c.lower() or "name" in c.lower()
            ),
            fleet_df.columns[0],
        )
        date_col = next(
            (
                c
                for c in fleet_df.columns
                if "driven" in c.lower() or "date" in c.lower()
            ),
            None,
        )

        if not date_col:
            date_col = "Last Driven"
            fleet_df[date_col] = ""
        else:
            fleet_df[date_col] = fleet_df[date_col].astype(object)

        mask = (
            fleet_df[bumper_col].astype(str).str.strip().str.upper()
            == str(van_bumper).strip().upper()
        )
        if mask.any():
            fleet_df.loc[mask, date_col] = activity_date
            if safe_save_dataframe(fleet_df, MASTER_FLEET_PATH, enforce_generation=True):
                load_local_fleet.clear()
                get_van_last_driven_dict.clear()
                if "fleet_df" in st.session_state:
                    st.session_state["fleet_df"] = load_local_fleet()


def update_vans_last_driven_bulk(van_bumpers, activity_date=None):
    """Updates 'Last Driven' for a list of van bumpers in a single GCS read/write."""
    from core.masters import load_local_fleet

    if not van_bumpers:
        return

    clean_bumpers = set()
    for v in van_bumpers:
        if v is None:
            continue
        s = str(v).strip().upper()
        if s.endswith(".0"):
            s = s[:-2]
        if s and s not in ["NAN", "NONE", "", "UNASSIGNED", "N/A"]:
            clean_bumpers.add(s)

    if not clean_bumpers:
        return

    if activity_date is None:
        activity_date = get_local_today().strftime("%Y-%m-%d")

    fleet_df = load_dataframe_auto(MASTER_FLEET_PATH)
    if fleet_df is None or fleet_df.empty:
        return

    bumper_col = next(
        (
            c
            for c in fleet_df.columns
            if "bumper" in c.lower() or "vehicle" in c.lower() or "name" in c.lower()
        ),
        fleet_df.columns[0],
    )
    date_col = next(
        (
            c
            for c in fleet_df.columns
            if "driven" in c.lower() or "date" in c.lower()
        ),
        None,
    )

    if not date_col:
        date_col = "Last Driven"
        fleet_df[date_col] = ""
    else:
        fleet_df[date_col] = fleet_df[date_col].astype(object)

    norm_series = (
        fleet_df[bumper_col]
        .astype(str)
        .str.strip()
        .str.upper()
        .str.replace(r"\.0$", "", regex=True)
    )
    mask = norm_series.isin(clean_bumpers)
    if mask.any():
        fleet_df.loc[mask, date_col] = activity_date
        if safe_save_dataframe(fleet_df, MASTER_FLEET_PATH, enforce_generation=True):
            load_local_fleet.clear()
            get_van_last_driven_dict.clear()
            if "fleet_df" in st.session_state:
                st.session_state["fleet_df"] = load_local_fleet()
