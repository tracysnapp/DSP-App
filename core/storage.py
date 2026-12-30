import io
import json
import os
import tempfile
import time

from google.api_core.exceptions import PreconditionFailed
from google.cloud import storage
import pandas as pd
import streamlit as st

from core.config import GCS_BUCKET_NAME, STORAGE_MODE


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


def read_gcs_dataframe(blob_path: str, dtype=None) -> pd.DataFrame:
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
            return pd.read_excel(buffer, dtype=dtype)
        return pd.read_csv(buffer, dtype=dtype)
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


def load_dataframe_auto(file_path: str, dtype=None) -> pd.DataFrame:
    if STORAGE_MODE == "CLOUD":
        return read_gcs_dataframe(file_path, dtype=dtype)

    if os.path.exists(file_path):
        try:
            return (
                pd.read_excel(file_path, dtype=dtype)
                if file_path.endswith((".xlsx", ".xls"))
                else pd.read_csv(file_path, dtype=dtype)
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
