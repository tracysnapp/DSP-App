import datetime
import io
import json
import logging
import os
import tempfile
import time
from zoneinfo import ZoneInfo

from google.api_core.exceptions import PreconditionFailed
from google.cloud import storage
import pandas as pd
import streamlit as st

try:
    from dotenv import load_dotenv
    load_dotenv(override=False)
except ImportError:
    pass

# ---------------------------------------------------------
# TIMEZONE HELPERS (STATION DDK6 / ENTERPRISE - CENTRAL TIME)
# ---------------------------------------------------------
LOCAL_TZ = ZoneInfo("America/Chicago")


def get_local_now() -> datetime.datetime:
    """Returns timezone-aware current datetime in America/Chicago."""
    return datetime.datetime.now(LOCAL_TZ)


def get_local_today() -> datetime.date:
    """Returns current calendar date in America/Chicago."""
    return get_local_now().date()


def get_local_date() -> datetime.date:
    """Alias for get_local_today() returning current calendar date in America/Chicago."""
    return get_local_today()


# ---------------------------------------------------------
# CONFIGURATION & STORAGE ABSTRACTION
# ---------------------------------------------------------
K_SERVICE = os.getenv("K_SERVICE")
if K_SERVICE:
    STORAGE_MODE = "CLOUD"
else:
    STORAGE_MODE = os.getenv("STORAGE_MODE", "CLOUD").upper()

GCS_BUCKET_NAME = os.getenv("GCS_BUCKET_NAME", "dsp-app-storage")

MASTER_FLEET_PATH = os.getenv("MASTER_FLEET_PATH", "master_fleet.xlsx")
MASTER_PHONES_PATH = os.getenv("MASTER_PHONES_PATH", "master_phones.xlsx")
CLOSING_CHECKLIST_PATH = os.getenv("CLOSING_CHECKLIST_PATH", "closing_checklist_log.xlsx")
ACCESS_CODES_PATH = os.getenv("ACCESS_CODES_PATH", "access_codes.xlsx")
MASTER_DRIVERS_PATH = os.getenv("MASTER_DRIVERS_PATH", "master_drivers.xlsx")
SCHEDULES_DIR = os.getenv("SCHEDULES_DIR", "schedules")
ROSTERS_1730_DIR = os.getenv("ROSTERS_1730_DIR", "rosters_1730")
LONG_RANGE_PTO_PATH = os.getenv("LONG_RANGE_PTO_PATH", "long_range_pto.xlsx")
WEEKLY_TARGETS_PATH = os.getenv("WEEKLY_TARGETS_PATH", "weekly_targets.json")
STANDING_SCHEDULES_PATH = os.getenv("STANDING_SCHEDULES_PATH", "standing_schedules.json")
SCORECARDS_PATH = os.getenv("SCORECARDS_PATH", "master_scorecards.xlsx")
ATTENDANCE_LOG_PATH = os.getenv("ATTENDANCE_LOG_PATH", "attendance_log.xlsx")
INCIDENTS_LOG_PATH = os.getenv("INCIDENTS_LOG_PATH", "master_incidents.xlsx")
RESCUES_LOG_PATH = os.getenv("RESCUES_LOG_PATH", "master_rescues.xlsx")
HISTORY_DIR = os.getenv("HISTORY_DIR", "history")
LOG_FILE_PATH = os.getenv("DISPATCH_LOG_PATH", "dispatch_audit.log")
DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "")

ADMIN_USER = os.getenv("ADMIN_USER", "admin")
ADMIN_PASS = os.getenv("ADMIN_PASS")
DISPATCH_USER = os.getenv("DISPATCH_USER", "dispatch")
DISPATCH_PASS = os.getenv("DISPATCH_PASS")
APP_ACCESS_PIN = os.getenv("APP_ACCESS_PIN", "").strip()
REQUIRE_LOGIN = os.getenv("REQUIRE_LOGIN", "false").strip().lower() in ("1", "true", "yes")

USER_CREDENTIALS = {
    ADMIN_USER: {
        "password": ADMIN_PASS if ADMIN_PASS else "jna2026!",
        "role": "Admin",
        "name": "Operations Manager",
    },
    DISPATCH_USER: {
        "password": DISPATCH_PASS if DISPATCH_PASS else "ddk6dispatch",
        "role": "Dispatcher",
        "name": "Dispatch Desk",
    },
}

# ---------------------------------------------------------
# LOGGING SETUP
# ---------------------------------------------------------
class LocalTimeFormatter(logging.Formatter):
    def formatTime(self, record, datefmt=None):
        dt = datetime.datetime.fromtimestamp(record.created, tz=LOCAL_TZ)
        if datefmt:
            return dt.strftime(datefmt)
        return dt.isoformat()


