import datetime
import re
import pandas as pd

from .common import _amazon_week_to_month_info, normalize_name


def _parse_cortex_time_to_minutes(val):
    """
    Parses Cortex time strings like '6:20pm', '10:31am', or 'Dec 29 3:01am'
    into minutes from midnight. Returns None if unparseable or 'Missing'.
    """
    if pd.isna(val):
        return None
    s = str(val).strip()
    if not s or s.lower() in ["missing", "nan", "none", "null", "<na>"]:
        return None
    m = re.search(r"(\d{1,2}):(\d{2})\s*([ap]m)", s, flags=re.IGNORECASE)
    if not m:
        return None
    hour = int(m.group(1))
    minute = int(m.group(2))
    ampm = m.group(3).lower()
    if ampm == "pm" and hour != 12:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0
    return hour * 60 + minute


def _compute_return_stem_minutes(last_stop_val, sign_out_val):
    """
    Computes Return Stem duration in minutes (App sign out - Last stop execution time).
    Guards against forgotten/next-day sign-outs by returning None if negative or > 180 min.
    """
    if pd.isna(last_stop_val) or pd.isna(sign_out_val):
        return None
    ls_str = str(last_stop_val).strip()
    so_str = str(sign_out_val).strip()
    if any(x.lower() in ["missing", "nan", "none", ""] for x in (ls_str, so_str)):
        return None

    has_date_so = bool(re.match(r"^[A-Za-z]{3}\s+\d{1,2}\s+", so_str))
    has_date_ls = bool(re.match(r"^[A-Za-z]{3}\s+\d{1,2}\s+", ls_str))
    if has_date_so and not has_date_ls:
        return None

    ls_min = _parse_cortex_time_to_minutes(ls_str)
    so_min = _parse_cortex_time_to_minutes(so_str)
    if ls_min is None or so_min is None:
        return None

    diff = so_min - ls_min
    if diff < 0 or diff > 180:
        return None
    return float(diff)


def _extract_date_from_itinerary_file(df, filename: str):
    """Tries to pull a single date from the filename or common Cortex date columns."""
    m = re.search(r"(\d{4})[-_](\d{2})[-_](\d{2})", str(filename))
    if m:
        try:
            return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            pass

    for col in df.columns:
        if "date" in str(col).lower():
            parsed = pd.to_datetime(df[col], errors="coerce").dropna()
            if not parsed.empty:
                return parsed.mode().iloc[0].date()
    return None


def inspect_itinerary_files(itinerary_files, expected_week_str: str = None):
    """
    Validates uploaded daily Cortex itinerary files against the target Amazon week.
    Returns (valid_frames, report_dict).
    """
    report = {
        "files_seen": 0,
        "files_valid": 0,
        "duplicate_files": [],
        "out_of_week_files": [],
        "undated_files": [],
        "dates_found": [],
        "missing_dates": [],
        "duplicate_rows_dropped": 0,
        "week_start": None,
        "week_end": None,
    }

    if not itinerary_files:
        return [], report

    if not isinstance(itinerary_files, (list, tuple)):
        itinerary_files = [itinerary_files]

    w_start = w_end = None
    if expected_week_str:
        _, _, w_start, w_end = _amazon_week_to_month_info(expected_week_str)
        report["week_start"] = w_start
        report["week_end"] = w_end

    seen_dates_by_file = set()
    valid_frames = []
    dates_found = set()

    for f in itinerary_files:
        if f is None:
            continue
        report["files_seen"] += 1
        fname = str(getattr(f, "name", f))

        try:
            if isinstance(f, str):
                df = (
                    pd.read_csv(f, na_values=["Missing", "missing"])
                    if f.lower().endswith(".csv")
                    else pd.read_excel(f, na_values=["Missing", "missing"])
                )
            else:
                f.seek(0)
                df = (
                    pd.read_csv(f, na_values=["Missing", "missing"])
                    if fname.lower().endswith(".csv")
                    else pd.read_excel(f, na_values=["Missing", "missing"])
                )
        except Exception:
            try:
                f.seek(0)
                df = pd.read_csv(f, na_values=["Missing", "missing"])
            except Exception:
                continue

        if df is None or df.empty:
            continue

        df.columns = [str(c).strip() for c in df.columns]
        file_date = _extract_date_from_itinerary_file(df, fname)

        if file_date is None:
            report["undated_files"].append(fname)
        else:
            if w_start and w_end and not (w_start <= file_date <= w_end):
                report["out_of_week_files"].append(f"{fname} ({file_date})")
                continue

            if file_date in seen_dates_by_file:
                report["duplicate_files"].append(f"{fname} ({file_date})")
            else:
                seen_dates_by_file.add(file_date)
                dates_found.add(file_date)

        df["_Itin_Date"] = str(file_date) if file_date else ""
        valid_frames.append(df)
        report["files_valid"] += 1

    report["dates_found"] = sorted(dates_found)
    if w_start and w_end:
        expected_days = {w_start + datetime.timedelta(days=i) for i in range(7)}
        report["missing_dates"] = sorted(expected_days - dates_found)

    return valid_frames, report


def parse_itinerary_files(itinerary_files, expected_week_str: str = None, return_report: bool = False):
    """
    Parses one or more Cortex daily Itineraries_DDK6_*.xlsx / .csv exports.
    - Validates file dates against the target Amazon week (if provided).
    - Deduplicates duplicate day-files and duplicate (date, Transporter Id, Route code) rows.
    - Filters out sweeper/rescuer rows (blank Planned outbound stem or '|' in Route code).
    - Caps extreme outlier projected overtime values (> 360 or < -360 min) to NaN.
    - Aggregates weekly pace metrics per Transporter Id (and normalized Driver Name fallback).
    """
    frames, report = inspect_itinerary_files(itinerary_files, expected_week_str=expected_week_str)
    if not frames:
        empty_df = pd.DataFrame()
        return (empty_df, report) if return_report else empty_df

    raw = pd.concat(frames, ignore_index=True)

    dedup_cols = [c for c in ["_Itin_Date", "Transporter Id", "Route code"] if c in raw.columns]
    if dedup_cols:
        before_cnt = len(raw)
        raw = raw.drop_duplicates(subset=dedup_cols, keep="last").reset_index(drop=True)
        report["duplicate_rows_dropped"] = before_cnt - len(raw)

    if "Progress Status" in raw.columns:
        status_upper = raw["Progress Status"].astype(str).str.strip().str.upper()
        if (status_upper == "COMPLETE").any():
            raw = raw[status_upper == "COMPLETE"].copy()

    if "Planned outbound stem" in raw.columns:
        raw = raw[raw["Planned outbound stem"].notna()].copy()
    if "Route code" in raw.columns:
        raw = raw[~raw["Route code"].astype(str).str.contains(r"\|", na=False)].copy()

    if raw.empty:
        empty_df = pd.DataFrame()
        return (empty_df, report) if return_report else empty_df

    raw["Transporter Id"] = (
        raw["Transporter Id"].astype(str).str.strip()
        if "Transporter Id" in raw.columns
        else ""
    )
    raw["Driver_Norm"] = (
        raw["Driver name"].apply(normalize_name)
        if "Driver name" in raw.columns
        else ""
    )

    def _num(col):
        if col not in raw.columns:
            return pd.Series([float("nan")] * len(raw), index=raw.index)
        return pd.to_numeric(raw[col], errors="coerce")

    raw["SPH"] = _num("cortex_avg_pace_stops_per_hour")
    raw["Overtime_Min"] = _num("projected overtime duration (minutes)")
    raw.loc[(raw["Overtime_Min"] > 360) | (raw["Overtime_Min"] < -360), "Overtime_Min"] = float("nan")

    raw["Dep_Diff_Min"] = _num("Departure time difference")
    raw.loc[(raw["Dep_Diff_Min"] > 180) | (raw["Dep_Diff_Min"] < -120), "Dep_Diff_Min"] = float("nan")

    raw["Outbound_Stem_Diff_Min"] = _num("Outbound stem difference")
    raw["Break_Min"] = _num("Total break time used")

    if "Last stop execution time" in raw.columns and "App sign out:" in raw.columns:
        raw["Return_Stem_Min"] = raw.apply(
            lambda r: _compute_return_stem_minutes(
                r.get("Last stop execution time"), r.get("App sign out:")
            ),
            axis=1,
        )
    else:
        raw["Return_Stem_Min"] = float("nan")

    group_key = "Transporter Id" if (raw["Transporter Id"] != "").any() else "Driver_Norm"
    agg = (
        raw.groupby(group_key, as_index=False)
        .agg(
            Driver_Norm=("Driver_Norm", "first"),
            Itin_Routes_Count=("SPH", "count"),
            Avg_SPH=("SPH", "mean"),
            Avg_Overtime_Min=("Overtime_Min", "mean"),
            Avg_Dep_Diff_Min=("Dep_Diff_Min", "mean"),
            Avg_Outbound_Stem_Diff_Min=("Outbound_Stem_Diff_Min", "mean"),
            Avg_Return_Stem_Min=("Return_Stem_Min", "mean"),
            Avg_Break_Min=("Break_Min", "mean"),
        )
    )
    if group_key == "Transporter Id":
        agg = agg.rename(columns={"Transporter Id": "Transporter_Id"})
    else:
        agg["Transporter_Id"] = ""

    for c in [
        "Avg_SPH",
        "Avg_Overtime_Min",
        "Avg_Dep_Diff_Min",
        "Avg_Outbound_Stem_Diff_Min",
        "Avg_Return_Stem_Min",
        "Avg_Break_Min",
    ]:
        agg[c] = agg[c].round(1)

    return (agg, report) if return_report else agg