_handler = (
    logging.FileHandler(LOG_FILE_PATH)
    if STORAGE_MODE == "LOCAL"
    else logging.StreamHandler()
)
_handler.setFormatter(
    LocalTimeFormatter(
        fmt="%(asctime)s [%(levelname)s] (User: %(user)s) - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
)
_root_logger = logging.getLogger("DispatchAudit")
_root_logger.setLevel(logging.INFO)
if not _root_logger.handlers:
    _root_logger.addHandler(_handler)


def log_dispatch_action(action_msg, username="System"):
    """Logs dispatch operations with Central Time timestamps."""
    _root_logger.info(action_msg, extra={"user": username or "System"})


# ---------------------------------------------------------
# GOOGLE CLOUD STORAGE HELPERS WITH OPTIMISTIC LOCKING
# ---------------------------------------------------------
class ConcurrentWriteError(Exception):
    """Raised when a GCS object was modified by another session before save."""


@st.cache_resource
def get_gcs_client():
    return storage.Client()


def get_gcs_bucket():
    client = get_gcs_client()
    return client.bucket(GCS_BUCKET_NAME)


def _record_blob_generation(blob_path: str, generation):
    try:
        if "gcs_generations" not in st.session_state:
            st.session_state["gcs_generations"] = {}
        st.session_state["gcs_generations"][blob_path] = generation
    except Exception:
        pass


def _get_recorded_generation(blob_path: str):
    try:
        return st.session_state.get("gcs_generations", {}).get(blob_path)
    except Exception:
        return None


def read_gcs_dataframe(blob_path: str) -> pd.DataFrame:
    try:
        bucket = get_gcs_bucket()
        blob = bucket.blob(blob_path)
        if not blob.exists():
            _record_blob_generation(blob_path, 0)
            return pd.DataFrame()

        blob.reload()
        _record_blob_generation(blob_path, blob.generation)
        content = blob.download_as_bytes()
        buffer = io.BytesIO(content)
        if blob_path.endswith((".xlsx", ".xls")):
            return pd.read_excel(buffer)
        return pd.read_csv(buffer)
    except Exception as e:
        print(f"Error reading {blob_path} from GCS: {e}")
        return pd.DataFrame()


def save_gcs_dataframe(
    df: pd.DataFrame,
    blob_path: str,
    if_generation_match=None,
) -> bool:
    if df is None:
        return False

    bucket = get_gcs_bucket()
    blob = bucket.blob(blob_path)
    buffer = io.BytesIO()

    if blob_path.endswith((".xlsx", ".xls")):
        with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
            df.to_excel(writer, index=False)
        content_type = (
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
    else:
        df.to_csv(buffer, index=False)
        content_type = "text/csv"

    upload_kwargs = {"content_type": content_type}
    if if_generation_match is not None:
        upload_kwargs["if_generation_match"] = if_generation_match

    try:
        blob.upload_from_string(buffer.getvalue(), **upload_kwargs)
        blob.reload()
        _record_blob_generation(blob_path, blob.generation)
        return True
    except PreconditionFailed as e:
        raise ConcurrentWriteError(
            f"Another user updated '{blob_path}' while you were editing."
        ) from e


def safe_save_dataframe(
    df,
    file_path,
    allow_empty=False,
    enforce_generation=False,
) -> bool:
    """
    Saves a DataFrame to GCS or local disk.
    Returns True on success, False on failure (surfacing errors in Streamlit UI).
    """
    if df is None or (df.empty and not allow_empty):
        return False

    if STORAGE_MODE == "CLOUD":
        gen = _get_recorded_generation(file_path) if enforce_generation else None
        try:
            return save_gcs_dataframe(df, file_path, if_generation_match=gen)
        except ConcurrentWriteError as cw_err:
            try:
                st.error(
                    f"⚠️ Save conflict on `{file_path}`: {cw_err} "
                    "Click **Sync Cloud** in the sidebar to load the latest version before saving."
                )
            except Exception:
                pass
            return False
        except Exception as e:
            print(f"Error saving {file_path} to GCS: {e}")
            try:
                st.error(f"❌ Cloud save failed for `{file_path}`: {e}")
            except Exception:
                pass
            return False

    dir_name = os.path.dirname(file_path)
    if dir_name and not os.path.exists(dir_name):
        os.makedirs(dir_name, exist_ok=True)

    ext = os.path.splitext(file_path)[1].lower()
    with tempfile.NamedTemporaryFile(
        delete=False, suffix=ext, dir=dir_name if dir_name else "."
    ) as tmp:
        tmp_path = tmp.name

    try:
        if ext in [".xlsx", ".xls"]:
            df.to_excel(tmp_path, index=False)
        else:
            df.to_csv(tmp_path, index=False)
        os.replace(tmp_path, file_path)
        return True
    except Exception as e:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        try:
            st.error(f"❌ Local save failed for `{file_path}`: {e}")
        except Exception:
            pass
        return False


def load_dataframe_auto(file_path: str) -> pd.DataFrame:
    if STORAGE_MODE == "CLOUD":
        return read_gcs_dataframe(file_path)

    if os.path.exists(file_path):
        try:
            return (
                pd.read_excel(file_path)
                if file_path.endswith((".xlsx", ".xls"))
                else pd.read_csv(file_path)
            )
        except Exception as e:
            print(f"Error reading local file {file_path}: {e}")
    return pd.DataFrame()


def load_json_auto(file_path: str) -> dict:
    if STORAGE_MODE == "CLOUD":
        try:
            bucket = get_gcs_bucket()
            blob = bucket.blob(file_path)
            if not blob.exists():
                _record_blob_generation(file_path, 0)
                return {}
            blob.reload()
            _record_blob_generation(file_path, blob.generation)
            return json.loads(blob.download_as_text())
        except Exception as e:
            print(f"Error reading JSON {file_path} from GCS: {e}")
            return {}

    if os.path.exists(file_path):
        try:
            with open(file_path, "r") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def save_json_auto(data: dict, file_path: str, enforce_generation=False) -> bool:
    if STORAGE_MODE == "CLOUD":
        try:
            bucket = get_gcs_bucket()
            blob = bucket.blob(file_path)
            upload_kwargs = {"content_type": "application/json"}
            if enforce_generation:
                gen = _get_recorded_generation(file_path)
                if gen is not None:
                    upload_kwargs["if_generation_match"] = gen
            blob.upload_from_string(json.dumps(data, indent=2), **upload_kwargs)
            blob.reload()
            _record_blob_generation(file_path, blob.generation)
            return True
        except PreconditionFailed:
            try:
                st.error(
                    f"⚠️ Save conflict on `{file_path}`: another user updated it. "
                    "Click **Sync Cloud** to refresh."
                )
            except Exception:
                pass
            return False
        except Exception as e:
            print(f"Error saving JSON {file_path} to GCS: {e}")
            try:
                st.error(f"❌ Cloud save failed for `{file_path}`: {e}")
            except Exception:
                pass
            return False

    dir_name = os.path.dirname(file_path)
    if dir_name and not os.path.exists(dir_name):
        os.makedirs(dir_name, exist_ok=True)
    with open(file_path, "w") as f:
        json.dump(data, f, indent=2)
    return True


# ---------------------------------------------------------
# AUTHENTICATION & HISTORY MANAGERS
# ---------------------------------------------------------
def authenticate_user(username, password):
    u_clean = str(username).strip()
    p_clean = str(password).strip()

    if u_clean in USER_CREDENTIALS:
        expected_pass = USER_CREDENTIALS[u_clean]["password"]
        if expected_pass and p_clean == str(expected_pass).strip():
            log_dispatch_action(
                f"User '{u_clean}' signed into Command Center workspace.",
                username=u_clean,
            )
            return (
                True,
                USER_CREDENTIALS[u_clean]["role"],
                USER_CREDENTIALS[u_clean]["name"],
            )
    return False, None, None


def verify_access_pin(pin_input: str) -> bool:
    if not APP_ACCESS_PIN:
        return True
    return str(pin_input).strip() == APP_ACCESS_PIN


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
        return df_clean.replace(["nan", "NaN", "None", "<NA>"], "")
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
    df = load_dataframe_auto(MASTER_DRIVERS_PATH)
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


# ---------------------------------------------------------
# 17:30 SOFT-FINALIZED ROSTER STORAGE (STANDALONE DOCUMENT)
# ---------------------------------------------------------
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
            if col not in ["Rank", "Other Shifts", "Base Score", "30d Att Penalty", "Effective Score"]:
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


# ---------------------------------------------------------
# ATOMIC APPEND HELPER FOR CONCURRENT LOGS
# ---------------------------------------------------------
def _append_record_with_retry(
    file_path: str,
    columns: list,
    new_record: dict,
    max_retries: int = 3,
) -> pd.DataFrame:
    """
    Re-reads the latest GCS object right before appending and uses GCS
    generation preconditions with automatic retry so concurrent log entries
    from multiple dispatchers are never overwritten.
    """
    for attempt in range(max_retries):
        current_df = load_dataframe_auto(file_path)
        if current_df.empty:
            current_df = pd.DataFrame(columns=columns)

        updated_df = pd.concat(
            [current_df, pd.DataFrame([new_record])], ignore_index=True
        )

        if STORAGE_MODE != "CLOUD":
            safe_save_dataframe(updated_df, file_path, allow_empty=True)
            return updated_df

        gen = _get_recorded_generation(file_path)
        try:
            save_gcs_dataframe(updated_df, file_path, if_generation_match=gen)
            return updated_df
        except ConcurrentWriteError:
            if attempt == max_retries - 1:
                st.error(
                    f"⚠️ High concurrency on `{file_path}`. Please submit again."
                )
                return current_df
            time.sleep(0.25 * (attempt + 1))

    return load_dataframe_auto(file_path)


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
    if incidents_df is not None and not incidents_df.empty and 0 <= row_idx < len(incidents_df):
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
    if incidents_df is not None and not incidents_df.empty and 0 <= row_idx < len(incidents_df):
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
            df["Penalize Rescued"] = df["Reason"].astype(str).str.lower().str.contains(
                "behind on route|behind|slow", na=False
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
